import os
import re
import threading
import time
import html
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import psycopg2
import requests
from flask import Flask, jsonify


# ================= КОНФИГУРАЦИЯ =================

BLIZZARD_CLIENT_ID = os.environ.get("BLIZZARD_CLIENT_ID", "")
BLIZZARD_CLIENT_SECRET = os.environ.get("BLIZZARD_CLIENT_SECRET", "")

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

DATABASE_URL = os.environ.get("DATABASE_URL", "")

REGION = "eu"
API_BASE = f"https://{REGION}.api.blizzard.com"

# Проверяем заголовок обновления Blizzard каждые 5 минут.
# Если снимок рынка не изменился, большой JSON не скачивается.
MARKET_POLL_INTERVAL_SEC = 300
MIN_NET_PROFIT_PCT = 12.0
SELL_SPIKE_PCT = 12.0

# Лимиты отслеживания по сегментам
TOP_ACTUAL_LIMIT = 80       # Дорогие товары от 20g
TOP_CHEAP_LIMIT = 30        # Дешевые товары от 5g до 20g

# Защита от лотов по 1 штуке
MIN_WALL_QTY = 20           # Минимум штук в ценовой стене
MIN_WALL_GOLD = 500.0       # Или минимум золота в набранной стене
MIN_TOTAL_QTY = 50          # Минимальный общий объем товара

TOKEN_ALERT_GOLD = 470000
EVENING_REPORT_HOUR = 20
REQUEST_TIMEOUT = 60

# ================================================

app = Flask(__name__)

status_info = {
    "last_scan": "еще не запускался",
    "last_check": "еще не запускался",
    "market_updated": None,
    "blizzard_last_modified": None,
    "tracked_items": 0,
    "token_gold": 0,
    "last_error": None,
}

item_names_cache = {}
last_evening_report_date = None
session = requests.Session()


# ================= БАЗА ДАННЫХ =================

def get_db_conn():
    if not DATABASE_URL:
        raise ValueError("Не задан DATABASE_URL")
    return psycopg2.connect(DATABASE_URL)


def init_db():
    with get_db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS prices (
                    id SERIAL PRIMARY KEY,
                    item_id INTEGER NOT NULL,
                    min_gold DOUBLE PRECISION NOT NULL,
                    timestamp TIMESTAMPTZ NOT NULL
                )
            """)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS item_names (
                    item_id INTEGER PRIMARY KEY,
                    name_ru TEXT NOT NULL
                )
            """)

            # Храним Last-Modified в PostgreSQL, чтобы детектор переживал
            # перезапуски Render и не скачивал один и тот же снимок повторно.
            cur.execute("""
                CREATE TABLE IF NOT EXISTS market_state (
                    state_key TEXT PRIMARY KEY,
                    state_value TEXT NOT NULL
                )
            """)

            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_p_item_ts
                ON prices (item_id, timestamp)
            """)

        conn.commit()

    print("[DB] База данных успешно инициализирована")


# ================= BLIZZARD API =================

def get_token():
    if not BLIZZARD_CLIENT_ID or not BLIZZARD_CLIENT_SECRET:
        raise ValueError("Не заданы Blizzard API credentials")

    # OAuth endpoint Blizzard
    url = "https://oauth.battle.net/token"

    response = session.post(
        url,
        data={"grant_type": "client_credentials"},
        auth=(BLIZZARD_CLIENT_ID, BLIZZARD_CLIENT_SECRET),
        timeout=15,
    )
    response.raise_for_status()

    token = response.json().get("access_token")
    if not token:
        raise RuntimeError("Blizzard не вернул access_token")

    return token


def blizzard_headers(token):
    return {"Authorization": f"Bearer {token}"}


def extract_quality_tier(item_json):
    """Пытается извлечь ранг качества из доступных полей/текста API."""
    raw_blob = str(item_json)

    tier_match = re.search(
        r"Quality-Tier\s*(\d)", raw_blob, re.IGNORECASE
    )
    if tier_match:
        return tier_match.group(1)

    # Исправлено: \s* означает необязательные пробелы.
    ru_match = re.search(r"Качество:\s*(\d)", raw_blob, re.IGNORECASE)
    if ru_match:
        return ru_match.group(1)

    # Не используем quality.id как ⭐1/⭐2/⭐3: это обычная
    # категория редкости предмета, а не гарантированный ранг крафта.
    # Item API не всегда возвращает ранг профессии.
    return None


def resolve_item_name(token, item_id):
    if item_id in item_names_cache:
        return item_names_cache[item_id]

    with get_db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT name_ru FROM item_names WHERE item_id = %s",
                (item_id,),
            )
            row = cur.fetchone()
            if row:
                item_names_cache[item_id] = row[0]
                return row[0]

    url = f"{API_BASE}/data/wow/item/{item_id}"
    params = {
        "namespace": f"static-{REGION}",
        "locale": "ru_RU",
    }

    try:
        response = session.get(
            url,
            headers=blizzard_headers(token),
            params=params,
            timeout=15,
        )
        response.raise_for_status()

        data = response.json()
        base_name = data.get("name", f"Предмет #{item_id}")
        tier = extract_quality_tier(data)
        full_name = f"{base_name} ⭐{tier}" if tier else base_name

        with get_db_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO item_names (item_id, name_ru)
                    VALUES (%s, %s)
                    ON CONFLICT (item_id)
                    DO UPDATE SET name_ru = EXCLUDED.name_ru
                """, (item_id, full_name))
            conn.commit()

        item_names_cache[item_id] = full_name
        return full_name

    except Exception as e:
        print(f"[Item Name Error] {item_id}: {e}")
        return f"Предмет #{item_id}"


def fetch_wow_token_price(token):
    url = f"{API_BASE}/data/wow/token/index"
    params = {"namespace": f"dynamic-{REGION}"}

    try:
        response = session.get(
            url,
            headers=blizzard_headers(token),
            params=params,
            timeout=20,
        )
        response.raise_for_status()
        price_copper = response.json().get("price", 0)
        return int(price_copper // 10000)

    except Exception as e:
        print(f"[WoW Token Error] {e}")
        return 0


# ================= TELEGRAM =================

def split_telegram_message(message, limit=3800):
    """Делит сообщение по абзацам, чтобы не превышать лимит Telegram."""
    chunks = []
    current = ""

    for part in message.split("\n\n"):
        candidate = f"{current}\n\n{part}" if current else part

        if len(candidate) <= limit:
            current = candidate
            continue

        if current:
            chunks.append(current)
            current = ""

        # Защита на случай одного очень длинного блока.
        while len(part) > limit:
            cut = part.rfind("\n", 0, limit)
            if cut < 1:
                cut = limit
            chunks.append(part[:cut])
            part = part[cut:].lstrip()

        current = part

    if current:
        chunks.append(current)

    return chunks


def send_tg_message(message):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("[TG] Не заданы Telegram credentials")
        return

    # Правильный Telegram Bot API URL
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"

    for chunk in split_telegram_message(message):
        try:
            response = session.post(
                url,
                json={
                    "chat_id": TELEGRAM_CHAT_ID,
                    "text": chunk,
                    "parse_mode": "HTML",
                },
                timeout=15,
            )
            response.raise_for_status()
            result = response.json()

            if not result.get("ok"):
                print(f"[TG Error] {result}")

            time.sleep(0.5)

        except Exception as e:
            print(f"[TG Error] {e}")


# ================= АУКЦИОН =================

def get_saved_market_last_modified():
    """Возвращает Last-Modified последнего обработанного снимка."""
    with get_db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT state_value FROM market_state WHERE state_key = %s",
                ("commodities_last_modified",),
            )
            row = cur.fetchone()
            return row[0] if row else None


def save_market_last_modified(value):
    """Сохраняет отметку только после успешной обработки снимка."""
    if not value:
        return

    with get_db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO market_state (state_key, state_value)
                VALUES (%s, %s)
                ON CONFLICT (state_key)
                DO UPDATE SET state_value = EXCLUDED.state_value
            """, ("commodities_last_modified", value))
        conn.commit()


def fetch_auctions(token, last_modified=None):
    """Проверяет снимок рынка через Last-Modified / If-Modified-Since.

    При HTTP 304 Blizzard сообщает, что данные не изменились: большой JSON
    не скачивается и анализ рынка не запускается.
    """
    url = f"{API_BASE}/data/wow/auctions/commodities"
    params = {"namespace": f"dynamic-{REGION}"}
    headers = blizzard_headers(token)

    if last_modified:
        headers["If-Modified-Since"] = last_modified

    response = session.get(
        url,
        headers=headers,
        params=params,
        timeout=REQUEST_TIMEOUT,
    )

    if response.status_code == 304:
        return None, last_modified, False

    response.raise_for_status()
    new_last_modified = response.headers.get("Last-Modified")
    auctions = response.json().get("auctions", [])
    return auctions, new_last_modified, True


def aggregate_market(auctions):
    """Считает ликвидность и цену ценовой стены для каждого предмета."""
    raw_items = {}

    for lot in auctions:
        try:
            item_id = lot["item"]["id"]
            price_gold = lot["unit_price"] / 10000.0
            quantity = lot["quantity"]
        except (KeyError, TypeError, ValueError):
            continue

        if quantity <= 0 or price_gold <= 0:
            continue

        raw_items.setdefault(item_id, []).append((price_gold, quantity))

    market = {}

    for item_id, lots in raw_items.items():
        lots.sort(key=lambda x: x[0])

        total_qty = sum(qty for _, qty in lots)
        if total_qty < MIN_TOTAL_QTY:
            continue

        # Набираем минимальную ценовую стену: до достижения
        # MIN_WALL_QTY штук или MIN_WALL_GOLD суммарной стоимости.
        cumulative_qty = 0
        cumulative_gold = 0.0
        effective_min_price = lots[0][0]

        for price, qty in lots:
            cumulative_qty += qty
            cumulative_gold += price * qty
            effective_min_price = price

            if (
                cumulative_qty >= MIN_WALL_QTY
                or cumulative_gold >= MIN_WALL_GOLD
            ):
                break

        wall_qty = sum(
            qty for price, qty in lots if price <= effective_min_price
        )

        market[item_id] = {
            "min_g": effective_min_price,
            "total_qty": total_qty,
            "min_qty": wall_qty,
            "turnover": total_qty * effective_min_price,
        }

    return market


# ================= ОСНОВНОЙ ЦИКЛ =================

def run_market_cycle():
    global last_evening_report_date

    print("[Market] Проверяю, обновила ли Blizzard снимок рынка")
    token = get_token()

    saved_last_modified = get_saved_market_last_modified()
    auctions, new_last_modified, has_new_snapshot = fetch_auctions(
        token, saved_last_modified
    )

    if not has_new_snapshot:
        checked_at = datetime.now(ZoneInfo("Europe/Kyiv"))
        status_info["last_check"] = checked_at.strftime("%Y-%m-%d %H:%M:%S Kyiv")
        status_info["market_updated"] = False
        print("[Market] Новых данных нет (HTTP 304). Большой файл не скачивался.")
        return

    print("[Market] Обнаружен новый снимок Blizzard")

    # 1. Цена Жетона WoW
    token_gold = fetch_wow_token_price(token)
    status_info["token_gold"] = token_gold

    # 2. Используем уже загруженный новый снимок регионального рынка
    print(f"[Market] Получено лотов: {len(auctions)}")

    # 3. Агрегация и фильтрация
    market = aggregate_market(auctions)

    actual_items = sorted(
        [
            (item_id, data)
            for item_id, data in market.items()
            if data["min_g"] >= 20.0
        ],
        key=lambda x: x[1]["turnover"],
        reverse=True,
    )[:TOP_ACTUAL_LIMIT]

    cheap_items = sorted(
        [
            (item_id, data)
            for item_id, data in market.items()
            if 5.0 <= data["min_g"] < 20.0
        ],
        key=lambda x: x[1]["turnover"],
        reverse=True,
    )[:TOP_CHEAP_LIMIT]

    tracked_list = actual_items + cheap_items

    now_utc = datetime.now(timezone.utc)
    week_ago = now_utc - timedelta(days=7)

    buy_signals = []
    sell_signals = []
    evening_sell_list = []

    # 4. Записываем цены и рассчитываем сигналы
    with get_db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM prices WHERE timestamp < %s",
                (week_ago,),
            )

            for item_id, data in tracked_list:
                current_price = data["min_g"]

                cur.execute("""
                    INSERT INTO prices (item_id, min_gold, timestamp)
                    VALUES (%s, %s, %s)
                """, (item_id, current_price, now_utc))

                cur.execute("""
                    SELECT AVG(min_gold), COUNT(*)
                    FROM prices
                    WHERE item_id = %s
                      AND timestamp >= %s
                """, (item_id, week_ago))

                avg_price, samples_count = cur.fetchone()

                # Минимум 6 наблюдений, примерно 6 часов при часовом цикле.
                if samples_count < 6 or not avg_price or avg_price <= 0:
                    continue

                name = resolve_item_name(token, item_id)
                safe_name = html.escape(name)

                # Покупка: ожидаемая продажа по средней цене минус 5%.
                net_sell_price = avg_price * 0.95
                net_profit_pct = (
                    (net_sell_price - current_price) / current_price
                ) * 100

                # Продажа: текущая цена выше средней.
                spike_pct = (
                    (current_price - avg_price) / avg_price
                ) * 100

                if net_profit_pct >= MIN_NET_PROFIT_PCT:
                    buy_signals.append(
                        f"🟢 <b>{safe_name}</b>\n"
                        f"💰 Закуп: <b>{current_price:.2f}g</b> "
                        f"(средняя {avg_price:.2f}g)\n"
                        f"📈 Профит после 5%: "
                        f"<b>+{net_profit_pct:.1f}%</b>\n"
                        f"📦 В ценовой стене: {data['min_qty']} шт.\n"
                        f"🔎 <code>{safe_name}</code>"
                    )

                if spike_pct >= SELL_SPIKE_PCT:
                    net_hand_price = current_price * 0.95
                    sell_signals.append(
                        f"🔴 <b>{safe_name}</b>\n"
                        f"🔥 Цена: <b>{current_price:.2f}g</b>\n"
                        f"💰 После 5%: <b>{net_hand_price:.2f}g</b>\n"
                        f"📊 Выше средней ({avg_price:.2f}g) "
                        f"на <b>+{spike_pct:.1f}%</b>\n"
                        f"🔎 <code>{safe_name}</code>"
                    )

                if spike_pct >= 5.0:
                    evening_sell_list.append(
                        (spike_pct, safe_name, current_price, avg_price)
                    )

        conn.commit()

    # 5. Вечерняя сводка по Киеву
    kyiv_now = datetime.now(ZoneInfo("Europe/Kyiv"))
    kyiv_today = kyiv_now.strftime("%Y-%m-%d")
    evening_msg = ""

    # >= 20:00, чтобы не пропустить отчет при небольшом сдвиге цикла.
    if (
        kyiv_now.hour >= EVENING_REPORT_HOUR
        and last_evening_report_date != kyiv_today
    ):
        last_evening_report_date = kyiv_today
        evening_sell_list.sort(key=lambda x: x[0], reverse=True)

        if evening_sell_list:
            lines = [
                (
                    f"• <b>{name}</b>: <b>{current:.2f}g</b> "
                    f"(+{spike:.1f}% к средней {avg:.2f}g)"
                )
                for spike, name, current, avg in evening_sell_list[:10]
            ]

            evening_msg = (
                "🌆 <b>Вечерняя сводка (20:00 Киев)</b>\n\n"
                "Кандидаты на продажу:\n\n"
                + "\n".join(lines)
            )
        else:
            evening_msg = (
                "🌆 <b>Вечерняя сводка</b>\n\n"
                "Сегодня не найдено товаров, которые превышают "
                "среднюю цену на 5% или больше."
            )

    # 6. Формируем единое сообщение. Уведомляем о каждом новом снимке,
    # даже если торговых сигналов в этот раз нет.
    blocks = [
        "🛰️ <b>Blizzard опубликовала новые данные рынка</b>\n"
        f"Снимок обновлён: <code>{html.escape(new_last_modified or 'время не передано API')}</code>\n"
        f"Лотов получено: <b>{len(auctions)}</b>"
    ]

    if buy_signals:
        blocks.append(
            "📉 <b>ПОРА ЗАКУПАТЬ (возможное дно рынка)</b>\n\n"
            + "\n\n".join(buy_signals)
        )

    if sell_signals:
        blocks.append(
            "📈 <b>ПОРА ПРОДАВАТЬ (возможный пик цены)</b>\n\n"
            + "\n\n".join(sell_signals)
        )

    if evening_msg:
        blocks.append(evening_msg)

    if 0 < token_gold <= TOKEN_ALERT_GOLD:
        formatted_token = f"{token_gold:,}".replace(",", " ")
        blocks.append(
            "🪙 <b>Выгодный Жетон WoW</b>\n\n"
            f"Текущая цена: <b>{formatted_token} зол.</b>\n"
            "Возможно, стоит рассмотреть покупку."
        )

    if blocks:
        send_tg_message("\n\n━━━━━━━━━━━━━━\n\n".join(blocks))

    # Фиксируем Last-Modified только после успешной обработки данных.
    # Если обработка упадет, на следующем цикле снимок будет получен повторно.
    save_market_last_modified(new_last_modified)

    # 7. Обновляем статус сервиса
    status_info["last_scan"] = kyiv_now.strftime(
        "%Y-%m-%d %H:%M:%S Kyiv"
    )
    status_info["last_check"] = status_info["last_scan"]
    status_info["market_updated"] = True
    status_info["blizzard_last_modified"] = new_last_modified
    status_info["tracked_items"] = len(tracked_list)
    status_info["last_error"] = None

    print(
        "[Market] Проверка завершена. "
        f"Отслеживается товаров: {len(tracked_list)}"
    )


# ================= ФОНОВЫЙ ПОТОК =================

def worker_loop():
    print("[Worker] Запуск фонового мониторинга")

    while True:
        try:
            run_market_cycle()
        except Exception as e:
            error_text = str(e)
            status_info["last_error"] = error_text
            print(f"[Worker Error] {error_text}")

        time.sleep(MARKET_POLL_INTERVAL_SEC)


# ================= HEALTH CHECK =================

@app.route("/")
@app.route("/health")
def health():
    return jsonify({
        "status": "running",
        "db": "neon_postgres",
        "stats": status_info,
    }), 200


# ================= ЗАПУСК =================

if __name__ == "__main__":
    init_db()

    threading.Thread(
        target=worker_loop,
        daemon=True,
    ).start()

    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
