import os
import re
import time
import html
import threading
from datetime import datetime, timezone, timedelta

import requests
from flask import Flask, jsonify

# ================= CONFIG =================

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

# Albion Data Project region: Europe. Other options: west / east.
AODP_REGION = os.environ.get("AODP_REGION", "europe").strip().lower()
AODP_BASE = f"https://{AODP_REGION}.albion-online-data.com/api/v2/stats"
CATALOG_URL = (
    "https://raw.githubusercontent.com/ao-data/ao-bin-dumps/"
    "master/formatted/items.json"
)

CITIES = [
    "Bridgewatch",
    "Martlock",
    "Lymhurst",
    "Fort Sterling",
    "Thetford",
    "Caerleon",
    "Black Market",
]
ALLOW_CAERLEON = True
POLL_INTERVAL_SEC = 600

# Deal filters
MIN_PROFIT_PCT = 10.0
MIN_PROFIT_SILVER = 3000
MAX_BUY_PRICE = 5_000_000
MIN_DAILY_VOLUME = 5
MAX_PRICE_AGE_MIN = 180

# These coefficients assume Premium. Verify current in-game fees after patches.
# Instant sale into an existing buy order: 4% sales tax.
TAX_INSTANT_SELL = 0.960
# Sell order: 4% tax + 2.5% setup fee.
TAX_SELL_ORDER = 0.935

# Candidate verification limits
MAX_CANDIDATES_FOR_HISTORY = 250
HISTORY_BATCH_SIZE = 50
PRICE_BATCH_SIZE = 100

ALLOWED_TIERS = ("T4_", "T5_", "T6_", "T7_", "T8_")
TRADEABLE_KEYWORDS = (
    "_MAIN_", "_2H_", "_OFF_", "_HEAD_", "_ARMOR_", "_SHOES_",
    "_BAG", "_CAPE", "_MOUNT_", "_POTION_", "_MEAL_",
    "_PLANKS", "_METALBAR", "_LEATHER", "_CLOTH", "_STONEBLOCK",
    "_ARTEFACT_",
)
EXCLUDED_KEYWORDS = (
    "UNIQUE", "SKIN", "AVATAR", "FURNITURE", "DECORATION", "QUEST",
    "TROPHY", "JOURNAL", "TREASURE", "VANITY", "TRASH", "CRYSTAL",
    "ROYAL", "FACTION_TOKEN",
)

# ================= APP / STATE =================

app = Flask(__name__)
session = requests.Session()
session.headers.update({
    "User-Agent": "Albion-Market-Arbitrage-Bot/1.0",
    "Accept": "application/json",
    "Accept-Encoding": "gzip, deflate",
})

all_tradeable_items = []
item_names_ru = {}
scan_lock = threading.Lock()

status_info = {
    "status": "starting",
    "last_scan": "еще не запускался",
    "scan_duration_sec": 0,
    "total_catalog_items": 0,
    "last_signals_count": 0,
    "last_error": None,
    "region": AODP_REGION,
}

CITY_RU = {
    "Bridgewatch": "Bridgewatch",
    "Martlock": "Martlock",
    "Lymhurst": "Lymhurst",
    "Fort Sterling": "Fort Sterling",
    "Thetford": "Thetford",
    "Caerleon": "⚠️ Caerleon",
    "Black Market": "☠️ Black Market (Caerleon)",
}

QUAL_NAMES = {
    1: "Обычное",
    2: "Хорошее",
    3: "Выдающееся",
    4: "Превосходное",
    5: "Шедевр",
}


# ================= HTTP HELPERS =================

def api_get(url, params=None, timeout=35, retries=3):
    """GET with respectful retry/backoff for AODP rate limits."""
    for attempt in range(retries):
        response = session.get(url, params=params, timeout=timeout)
        if response.status_code != 429:
            response.raise_for_status()
            return response

        wait_seconds = 10 * (attempt + 1)
        retry_after = response.headers.get("Retry-After")
        reset_at = response.headers.get("RateLimit-Reset") or response.headers.get("ratelimit-reset")
        if retry_after:
            try:
                wait_seconds = max(wait_seconds, int(float(retry_after)))
            except ValueError:
                pass
        elif reset_at:
            try:
                wait_seconds = max(wait_seconds, int(float(reset_at) - time.time()) + 1)
            except ValueError:
                pass

        if attempt == retries - 1:
            response.raise_for_status()
        print(f"[AODP] HTTP 429. Жду {wait_seconds} сек.")
        time.sleep(min(max(wait_seconds, 2), 600))

    raise RuntimeError("AODP request failed after retries")


def parse_aodp_time(value):
    if value is None or str(value).startswith("0001-01-01"):
        return None
    try:
        # AODP normally returns ISO timestamps; accept Unix timestamps too.
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value, tz=timezone.utc)
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def age_minutes(dt, now_utc):
    if not dt:
        return 999999
    return max(0, int((now_utc - dt).total_seconds() / 60))


# ================= ITEM CATALOG =================

def is_valid_tradeable_item(unique_name):
    """Keep selected tradable item families and discard cosmetic/junk entries."""
    if not isinstance(unique_name, str) or not unique_name.startswith(ALLOWED_TIERS):
        return False
    if "@4" in unique_name:
        return False
    if any(bad in unique_name for bad in EXCLUDED_KEYWORDS):
        return False
    return any(good in unique_name for good in TRADEABLE_KEYWORDS)


def load_full_game_catalog():
    global all_tradeable_items, item_names_ru

    print("[Catalog] Скачиваю каталог предметов Albion Online...")
    response = api_get(CATALOG_URL, timeout=60, retries=3)
    raw_items = response.json()
    if isinstance(raw_items, dict):
        raw_items = raw_items.get("items", raw_items.get("data", []))
    if not isinstance(raw_items, list):
        raise ValueError("Неожиданный формат каталога items.json")

    catalog = set()
    names = {}
    for entry in raw_items:
        if not isinstance(entry, dict):
            continue
        uid = entry.get("UniqueName")
        if not uid or not is_valid_tradeable_item(uid):
            continue

        localized = entry.get("LocalizedNames") or {}
        ru_name = localized.get("RU-RU") or localized.get("EN-US") or uid
        tier_match = re.match(r"^(T\d)", uid)
        tier = tier_match.group(1) if tier_match else ""
        enchant = f".{uid.split('@', 1)[1]}" if "@" in uid else ""
        names[uid] = f"[{tier}{enchant}] {ru_name}"
        catalog.add(uid)

    if not catalog:
        raise RuntimeError("Каталог загрузился, но после фильтров не осталось предметов")

    all_tradeable_items = sorted(catalog)
    item_names_ru = names
    status_info["total_catalog_items"] = len(all_tradeable_items)
    print(f"[Catalog] В работу принято {len(all_tradeable_items)} предметов.")


def build_url_batches(items_list, max_items=PRICE_BATCH_SIZE, max_chars=3500):
    batches, current, current_len = [], [], 0
    for item_id in items_list:
        added = len(item_id) + (1 if current else 0)
        if current and (len(current) >= max_items or current_len + added > max_chars):
            batches.append(current)
            current, current_len = [], 0
            added = len(item_id)
        current.append(item_id)
        current_len += added
    if current:
        batches.append(current)
    return batches


# ================= TELEGRAM =================

def send_tg_message(message):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("[TG] Не заданы TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID")
        return False

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    # Messages are built as complete HTML blocks; avoid splitting tags mid-message.
    chunks = []
    current = ""
    for block in message.split("\n\n"):
        candidate = f"{current}\n\n{block}" if current else block
        if len(candidate) > 3800 and current:
            chunks.append(current)
            current = block
        else:
            current = candidate
    if current:
        chunks.append(current)

    success = True
    for chunk in chunks:
        try:
            response = session.post(
                url,
                json={
                    "chat_id": TELEGRAM_CHAT_ID,
                    "text": chunk,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                },
                timeout=20,
            )
            response.raise_for_status()
            payload = response.json()
            if not payload.get("ok"):
                raise RuntimeError(str(payload))
            time.sleep(0.4)
        except Exception as exc:
            success = False
            print(f"[TG Error] {exc}")
    return success


# ================= STAGE 1: PRICE SCAN =================

def active_cities():
    if ALLOW_CAERLEON:
        return list(CITIES)
    return [city for city in CITIES if city not in ("Caerleon", "Black Market")]


def stage1_scan_all_prices():
    """Download current price snapshots in batches and create route candidates."""
    cities = active_cities()
    locations_str = ",".join(cities)
    batches = build_url_batches(all_tradeable_items)
    now_utc = datetime.now(timezone.utc)
    market_map = {}

    for idx, batch in enumerate(batches, 1):
        item_path = ",".join(batch)
        url = f"{AODP_BASE}/prices/{item_path}.json"
        params = {"locations": locations_str, "qualities": "1,2,3"}
        try:
            response = api_get(url, params=params, timeout=45)
            rows = response.json()
            for row in rows if isinstance(rows, list) else []:
                city = row.get("city")
                item_id = row.get("item_id")
                if city not in cities or not item_id:
                    continue

                quality = int(row.get("quality") or 1)
                sell_price = int(row.get("sell_price_min") or 0)
                buy_price = int(row.get("buy_price_max") or 0)
                sell_age = age_minutes(parse_aodp_time(row.get("sell_price_min_date")), now_utc)
                buy_age = age_minutes(parse_aodp_time(row.get("buy_price_max_date")), now_utc)

                if sell_age > MAX_PRICE_AGE_MIN and buy_age > MAX_PRICE_AGE_MIN:
                    continue

                market_map.setdefault((item_id, quality), {})[city] = {
                    "sell_min": sell_price if sell_age <= MAX_PRICE_AGE_MIN else 0,
                    "sell_age": sell_age,
                    "buy_max": buy_price if buy_age <= MAX_PRICE_AGE_MIN else 0,
                    "buy_age": buy_age,
                }
        except Exception as exc:
            print(f"[Stage 1 Batch {idx}/{len(batches)} Error] {exc}")
        time.sleep(0.65)

    candidates = []
    for (item_id, quality), city_data in market_map.items():
        buy_options = [
            (city, data["sell_min"], data["sell_age"])
            for city, data in city_data.items()
            if city != "Black Market" and 0 < data["sell_min"] <= MAX_BUY_PRICE
        ]
        if not buy_options:
            continue
        buy_city, buy_price, buy_age = min(buy_options, key=lambda item: item[1])

        for sell_city, data in city_data.items():
            if sell_city == buy_city:
                continue

            possible_sales = []
            if data["buy_max"] > 0:
                net = int(data["buy_max"] * TAX_INSTANT_SELL)
                possible_sales.append((net, data["buy_max"], "Мгновенно в Buy Order", data["buy_age"]))
            if sell_city != "Black Market" and data["sell_min"] > 0:
                net = int(data["sell_min"] * TAX_SELL_ORDER)
                possible_sales.append((net, data["sell_min"], "Продажа Sell Order", data["sell_age"]))

            for net_revenue, gross_sell_price, mode, sell_age in possible_sales:
                profit_silver = net_revenue - buy_price
                profit_pct = (profit_silver / buy_price) * 100 if buy_price else 0
                if profit_pct < MIN_PROFIT_PCT or profit_silver < MIN_PROFIT_SILVER:
                    continue

                candidates.append({
                    "item_id": item_id,
                    "quality": quality,
                    "buy_city": buy_city,
                    "sell_city": sell_city,
                    "buy_price": buy_price,
                    "sell_price": gross_sell_price,
                    "net_revenue": net_revenue,
                    "profit_silver": profit_silver,
                    "profit_pct": profit_pct,
                    "buy_age": buy_age,
                    "sell_age": sell_age,
                    "mode": mode,
                })

    candidates.sort(key=lambda deal: (deal["profit_pct"], deal["profit_silver"]), reverse=True)
    return candidates


# ================= STAGE 2: HISTORY / LIQUIDITY CHECK =================

def stage2_verify_liquidity(candidates):
    """Verify candidate destination cities against AODP 24-hour sales history."""
    if not candidates:
        return []

    # Keep only the best candidates before asking for historical sales data.
    limited = candidates[:MAX_CANDIDATES_FOR_HISTORY]
    item_ids = sorted({deal["item_id"] for deal in limited})
    cities = active_cities()
    history_map = {}
    start_date = (datetime.now(timezone.utc) - timedelta(days=2)).date().isoformat()

    batches = build_url_batches(item_ids, max_items=HISTORY_BATCH_SIZE, max_chars=3000)
    for idx, batch in enumerate(batches, 1):
        item_path = ",".join(batch)
        url = f"{AODP_BASE}/history/{item_path}.json"
        params = {
            "locations": ",".join(cities),
            "qualities": "1,2,3",
            "date": start_date,
            "time-scale": "1",
        }
        try:
            response = api_get(url, params=params, timeout=45)
            records = response.json()
            for record in records if isinstance(records, list) else []:
                item_id = record.get("item_id")
                city = record.get("location") or record.get("city")
                quality = int(record.get("quality") or 1)
                if not item_id or not city:
                    continue
                data_rows = record.get("data") or record.get("history") or []
                cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
                total_count = 0
                weighted_price = 0.0
                for point in data_rows:
                    count = int(point.get("item_count") or point.get("itemCount") or 0)
                    avg_price = float(point.get("avg_price") or point.get("avgPrice") or 0)
                    stamp = parse_aodp_time(point.get("timestamp") or point.get("time"))
                    if stamp and stamp < cutoff:
                        continue
                    if count > 0:
                        total_count += count
                        weighted_price += avg_price * count
                avg_24h = weighted_price / total_count if total_count else 0
                history_map[(item_id, city, quality)] = {
                    "daily_vol": total_count,
                    "avg_24h": int(avg_24h),
                }
        except Exception as exc:
            print(f"[Stage 2 Batch {idx}/{len(batches)} Error] {exc}")
        time.sleep(0.65)

    verified = []
    for deal in limited:
        stats = history_map.get((deal["item_id"], deal["sell_city"], deal["quality"]))
        if not stats:
            continue
        if stats["daily_vol"] < MIN_DAILY_VOLUME:
              verified = []
    for deal in limited:
        stats = history_map.get((deal["item_id"], deal["sell_city"], deal["quality"]))
        if not stats:
            continue
        if stats["daily_vol"] < MIN_DAILY_VOLUME:
            continue
        # --- ВСТАВИТЬ ЭТИ 2 СТРОКИ ---
        if stats["avg_24h"] <= 0 or deal["sell_price"] > stats["avg_24h"] * 1.6:
            continue
        # ----------------------------
        checked = dict(deal)
        checked.update(stats)
        verified.append(checked)
        continue
        checked = dict(deal)
        checked.update(stats)
        verified.append(checked)

    verified.sort(key=lambda deal: (deal["profit_pct"], deal["daily_vol"]), reverse=True)
    return verified


# ================= FULL SCAN / REPORT =================

def format_silver(value):
    return f"{int(value):,}".replace(",", " ")


def run_full_scan():
    if not scan_lock.acquire(blocking=False):
        print("[Scanner] Предыдущий скан еще выполняется — пропускаю запуск.")
        return

    started = time.time()
    try:
        if not all_tradeable_items:
            load_full_game_catalog()

        print(f"[Scanner] Начинаю скан {len(all_tradeable_items)} предметов...")
        candidates = stage1_scan_all_prices()
        print(f"[Scanner] Этап 1: кандидатов после расчета маржи: {len(candidates)}")

        verified_deals = stage2_verify_liquidity(candidates)
        elapsed = round(time.time() - started, 1)

        status_info.update({
            "status": "running",
            "last_scan": datetime.now(timezone.utc).isoformat(),
            "scan_duration_sec": elapsed,
            "last_signals_count": len(verified_deals),
            "last_error": None,
        })
        print(f"[Scanner] Готово за {elapsed}с. Подтвержденных ликвидных сделок: {len(verified_deals)}")

        if not verified_deals:
            send_tg_message(
                "🛰️ <b>Albion EU: скан рынка завершён</b>\n"
                f"⏱️ Время: <b>{elapsed} сек.</b>\n"
                "Пока нет маршрутов, прошедших фильтры прибыли и ликвидности."
            )
            return

        # One best route per item (quality is retained in the result).
        seen_items = set()
        top_deals = []
        for deal in verified_deals:
            key = (deal["item_id"], deal["quality"])
            if key in seen_items:
                continue
            seen_items.add(key)
            top_deals.append(deal)
            if len(top_deals) >= 15:
                break

        header = (
            "🛰️ <b>Albion EU: полный скан рынка</b>\n"
            f"📚 Предметов в каталоге: <b>{len(all_tradeable_items)}</b>\n"
            f"⏱️ Скан за: <b>{elapsed} сек.</b> | Ликвидных связок: <b>{len(verified_deals)}</b>"
        )
        blocks = [header]
        for deal in top_deals:
            item_name = html.escape(item_names_ru.get(deal["item_id"], deal["item_id"]))
            quality_name = QUAL_NAMES.get(deal["quality"], "")
            buy_city = html.escape(CITY_RU.get(deal["buy_city"], deal["buy_city"]))
            sell_city = html.escape(CITY_RU.get(deal["sell_city"], deal["sell_city"]))
            mode = html.escape(deal["mode"])
            blocks.append(
                f"📦 <b>{item_name}</b> ({html.escape(quality_name)})\n"
                f"🏷️ Тип: <b>{mode}</b>\n"
                f"🟢 Купить: <b>{buy_city}</b> — <b>{format_silver(deal['buy_price'])}</b> 🥈 "
                f"(обновлено {deal['buy_age']} мин. назад)\n"
                f"🔴 Продать: <b>{sell_city}</b> — <b>{format_silver(deal['sell_price'])}</b> 🥈 "
                f"(обновлено {deal['sell_age']} мин. назад)\n"
                f"💰 Профит после комиссии: <b>+{format_silver(deal['profit_silver'])}</b> 🥈 "
                f"(<b>+{deal['profit_pct']:.1f}%</b>)\n"
                f"📊 Продано за 24 ч.: <b>{deal['daily_vol']}</b> шт. "
                f"(средняя цена: <b>{format_silver(deal['avg_24h'])}</b> 🥈)"
            )

        send_tg_message("\n\n━━━━━━━━━━━━━━\n\n".join(blocks))

    finally:
        scan_lock.release()


def worker_loop():
    status_info["status"] = "loading_catalog"
    try:
        load_full_game_catalog()
    except Exception as exc:
        status_info["last_error"] = str(exc)
        status_info["status"] = "catalog_error"
        print(f"[Catalog Error] {exc}")

    while True:
        try:
            if not all_tradeable_items:
                load_full_game_catalog()
            run_full_scan()
        except Exception as exc:
            status_info["last_error"] = str(exc)
            status_info["status"] = "error"
            print(f"[Worker Error] {exc}")
        time.sleep(POLL_INTERVAL_SEC)


# ================= HEALTH CHECK =================

@app.route("/")
@app.route("/health")
def health():
    return jsonify({
        "status": status_info.get("status", "running"),
        "scanner": "Albion EU Full Market Arbitrage",
        "stats": status_info,
    }), 200


if __name__ == "__main__":
    threading.Thread(target=worker_loop, daemon=True).start()
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
