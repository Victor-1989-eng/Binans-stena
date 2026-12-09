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
AODP_BASE = f"https://{AODP_REGION}about:sanitized"

CATALOG_URLS = (
    "https://githubusercontent.com",
    "https://githubusercontent.com",
)

POLL_INTERVAL_SEC = 300       # Пауза после полного сканирования: 5 минут
MIN_PROFIT_SILVER = 5000      # Минимальная прибыль с 1 вещи после налога Black Market
MIN_PROFIT_PCT = 12.0         # Минимальная рентабельность
MIN_DAILY_VOLUME = 10         # Минимальный объём продаж за сутки по истории AODP
MAX_PRICE_AGE_MIN = 60        # Максимальный возраст цены
BATCH_MULTIPLIER = 3          # Максимум штук каждой позиции за заход
BM_TAX_MULTIPLIER = 0.96      # 4% налог: предполагается Premium

ALLOWED_TIERS = ("T4", "T5", "T6", "T7", "T8")
ENCHANTABLE_KEYWORDS = (
    "_MAIN_", "_2H_", "_OFF_",
    "_HEAD_", "_ARMOR_", "_SHOES_",
    "_BAG", "_CAPE",
)
EXCLUDED_KEYWORDS = (
    "UNIQUE", "SKIN", "AVATAR", "FURNITURE", "DECORATION",
    "QUEST", "TROPHY", "JOURNAL", "TREASURE", "VANITY", "TRASH",
    "CRYSTAL", "ROYAL", "FACTION_TOKEN", "AVALON",
)

REQUEST_GAP_SEC = 0.75
MAX_ITEMS_PER_REQUEST = 80
REQUEST_TIMEOUT = 30

MAIN_KEYBOARD = {
    "keyboard": [
        [{"text": "🔍 Скан сейчас"}, {"text": "📊 Статус"}],
        [{"text": "▶️ Старт"}, {"text": "⏸️ Стоп"}],
    ],
    "resize_keyboard": True,
    "is_persistent": True,
}

# ================================================

app = Flask(__name__)
session = requests.Session()
session.headers.update({"User-Agent": "Albion-Caerleon-Crafting-Scanner/1.2"})

base_items_list = []
item_names_ru = {}
scan_lock = threading.Lock()
bot_active = True

status_info = {
    "status": "running",
    "active": True,
    "region": AODP_REGION,
    "last_scan": "еще не запускался",
    "scan_duration_sec": 0,
    "base_items_count": 0,
    "variants_scanned": 0,
    "signals_found": 0,
    "last_error": None,
}


def get_enchant_material_count(base_item_id):
    if "_2H_" in base_item_id:
        return 384
    if "_MAIN_" in base_item_id:
        return 288
    if "_ARMOR_" in base_item_id or "_BAG" in base_item_id:
        return 192
    if any(tag in base_item_id for tag in ("_HEAD_", "_SHOES_", "_OFF_", "_CAPE")):
        return 96
    return 0


def build_variant_id(base_id, enchant_level):
    return base_id if enchant_level == 0 else f"{base_id}@{enchant_level}"


def load_catalog():
    global base_items_list, item_names_ru
    last_error = None

    for url in CATALOG_URLS:
        try:
            print(f"[Catalog] Загружаю каталог: {url}")
            response = session.get(url, timeout=45)
            response.raise_for_status()
            raw_items = response.json()
            if not isinstance(raw_items, list):
                raise ValueError("Каталог вернул неожиданный формат JSON")

            bases = set()
            names = {}
            for entry in raw_items:
                if not isinstance(entry, dict):
                    continue
                uid = entry.get("UniqueName")
                if not uid or "@" in uid:
                    continue
                if uid.split("_")[0] not in ALLOWED_TIERS:
                    continue
                if any(bad in uid for bad in EXCLUDED_KEYWORDS):
                    continue
                if not any(good in uid for good in ENCHANTABLE_KEYWORDS):
                    continue
                if get_enchant_material_count(uid) == 0:
                    continue

                localized = entry.get("LocalizedNames") or {}
                ru_name = localized.get("RU-RU") or localized.get("EN-US") or uid
                bases.add(uid)
                names[uid] = str(ru_name)

            if not bases:
                raise ValueError("Каталог пуст после фильтрации")

            base_items_list = sorted(bases)
            item_names_ru = names
            status_info["base_items_count"] = len(base_items_list)
            print(f"[Catalog] Загружено базовых предметов: {len(base_items_list)}")
            return
        except Exception as exc:
            last_error = exc
            print(f"[Catalog Error] Не удалось загрузить {url}: {exc}")

    raise RuntimeError(f"Не удалось загрузить каталог предметов: {last_error}")
def build_url_batches(items_list, max_items=MAX_ITEMS_PER_REQUEST):
    return [items_list[i:i + max_items] for i in range(0, len(items_list), max_items)]


def request_json(url, params=None, timeout=REQUEST_TIMEOUT, retries=3):
    last_error = None
    for attempt in range(retries):
        try:
            response = session.get(url, params=params, timeout=timeout)
            if response.status_code == 429:
                reset = response.headers.get("RateLimit-Reset") or response.headers.get("ratelimit-reset")
                wait_seconds = 30
                if reset:
                    try:
                        wait_seconds = max(5, min(120, int(float(reset)) - int(time.time()) + 1))
                    except (TypeError, ValueError):
                        pass
                print(f"[AODP] Лимит запросов (429), пауза {wait_seconds} сек.")
                time.sleep(wait_seconds)
                last_error = requests.HTTPError("AODP rate limit: HTTP 429")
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


def age_minutes(date_value, now_utc):
    dt = parse_time(date_value)
    if not dt:
        return 9999
    return max(0, int((now_utc - dt).total_seconds() / 60))


def fetch_materials_prices():
    material_ids = [f"{tier}_{kind}" for tier in ALLOWED_TIERS for kind in ("RUNE", "SOUL", "RELIC")]
    url = f"{AODP_BASE}/prices/{','.join(material_ids)}.json"
    rows = request_json(url, params={"locations": "Caerleon"}, timeout=25)
    now_utc = datetime.now(timezone.utc)
    materials = {}

    for row in rows:
        if row.get("city") != "Caerleon":
            continue
        item_id = row.get("item_id", "")
        price = int(row.get("sell_price_min") or 0)
        age = age_minutes(row.get("sell_price_min_date"), now_utc)
        parts = item_id.split("_")
        if price > 0 and age <= MAX_PRICE_AGE_MIN and len(parts) == 2:
            materials[(parts[0], parts[1])] = (price, age)
    return materials


def fetch_prices_for_variants(all_variants, now_utc):
    caerleon_sell = {}
    bm_buy = {}
    batches = build_url_batches(all_variants)

    for index, batch in enumerate(batches, 1):
        if not bot_active:
            break
        url = f"{AODP_BASE}/prices/{','.join(batch)}.json"
        try:
            rows = request_json(
                url,
                params={"locations": "Caerleon,Black Market", "qualities": "1,2,3"},
                timeout=REQUEST_TIMEOUT,
            )
            for row in rows:
                city = row.get("city")
                item_id = row.get("item_id")
                quality = int(row.get("quality") or 1)
                if not item_id or quality not in (1, 2, 3):
                    continue

                if city == "Caerleon":
                    price = int(row.get("sell_price_min") or 0)
                    age = age_minutes(row.get("sell_price_min_date"), now_utc)
                    if price > 0 and age <= MAX_PRICE_AGE_MIN:
                        caerleon_sell[(item_id, quality)] = (price, age)
                elif city == "Black Market":
                    price = int(row.get("buy_price_max") or 0)
                    age = age_minutes(row.get("buy_price_max_date"), now_utc)
                    if price > 0 and age <= MAX_PRICE_AGE_MIN:
                        bm_buy[(item_id, quality)] = (price, age)
        except Exception as exc:
            print(f"[Prices Batch {index}/{len(batches)} Error] {exc}")
        time.sleep(REQUEST_GAP_SEC)

    return caerleon_sell, bm_buy


def fetch_black_market_history(item_ids):
    history_map = {}
    unique_ids = sorted(set(item_ids))
    batches = build_url_batches(unique_ids)

    for index, batch in enumerate(batches, 1):
        if not bot_active:
            break
        url = f"{AODP_BASE}/history/{','.join(batch)}.json"
        try:
            rows = request_json(
                url,
                params={"locations": "Black Market", "time-scale": 24, "qualities": "1,2,3"},
                timeout=REQUEST_TIMEOUT,
            )
            for entry in rows:
                item_id = entry.get("item_id")
                quality = int(entry.get("quality") or 1)
                location = entry.get("location") or entry.get("city")
                if location and location not in ("Black Market", "3003"):
                    continue
                data = entry.get("data") or []
                if not item_id or not data:
                    continue
                valid = [point for point in data if point.get("timestamp") is not None]
                if not valid:
                    valid = data
                latest = max(valid, key=lambda point: point.get("timestamp", 0))
                volume = int(latest.get("item_count") or 0)
                average_price = int(latest.get("avg_price") or 0)
                history_map[(item_id, quality)] = (volume, average_price)
        except Exception as exc:
            print(f"[BM History Batch {index}/{len(batches)} Error] {exc}")
        time.sleep(REQUEST_GAP_SEC)

    return history_map
def format_silver(value):
    return f"{int(value):,}".replace(",", " ")


def register_telegram_commands():
    if not TELEGRAM_BOT_TOKEN:
        return
    url = f"https://telegram.org{TELEGRAM_BOT_TOKEN}/setMyCommands"
    commands = [
        {"command": "scan", "description": "Просканировать рынок прямо сейчас"},
        {"command": "status", "description": "Проверить состояние бота и время скана"},
        {"command": "start", "description": "Включить автомониторинг и показать кнопки"},
        {"command": "stop", "description": "Поставить автомониторинг на паузу"},
    ]
    try:
        session.post(url, json={"commands": commands}, timeout=15)
    except Exception as exc:
        print(f"[TG Commands Error] {exc}")


def send_tg_message(message, with_keyboard=True):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("[TG] Не заданы TELEGRAM_BOT_TOKEN или TELEGRAM_CHAT_ID")
        return False

    url = f"https://telegram.org{TELEGRAM_BOT_TOKEN}/sendMessage"
    chunks = []
    current = ""
    for part in message.split("\n\n---BLOCK---\n\n"):
        if current and len(current) + len(part) + 2 > 3800:
            chunks.append(current)
            current = part
        else:
            current = f"{current}\n\n{part}" if current else part
    if current:
        chunks.append(current)

    success = True
    for index, chunk in enumerate(chunks):
        payload = {
            "chat_id": TELEGRAM_CHAT_ID,
            "text": chunk,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if with_keyboard and index == len(chunks) - 1:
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


def build_telegram_report(verified, candidates_count, elapsed, materials):
    quality_names = {1: "Обычное", 2: "Хорошее", 3: "Выдающееся"}
    material_names = {"RUNE": "Руны", "SOUL": "Души", "RELIC": "Реликвии"}
    top_crafts = verified[:15]

    header = (
        f"🔨 <b>Caerleon → Black Market: крафтовый арбитраж</b>\n"
        f"⏱ Скан: <b>{elapsed:.1f} сек.</b> | Проверено кандидатов: <b>{candidates_count}</b>\n"
        f"✅ Ликвидных вариантов: <b>{len(verified)}</b>\n"
        f"📦 В отчёте: <b>{len(top_crafts)}</b> лучших вариантов"
    )
    blocks = [header]

    shopping_list = {}
    total_batch_profit = 0
    total_batch_cost = 0

    for deal in top_crafts:
        base_id = deal["base_id"]
        name = html.escape(item_names_ru.get(base_id, base_id))
        quality_label = quality_names.get(deal["qual"], "")
        enchant_label = f"{deal['tier']}.{deal['from_e']} → {deal['tier']}.{deal['to_e']}"
        rec_qty = deal["rec_qty"]

        block = (
            f"⚔️ <b>{html.escape(enchant_label)} | {name}</b> ({quality_label})\n"
            f"📦 Рекомендуемая партия: <b>{rec_qty} шт.</b> (спрос BM: {deal['daily_vol']} шт/день)\n"
            f"🛒 Заготовка в Caerleon: <b>{format_silver(deal['item_buy_price'])}</b> 🥈 "
            f"(данные {deal['buy_age']} мин.)\n"
            f"🔮 Материалы: {html.escape(deal['mats_desc'])} = "
            f"<b>{format_silver(deal['mats_cost'])}</b> 🥈\n"
            f"💵 Себестоимость 1 шт.: <b>{format_silver(deal['total_cost'])}</b> 🥈\n"
            f"☠️ Buy Order Black Market: <b>{format_silver(deal['bm_sell_price'])}</b> 🥈 "
            f"(данные {deal['bm_age']} мин.)\n"
            f"💰 <b>Прибыль: +{format_silver(deal['profit_silver'])} 🥈/шт "
            f"(+{deal['profit_pct']:.1f}%)</b> | За партию ({rec_qty} шт.): "
            f"<b>+{format_silver(deal['profit_silver'] * rec_qty)} 🥈</b>"
        )
        blocks.append(block)

        total_batch_profit += deal["profit_silver"] * rec_qty
        total_batch_cost += deal["total_cost"] * rec_qty
        for material_type in deal["req_mats"]:
            key = (deal["tier"], material_type)
            shopping_list[key] = shopping_list.get(key, 0) + deal["mat_qty"] * rec_qty

    if shopping_list:
        summary = [
            f"🧾 <b>Список материалов на рекомендованную партию (топ-{len(top_crafts)}):</b>"
        ]
        total_material_cost = 0
        for (tier, material_type), quantity in sorted(shopping_list.items()):
            price, age = materials.get((tier, material_type), (0, 9999))
            cost = quantity * price
            total_material_cost += cost
            label = material_names.get(material_type, material_type)
            summary.append(
                f"• <b>[{tier}] {label}:</b> {quantity:,} шт. × {format_silver(price)} = "
                f"<b>{format_silver(cost)}</b> 🥈 (цена {age} мин.)"
            )
        summary.extend([
            f"\n🧮 Материалы по текущим ценам: <b>{format_silver(total_material_cost)}</b> 🥈",
            f"💵 Бюджет на заготовки и материалы: <b>{format_silver(total_batch_cost)}</b> 🥈",
            f"📈 Ожидаемая прибыль партии: <b>+{format_silver(total_batch_profit)}</b> 🥈",
            "⚠️ Расчёт предполагает, что все указанные Buy Orders исполнятся по показанной цене."
        ])
        blocks.append("\n".join(summary))

    return "\n\n---BLOCK---\n\n".join(blocks)
def scan_caerleon_crafting(notify_empty=False):
    if not scan_lock.acquire(blocking=False):
        print("[Craft] Предыдущий скан ещё выполняется — пропускаю запуск.")
        return False

    start_ts = time.time()
    try:
        if not base_items_list:
            load_catalog()

        now_utc = datetime.now(timezone.utc)
        materials = fetch_materials_prices()
        if not materials:
            msg = "Нет свежих цен на руны/души/реликвии в Caerleon. Откройте их рынок с запущенным AODP-клиентом."
            status_info["last_error"] = msg
            if notify_empty:
                send_tg_message(f"⚠️ {msg}")
            return True

        all_variants = [
            build_variant_id(base_id, enchant)
            for base_id in base_items_list
            for enchant in (0, 1, 2, 3)
        ]
        status_info["variants_scanned"] = len(all_variants)
        caerleon_sell, bm_buy = fetch_prices_for_variants(all_variants, now_utc)

        if not bot_active:
            print("[Craft] Скан прерван командой /stop.")
            return True

        transitions = (
            (0, 1, ("RUNE",)),
            (1, 2, ("SOUL",)),
            (2, 3, ("RELIC",)),
            (0, 2, ("RUNE", "SOUL")),
        )

        candidates = []
        for base_id in base_items_list:
            tier = base_id.split("_")[0]
            material_quantity = get_enchant_material_count(base_id)
            for from_enchant, to_enchant, required_materials in transitions:
                material_cost = 0
                material_descriptions = []
                missing_material = False

                for material_type in required_materials:
                    material_info = materials.get((tier, material_type))
                    if not material_info:
                        missing_material = True
                        break
                    material_price, _ = material_info
                    material_cost += material_price * material_quantity
                    ru_name = {"RUNE": "рун", "SOUL": "душ", "RELIC": "реликвий"}[material_type]
                    material_descriptions.append(
                        f"{material_quantity} {ru_name} по {format_silver(material_price)}"
                    )

                if missing_material:
                    continue

                source_id = build_variant_id(base_id, from_enchant)
                destination_id = build_variant_id(base_id, to_enchant)
                for quality in (1, 2, 3):
                    source_data = caerleon_sell.get((source_id, quality))
                    destination_data = bm_buy.get((destination_id, quality))
                    if not source_data or not destination_data:
                        continue

                    item_buy_price, buy_age = source_data
                    bm_sell_price, bm_age = destination_data
                    total_cost = item_buy_price + material_cost
                    if total_cost <= 0:
                        continue

                    net_revenue = bm_sell_price * BM_TAX_MULTIPLIER
                    profit_silver = net_revenue - total_cost
                    profit_pct = (profit_silver / total_cost) * 100.0
                    if profit_silver < MIN_PROFIT_SILVER or profit_pct < MIN_PROFIT_PCT:
                        continue

                    candidates.append({
                        "base_id": base_id,
                        "dst_id": destination_id,
                        "tier": tier,
                        "from_e": from_enchant,
                        "to_e": to_enchant,
                        "qual": quality,
                        "mat_qty": material_quantity,
                        "req_mats": required_materials,
                        "item_buy_price": item_buy_price,
                        "buy_age": buy_age,
                        "mats_desc": " + ".join(material_descriptions),
                        "mats_cost": material_cost,
                        "total_cost": total_cost,
                        "bm_sell_price": bm_sell_price,
                        "bm_age": bm_age,
                        "profit_silver": int(profit_silver),
                        "profit_pct": profit_pct,
                    })

        verified = []
        history_map = {}
        if candidates:
            history_map = fetch_black_market_history([candidate["dst_id"] for candidate in candidates])

        for candidate in candidates:
            volume, average_price = history_map.get((candidate["dst_id"], candidate["qual"]), (0, 0))
            if volume < MIN_DAILY_VOLUME or average_price <= 0:
                continue
            if candidate["bm_sell_price"] > average_price * 1.6:
                continue

            rec_qty = max(1, min(BATCH_MULTIPLIER, volume // 5))
            candidate["daily_vol"] = volume
            candidate["avg_24h"] = average_price
            candidate["rec_qty"] = rec_qty
            verified.append(candidate)

        verified.sort(key=lambda item: item["profit_silver"], reverse=True)
        elapsed = round(time.time() - start_ts, 1)
        kyiv_now = datetime.now(ZoneInfo("Europe/Kyiv"))
        status_info["last_scan"] = kyiv_now.strftime("%Y-%m-%d %H:%M:%S Kyiv")
        status_info["scan_duration_sec"] = elapsed
        status_info["signals_found"] = len(verified)
        status_info["last_error"] = None
        status_info["status"] = "running" if bot_active else "paused"

        print(f"[Craft] Скан завершён за {elapsed} сек. Кандидатов: {len(candidates)}, ликвидных: {len(verified)}")
        if verified:
            report = build_telegram_report(verified, len(candidates), elapsed, materials)
            send_tg_message(report)
        elif notify_empty:
            send_tg_message(f"ℹ️ Скан завершён за {elapsed} сек. Выгодных рецептов сейчас не найдено.")
        return True

    except Exception as exc:
        status_info["last_error"] = str(exc)
        status_info["status"] = "error"
        print(f"[Scan Error] {exc}")
        if notify_empty:
            send_tg_message(f"❌ Ошибка скана: {html.escape(str(exc))}")
        return True
    finally:
        scan_lock.release()


def telegram_command_listener():
    global bot_active
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("[TG Listener] Токен или Chat ID не заданы — управление командами отключено.")
        return

    register_telegram_commands()

    offset = 0
    base_url = f"https://telegram.org{TELEGRAM_BOT_TOKEN}"

    try:
        resp = session.get(f"{base_url}/getUpdates", params={"timeout": 1}, timeout=10).json()
        updates = resp.get("result") or []
        if updates:
            offset = updates[-1]["update_id"] + 1
    except Exception:
        pass

    print("[TG Listener] Прослушивание команд и кнопок запущено.")

    while True:
        try:
            resp = session.get(
                f"{base_url}/getUpdates",
                params={"offset": offset, "timeout": 25},
                timeout=35,
            )
            data = resp.json()
            for update in data.get("result") or []:
                offset = update["update_id"] + 1
                msg = update.get("message") or update.get("channel_post") or {}
                chat_id = str(msg.get("chat", {}).get("id", ""))
                raw_text = (msg.get("text") or "").strip()
                text = raw_text.lower()

                if chat_id != str(TELEGRAM_CHAT_ID):
                    continue

                if text.startswith("/start") or text in ("старт", "▶️ старт"):
                    bot_active = True
                    status_info["active"] = True
                    status_info["status"] = "running"
                    send_tg_message(
                        "▶️ <b>Мониторинг запущен!</b>\n"
                        "Кнопки управления добавлены внизу экрана.\n"
                        "Запускаю внеочередной скан рынка Caerleon..."
                    )
                    threading.Thread(target=scan_caerleon_crafting, args=(True,), daemon=True).start()

                elif text.startswith("/stop") or text in ("стоп", "соп", "⏸️ стоп"):
                    bot_active = False
                    status_info["active"] = False
                    status_info["status"] = "paused"
                    send_tg_message(
                        "⏸️ <b>Мониторинг остановлен (пауза).</b>\n"
                        "Нажмите кнопку <b>▶️ Старт</b>, чтобы возобновить работу."
                    )

                elif text.startswith("/scan") or text in ("скан", "🔍 скан сейчас"):
                    if scan_lock.locked():
                        send_tg_message("⏳ Скан уже идёт, подождите окончания текущего цикла.")
                    else:
                        send_tg_message("🔍 Запускаю ручное сканирование рынка...")
                        threading.Thread(target=scan_caerleon_crafting, args=(True,), daemon=True).start()

                elif text.startswith("/status") or text in ("статус", "📊 статус"):
                    state_txt = "🟢 Активен" if bot_active else "⏸️ На паузе"
                    err_txt = f"\n⚠️ Ошибка: {html.escape(str(status_info['last_error']))}" if status_info["last_error"] else ""
                    send_tg_message(
                        f"📊 <b>Статус бота:</b> {state_txt}\n"
                        f"🕒 Последний скан: <code>{status_info['last_scan']}</code>\n"
                        f"⏱ Длительность: {status_info['scan_duration_sec']} сек.\n"
                        f"🎯 Найдено связок: {status_info['signals_found']}"
                        f"{err_txt}"
                    )

        except Exception as exc:
            print(f"[TG Listener Error] {exc}")
            time.sleep(5)


def worker_loop():
    while True:
        if bot_active:
            try:
                if not base_items_list:
                    load_catalog()
scan_caerleon_crafting(notify_empty=False)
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
"mode": "Caerleon Enchant -> Black Market",
"stats": status_info,
}), 200
if name == "main":
threading.Thread(target=telegram_command_listener, daemon=True).start()
threading.Thread(target=worker_loop, daemon=True).start()
port = int(os.environ.get("PORT", 10000))
app.run(host="0.0.0.0", port=port)
