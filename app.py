import html
import os
import threading
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import requests
from flask import Flask, jsonify

# ================= КОНФИГУРАЦИЯ =================
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

AODP_REGION = os.environ.get("AODP_REGION", "europe").strip().lower()
if AODP_REGION not in {"europe", "west", "east"}:
    AODP_REGION = "europe"
AODP_BASE = f"https://{AODP_REGION}.albion-online-data.com/api/v2/stats"

SOURCE_CITY = "Thetford"
DESTINATION_CITY = "Black Market"
POLL_INTERVAL_SEC = 300
MIN_PROFIT_SILVER = 5000
MIN_PROFIT_PCT = 12.0
MIN_DAILY_VOLUME = 10
MAX_PRICE_AGE_MIN = 120
MAX_ITEMS_PER_REQUEST = 80
REQUEST_GAP_SEC = 0.75
REQUEST_TIMEOUT = 30
SELL_REVENUE_MULTIPLIER = float(os.environ.get("SELL_REVENUE_MULTIPLIER", "0.96"))
ALLOWED_TIERS = ("T4", "T5", "T6", "T7", "T8")
ITEM_KEYWORDS = (
    "_MAIN_", "_2H_", "_OFF_", "_HEAD_", "_ARMOR_", "_SHOES_", "_BAG", "_CAPE",
)
EXCLUDED_KEYWORDS = (
    "UNIQUE", "SKIN", "AVATAR", "FURNITURE", "DECORATION", "QUEST", "TROPHY",
    "JOURNAL", "TREASURE", "VANITY", "TRASH", "CRYSTAL", "ROYAL",
    "FACTION_TOKEN", "AVALON",
)
CATALOG_URLS = (
    "https://raw.githubusercontent.com/ao-data/ao-bin-dumps/master/formatted/items.json",
    "https://raw.githubusercontent.com/broderickhyman/ao-bin-dumps/master/formatted/items.json",
)
# =================================================

app = Flask(__name__)
session = requests.Session()
session.headers.update({"User-Agent": "Albion-Thetford-BlackMarket-Arbitrage-Scanner/2.0"})
base_items_list = []
item_names_ru = {}
scan_lock = threading.Lock()
bot_active = True
status_info = {
    "status": "starting", "region": AODP_REGION,
    "route": f"{SOURCE_CITY} -> {DESTINATION_CITY}",
    "last_scan": "еще не запускался", "scan_duration_sec": 0,
    "base_items_count": 0, "items_scanned": 0,
    "candidates_found": 0, "signals_found": 0, "last_error": None,
}


def load_catalog():
    """Загружает обычные (не зачарованные) предметы экипировки T4-T8."""
    global base_items_list, item_names_ru
    last_error = None
    for url in CATALOG_URLS:
        try:
            print(f"[Catalog] Загружаю: {url}")
            response = session.get(url, timeout=45)
            response.raise_for_status()
            raw_items = response.json()
            if not isinstance(raw_items, list):
                raise ValueError("Каталог вернул неожиданный формат")
            bases, names = set(), {}
            for entry in raw_items:
                if not isinstance(entry, dict):
                    continue
                uid = entry.get("UniqueName")
                if not uid or "@" in uid:
                    continue  # исключаем все зачарованные варианты
                if uid.split("_")[0] not in ALLOWED_TIERS:
                    continue
                if any(bad in uid for bad in EXCLUDED_KEYWORDS):
                    continue
                if not any(tag in uid for tag in ITEM_KEYWORDS):
                    continue
                localized = entry.get("LocalizedNames") or {}
                names[uid] = str(localized.get("RU-RU") or localized.get("EN-US") or uid)
                bases.add(uid)
            if not bases:
                raise ValueError("После фильтрации каталог пуст")
            base_items_list = sorted(bases)
            item_names_ru = names
            status_info["base_items_count"] = len(base_items_list)
            print(f"[Catalog] Загружено обычных предметов: {len(base_items_list)}")
            return
        except Exception as exc:
            last_error = exc
            print(f"[Catalog Error] {exc}")
    raise RuntimeError(f"Не удалось загрузить каталог: {last_error}")


def build_batches(items, size=MAX_ITEMS_PER_REQUEST):
    return [items[i:i + size] for i in range(0, len(items), size)]


def request_json(url, params=None, timeout=REQUEST_TIMEOUT, retries=3):
    last_error = None
    for attempt in range(retries):
        try:
            response = session.get(url, params=params, timeout=timeout)
            if response.status_code == 429:
                reset = response.headers.get("RateLimit-Reset") or response.headers.get("ratelimit-reset")
                wait = 30
                if reset:
                    try:
                        wait = max(5, min(120, int(float(reset)) - int(time.time()) + 1))
                    except (TypeError, ValueError):
                        pass
                print(f"[AODP] Лимит запросов, пауза {wait} сек.")
                time.sleep(wait)
                last_error = requests.HTTPError("HTTP 429")
                continue
            response.raise_for_status()
            return response.json()
        except (requests.RequestException, ValueError) as exc:
            last_error = exc
            if attempt < retries - 1:
                time.sleep(min(5 * (attempt + 1), 15))
    raise RuntimeError(f"Ошибка запроса AODP: {last_error}")


def parse_time(value):
    if not value or str(value).startswith("0001-01-01"):
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def age_minutes(value, now_utc):
    dt = parse_time(value)
    if not dt:
        return 9999
    return max(0, int((now_utc - dt).total_seconds() / 60))


def fetch_market_prices(item_ids, now_utc):
    """Для одинакового item_id/качества: Thetford Sell Order и Black Market Buy Order."""
    buy_prices, sell_orders = {}, {}
    for index, batch in enumerate(build_batches(item_ids), 1):
        url = f"{AODP_BASE}/prices/{','.join(batch)}.json"
        try:
            rows = request_json(
                url,
                params={"locations": f"{SOURCE_CITY},{DESTINATION_CITY}", "qualities": "1,2,3"},
            )
            for row in rows:
                city = row.get("city")
                item_id = row.get("item_id")
                quality = int(row.get("quality") or 1)
                if not item_id or quality not in (1, 2, 3):
                    continue
                if city == SOURCE_CITY:
                    # Цена, по которой мы покупаем готовый предмет у продавца.
                    price = int(row.get("sell_price_min") or 0)
                    age = age_minutes(row.get("sell_price_min_date"), now_utc)
                    if price > 0 and age <= MAX_PRICE_AGE_MIN:
                        buy_prices[(item_id, quality)] = (price, age)
                elif city == DESTINATION_CITY:
                    # Цена существующего Buy Order, в который мы можем продать предмет.
                    price = int(row.get("buy_price_max") or 0)
                    age = age_minutes(row.get("buy_price_max_date"), now_utc)
                    if price > 0 and age <= MAX_PRICE_AGE_MIN:
                        sell_orders[(item_id, quality)] = (price, age)
        except Exception as exc:
            print(f"[Prices Batch {index} Error] {exc}")
        time.sleep(REQUEST_GAP_SEC)
    return buy_prices, sell_orders


def fetch_black_market_history(item_ids):
    """Суточный объём и средняя цена предметов на Чёрном рынке."""
    history = {}
    for index, batch in enumerate(build_batches(sorted(set(item_ids))), 1):
        url = f"{AODP_BASE}/history/{','.join(batch)}.json"
        try:
            rows = request_json(
                url,
                params={"locations": DESTINATION_CITY, "time-scale": 24, "qualities": "1,2,3"},
            )
            for entry in rows:
                item_id = entry.get("item_id")
                quality = int(entry.get("quality") or 1)
                location = entry.get("location") or entry.get("city")
                if location and location not in (DESTINATION_CITY, "3003"):
                    continue
                data = entry.get("data") or []
                if not item_id or not data:
                    continue
                valid = [point for point in data if point.get("timestamp") is not None]
                latest = max(valid, key=lambda point: point.get("timestamp", 0)) if valid else data[-1]
                history[(item_id, quality)] = (
                    int(latest.get("item_count") or 0),
                    int(latest.get("avg_price") or 0),
                )
        except Exception as exc:
            print(f"[History Batch {index} Error] {exc}")
        time.sleep(REQUEST_GAP_SEC)
    return history


def format_silver(value):
    return f"{int(value):,}".replace(",", " ")


MAIN_KEYBOARD = {
    "keyboard": [[{"text": "🔍 Скан сейчас"}, {"text": "📊 Статус"}],
                 [{"text": "▶️ Старт"}, {"text": "⏸️ Стоп"}]],
    "resize_keyboard": True, "is_persistent": True,
}


def send_tg_message(message):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("[TG] Не заданы TELEGRAM_BOT_TOKEN или TELEGRAM_CHAT_ID")
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    chunks, current = [], ""
    for part in message.split("\n\n---BLOCK---\n\n"):
        if current and len(current) + len(part) + 2 > 3800:
            chunks.append(current)
            current = part
        else:
            current = f"{current}\n\n{part}" if current else part
    if current:
        chunks.append(current)
    success = True
    for idx, chunk in enumerate(chunks):
        payload = {"chat_id": TELEGRAM_CHAT_ID, "text": chunk, "parse_mode": "HTML",
                   "disable_web_page_preview": True}
        if idx == len(chunks) - 1:
            payload["reply_markup"] = MAIN_KEYBOARD
        try:
            response = session.post(url, json=payload, timeout=20)
            response.raise_for_status()
            result = response.json()
            if not result.get("ok"):
                raise RuntimeError(result.get("description", "Telegram API error"))
            time.sleep(0.4)
        except Exception as exc:
            success = False
            print(f"[TG Error] {exc}")
    return success


def build_telegram_report(deals, candidates_count, elapsed):
    quality_names = {1: "Обычное", 2: "Хорошее", 3: "Выдающееся"}
    top = deals[:20]
    blocks = [
        "🛒 <b>Обычный арбитраж: Тетфорд → Чёрный рынок</b>\n"
        f"⏱ Скан: <b>{elapsed:.1f} сек.</b> | Проверено связок: <b>{candidates_count}</b>\n"
        f"✅ Выгодных сделок: <b>{len(deals)}</b> | Показано: <b>{len(top)}</b>\n"
        "Покупка готового предмета без зачарования: Тетфорд. Продажа: Buy Order Чёрного рынка."
    ]
    for deal in top:
        qty = max(1, min(3, deal["daily_volume"] // 5))
        investment = deal["buy_price"] * qty
        net_revenue_total = int(deal["sell_price"] * SELL_REVENUE_MULTIPLIER) * qty
        expected_profit = net_revenue_total - investment
        name = html.escape(item_names_ru.get(deal["item_id"], deal["item_id"]))
        blocks.append(
            f"⚔️ <b>{name}</b> — {deal['tier']} | {quality_names[deal['quality']]}\n"
            f"🛒 Купить в Тетфорде: <b>{format_silver(deal['buy_price'])}</b> "
            f"(данные {deal['buy_age']} мин.)\n"
            f"🏴‍☠️ Продать в Чёрный рынок: <b>{format_silver(deal['sell_price'])}</b> "
            f"(данные {deal['sell_age']} мин.)\n"
            f"💰 Чистая прибыль после коэффициента продажи: "
            f"<b>+{format_silver(deal['profit'])} серебра/шт. ({deal['profit_pct']:.1f}%)</b>\n"
            f"📦 Продано за сутки на ЧР: <b>{deal['daily_volume']} шт.</b> | "
            f"Средняя цена за сутки: {format_silver(deal['avg_24h'])}\n"
            f"📦 Рекомендуемая партия: <b>{qty} шт.</b>\n"
            f"💳 Нужно вложить: <b>{format_silver(investment)} серебра</b>\n"
            f"💵 Получишь после продажи (с учётом коэффициента): "
            f"<b>{format_silver(net_revenue_total)} серебра</b>\n"
            f"🟢 <b>ТВОЙ ОЖИДАЕМЫЙ ЗАРАБОТОК: +{format_silver(expected_profit)} серебра</b>"
        )
    blocks.append(
        "⚠️ Цены должны быть свежими. Суточный объём показывает историю продаж и не гарантирует, "
        "что весь ваш объём купят мгновенно. Переезд и транспортные расходы не включены."
    )
    return "\n\n---BLOCK---\n\n".join(blocks)


def scan_market(notify_empty=False):
    if not scan_lock.acquire(blocking=False):
        print("[Scan] Предыдущий скан ещё выполняется — пропускаю запуск.")
        return
    start = time.time()
    try:
        if not base_items_list:
            load_catalog()
        now = datetime.now(timezone.utc)
        status_info["items_scanned"] = len(base_items_list)
        buy_prices, sell_orders = fetch_market_prices(base_items_list, now)

        candidates = []
        for item_id in base_items_list:
            for quality in (1, 2, 3):
                buy = buy_prices.get((item_id, quality))
                sell = sell_orders.get((item_id, quality))
                if not buy or not sell:
                    continue
                buy_price, buy_age = buy
                sell_price, sell_age = sell
                cost = buy_price
                net_revenue = sell_price * SELL_REVENUE_MULTIPLIER
                profit = int(net_revenue - cost)
                profit_pct = (profit / cost * 100.0) if cost else 0.0
                if profit < MIN_PROFIT_SILVER or profit_pct < MIN_PROFIT_PCT:
                    continue
                candidates.append({
                    "item_id": item_id, "tier": item_id.split("_")[0],
                    "quality": quality, "buy_price": buy_price, "buy_age": buy_age,
                    "sell_price": sell_price, "sell_age": sell_age,
                    "profit": profit, "profit_pct": profit_pct,
                })

        history = fetch_black_market_history([x["item_id"] for x in candidates]) if candidates else {}
        verified = []
        for candidate in candidates:
            volume, avg_price = history.get((candidate["item_id"], candidate["quality"]), (0, 0))
            if volume < MIN_DAILY_VOLUME:
                continue
            candidate["daily_volume"] = volume
            candidate["avg_24h"] = avg_price
            verified.append(candidate)

        verified.sort(key=lambda x: (x["profit"], x["daily_volume"]), reverse=True)
        elapsed = round(time.time() - start, 1)
        status_info.update({
            "last_scan": datetime.now(ZoneInfo("Europe/Kyiv")).strftime("%Y-%m-%d %H:%M:%S Kyiv"),
            "scan_duration_sec": elapsed, "candidates_found": len(candidates),
            "signals_found": len(verified), "last_error": None,
            "status": "running" if bot_active else "paused",
        })
        print(f"[Scan] Готово за {elapsed} сек. Кандидатов: {len(candidates)}, ликвидных: {len(verified)}")
        if verified:
            send_tg_message(build_telegram_report(verified, len(candidates), elapsed))
        elif notify_empty:
            send_tg_message(
                f"ℹ️ Скан завершён за {elapsed} сек. Выгодных сделок не найдено. "
                f"Маршрут: {SOURCE_CITY} → {DESTINATION_CITY}."
            )
    except Exception as exc:
        status_info["last_error"] = str(exc)
        status_info["status"] = "error"
        if notify_empty:
            send_tg_message(f"⚠️ {html.escape(str(exc))}")
        print(f"[Scan Error] {exc}")
    finally:
        scan_lock.release()


def telegram_command_listener():
    global bot_active
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    base_url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}"
    offset = 0
    try:
        updates = session.get(f"{base_url}/getUpdates", params={"timeout": 1}, timeout=10).json().get("result") or []
        if updates:
            offset = updates[-1]["update_id"] + 1
    except Exception:
        pass
    while True:
        try:
            response = session.get(f"{base_url}/getUpdates", params={"offset": offset, "timeout": 25}, timeout=35).json()
            for update in response.get("result") or []:
                offset = update["update_id"] + 1
                message = update.get("message") or {}
                if str(message.get("chat", {}).get("id", "")) != str(TELEGRAM_CHAT_ID):
                    continue
                txt = (message.get("text") or "").strip().lower()
                if txt.startswith("/start") or txt in ("старт", "▶️ старт"):
                    bot_active = True
                    status_info["status"] = "running"
                    send_tg_message("▶️ <b>Мониторинг запущен!</b> Запускаю скан...")
                    threading.Thread(target=scan_market, args=(True,), daemon=True).start()
                elif txt.startswith("/stop") or txt in ("стоп", "соп", "⏸️ стоп"):
                    bot_active = False
                    status_info["status"] = "paused"
                    send_tg_message("⏸️ <b>Мониторинг остановлен.</b>")
                elif txt.startswith("/scan") or txt in ("скан", "🔍 скан сейчас"):
                    if scan_lock.locked():
                        send_tg_message("⏳ Скан уже идёт, подождите окончания.")
                    else:
                        send_tg_message("🔍 Сканирую обычные предметы: Тетфорд → Чёрный рынок...")
                        threading.Thread(target=scan_market, args=(True,), daemon=True).start()
                elif txt.startswith("/status") or txt in ("статус", "📊 статус"):
                    state = "🟢 Активен" if bot_active else "⏸️ Пауза"
                    send_tg_message(
                        f"📊 <b>Статус:</b> {state}\n"
                        f"🕒 Последний скан: <code>{status_info['last_scan']}</code> "
                        f"({status_info['scan_duration_sec']} сек.)\n"
                        f"🎯 Найдено сделок: {status_info['signals_found']}\n"
                        f"🌍 Регион: {AODP_REGION}"
                    )
        except Exception as exc:
            print(f"[Telegram Listener Error] {exc}")
            time.sleep(5)


def worker_loop():
    while True:
        if bot_active:
            try:
                if not base_items_list:
                    load_catalog()
                scan_market(notify_empty=False)
            except Exception as exc:
                status_info["last_error"] = str(exc)
                status_info["status"] = "error"
                print(f"[Worker Error] {exc}")
        time.sleep(POLL_INTERVAL_SEC)


@app.route("/")
@app.route("/health")
def health():
    return jsonify({
        "status": status_info.get("status", "running"),
        "mode": "Thetford -> Black Market ordinary item arbitrage (no enchantment)",
        "stats": status_info,
    }), 200


if __name__ == "__main__":
    threading.Thread(target=telegram_command_listener, daemon=True).start()
    threading.Thread(target=worker_loop, daemon=True).start()
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
