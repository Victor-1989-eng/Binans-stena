
import os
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

CHECK_INTERVAL_SEC = 3600
MIN_NET_PROFIT_PCT = 12.0
SELL_SPIKE_PCT = 12.0
TOP_ITEMS_LIMIT = 25

TOKEN_ALERT_GOLD = 470000
EVENING_REPORT_HOUR = 20

REQUEST_TIMEOUT = 60

# ================================================

app = Flask(__name__)

status_info = {
    "last_scan": "еще не запускался",
    "tracked_items": 0,
    "token_gold": 0,
    "last_error": None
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

    url = "https://oauth.battle.net/token"

    response = session.post(
        url,
        data={"grant_type": "client_credentials"},
        auth=(BLIZZARD_CLIENT_ID, BLIZZARD_CLIENT_SECRET),
        timeout=15
    )

    response.raise_for_status()

    token = response.json().get("access_token")

    if not token:
        raise RuntimeError("Blizzard не вернул access_token")

    return token


def blizzard_headers(token):
    return {
        "Authorization": f"Bearer {token}"
    }


def resolve_item_name(token, item_id):
    if item_id in item_names_cache:
        return item_names_cache[item_id]

    # Сначала проверяем локальную базу
    with get_db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT name_ru FROM item_names WHERE item_id = %s",
                (item_id,)
            )

            row = cur.fetchone()

            if row:
                item_names_cache[item_id] = row[0]
                return row[0]

    # Если названия нет — запрашиваем Blizzard API
    url = f"{API_BASE}/data/wow/item/{item_id}"

    params = {
        "namespace": f"static-{REGION}",
        "locale": "ru_RU"
    }

    try:
        response = session.get(
            url,
            headers=blizzard_headers(token),
            params=params,
            timeout=15
        )

        response.raise_for_status()

        name = response.json().get(
            "name",
            f"Предмет #{item_id}"
        )

        with get_db_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO item_names (item_id, name_ru)
                    VALUES (%s, %s)
                    ON CONFLICT (item_id)
                    DO UPDATE SET name_ru = EXCLUDED.name_ru
                """, (item_id, name))

            conn.commit()

        item_names_cache[item_id] = name

        return name

    except Exception as e:
        print(f"[Item Name Error] {item_id}: {e}")

        return f"Предмет #{item_id}"


def fetch_wow_token_price(token):
    url = f"{API_BASE}/data/wow/token/index"

    params = {
        "namespace": f"dynamic-{REGION}"
    }

    try:
        response = session.get(
            url,
            headers=blizzard_headers(token),
            params=params,
            timeout=20
        )

        response.raise_for_status()

        price_copper = response.json().get("price", 0)

        # Blizzard возвращает цену в меди
        return int(price_copper // 10000)

    except Exception as e:
        print(f"[WoW Token Error] {e}")
        return 0


# ================= TELEGRAM =================

def send_tg_message(message):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("[TG] Не заданы Telegram credentials")
        return

    url = (
        f"https://api.telegram.org/"
        f"bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    )

    try:
        response = session.post(
            url,
            json={
                "chat_id": TELEGRAM_CHAT_ID,
                "text": message,
                "parse_mode": "HTML"
            },
            timeout=15
        )

        response.raise_for_status()

        result = response.json()

        if not result.get("ok"):
            print(f"[TG Error] {result}")

    except Exception as e:
        print(f"[TG Error] {e}")


# ================= АУКЦИОН =================

def fetch_auctions(token):
    """
    Загружает региональный аукцион товаров-коммодити Европы.

    Это общий рынок EU, а не аукцион отдельного игрового сервера.
    """

    url = f"{API_BASE}/data/wow/auctions/commodities"

    params = {
        "namespace": f"dynamic-{REGION}"
    }

    response = session.get(
        url,
        headers=blizzard_headers(token),
        params=params,
        timeout=REQUEST_TIMEOUT
    )

    response.raise_for_status()

    return response.json().get("auctions", [])


def aggregate_market(auctions):
    market = {}

    for lot in auctions:

        try:
            item_id = lot["item"]["id"]
            price_gold = lot["unit_price"] / 10000.0
            quantity = lot["quantity"]

        except (KeyError, TypeError, ValueError):
            continue

        if quantity <= 0 or price_gold <= 0:
            continue

        if item_id not in market:

            market[item_id] = {
                "min_g": price_gold,
                "total_qty": quantity,
                "min_qty": quantity
            }

        else:

            data = market[item_id]

            data["total_qty"] += quantity

            if price_gold < data["min_g"]:

                data["min_g"] = price_gold
                data["min_qty"] = quantity

            elif price_gold == data["min_g"]:

                data["min_qty"] += quantity

    return market


# ================= ОСНОВНОЙ ЦИКЛ =================

def run_market_cycle():

    global last_evening_report_date

    print("[Market] Запуск проверки рынка")

    token = get_token()

    # 1. Цена Жетона WoW
    token_gold = fetch_wow_token_price(token)

    status_info["token_gold"] = token_gold

    # 2. Загружаем аукцион
    auctions = fetch_auctions(token)

    print(f"[Market] Получено лотов: {len(auctions)}")

    # 3. Агрегируем данные
    market = aggregate_market(auctions)

    # 4. Отбираем 25 наиболее ликвидных товаров дороже 5 золота
    liquid_items = sorted(
        [
            (item_id, data)
            for item_id, data in market.items()
            if data["min_g"] >= 5.0
        ],
        key=lambda x: x[1]["total_qty"],
        reverse=True
    )[:TOP_ITEMS_LIMIT]

    now_utc = datetime.now(timezone.utc)

    week_ago = now_utc - timedelta(days=7)

    buy_signals = []
    sell_signals = []
    evening_sell_list = []

    # 5. Работа с базой
    with get_db_conn() as conn:

        with conn.cursor() as cur:

            # Удаляем историю старше 7 дней
            cur.execute(
                "DELETE FROM prices WHERE timestamp < %s",
                (week_ago,)
            )

            for item_id, data in liquid_items:

                current_price = data["min_g"]

                # Сохраняем текущую цену
                cur.execute("""
                    INSERT INTO prices
                    (item_id, min_gold, timestamp)
                    VALUES (%s, %s, %s)
                """, (
                    item_id,
                    current_price,
                    now_utc
                ))

                # Получаем среднюю цену и количество наблюдений
                cur.execute("""
                    SELECT AVG(min_gold), COUNT(*)
                    FROM prices
                    WHERE item_id = %s
                """, (item_id,))

                avg_price, samples_count = cur.fetchone()

                # Нужно минимум 6 наблюдений
                if (
                    samples_count < 6
                    or not avg_price
                    or avg_price <= 0
                ):
                    continue

                name = resolve_item_name(token, item_id)

                safe_name = html.escape(name)

                # Расчет закупки с учетом 5% комиссии
                net_sell_price = avg_price * 0.95

                net_profit_pct = (
                    (net_sell_price - current_price)
                    / current_price
                ) * 100

                # Насколько текущая цена выше средней
                spike_pct = (
                    (current_price - avg_price)
                    / avg_price
                ) * 100

                # СИГНАЛ НА ПОКУПКУ
                if net_profit_pct >= MIN_NET_PROFIT_PCT:

                    buy_signals.append(
                        f"🟢 <b>{safe_name}</b>\n"
                        f"💰 Закуп: <b>{current_price:.2f}g</b> "
                        f"(ср. {avg_price:.2f}g)\n"
                        f"📈 Профит после 5%: "
                        f"<b>+{net_profit_pct:.1f}%</b>\n"
                        f"📦 На минимальной цене: "
                        f"{data['min_qty']} шт.\n"
                        f"🔎 <code>{safe_name}</code>"
                    )

                # СИГНАЛ НА ПРОДАЖУ
                if spike_pct >= SELL_SPIKE_PCT:

                    net_hand_price = current_price * 0.95

                    sell_signals.append(
                        f"🔴 <b>{safe_name}</b>\n"
                        f"🔥 Цена: <b>{current_price:.2f}g</b>\n"
                        f"💰 После 5%: "
                        f"<b>{net_hand_price:.2f}g</b>\n"
                        f"📊 Выше средней "
                        f"({avg_price:.2f}g) на "
                        f"<b>+{spike_pct:.1f}%</b>\n"
                        f"🔎 <code>{safe_name}</code>"
                    )

                # Кандидаты для вечерней сводки
                if spike_pct >= 5.0:

                    evening_sell_list.append(
                        (
                            spike_pct,
                            safe_name,
                            current_price,
                            avg_price
                        )
                    )

        conn.commit()

    # 6. Время по Киеву
    kyiv_now = datetime.now(ZoneInfo("Europe/Kyiv"))

    kyiv_today = kyiv_now.strftime("%Y-%m-%d")

    evening_msg = ""

    # Проверяем >=, чтобы не пропустить отчет,
    # если часовой цикл начался немного позже 20:00.
    if (
        kyiv_now.hour >= EVENING_REPORT_HOUR
        and last_evening_report_date != kyiv_today
    ):

        last_evening_report_date = kyiv_today

        evening_sell_list.sort(
            key=lambda x: x[0],
            reverse=True
        )

        if evening_sell_list:

            lines = [
                (
                    f"• <b>{name}</b>: "
                    f"<b>{current:.2f}g</b> "
                    f"(+{spike:.1f}% к средней "
                    f"{avg:.2f}g)"
                )
                for spike, name, current, avg
                in evening_sell_list[:10]
            ]

            evening_msg = (
                "🌆 <b>Вечерний прайм-тайм "
                "(20:00 Киев)</b>\n\n"
                "Кандидаты на продажу:\n\n"
                + "\n".join(lines)
            )

        else:

            evening_msg = (
                "🌆 <b>Вечерняя сводка</b>\n\n"
                "Сегодня не найдено товаров, "
                "которые превышают среднюю цену "
                "на 5% или больше."
            )

    # 7. Собираем сообщения
    blocks = []

    if buy_signals:

        blocks.append(
            "📉 <b>ПОРА ЗАКУПАТЬ "
            "(возможное дно рынка)</b>\n\n"
            + "\n\n".join(buy_signals)
        )

    if sell_signals:

        blocks.append(
            "📈 <b>ПОРА ПРОДАВАТЬ "
            "(возможный пик цены)</b>\n\n"
            + "\n\n".join(sell_signals)
        )

    if evening_msg:

        blocks.append(evening_msg)

    if 0 < token_gold <= TOKEN_ALERT_GOLD:

        blocks.append(
            "🪙 <b>Выгодный Жетон WoW</b>\n\n"
            f"Текущая цена: "
            f"<b>{token_gold:,} зол.</b>\n"
            "Возможно, стоит рассмотреть покупку."
            .replace(",", " ")
        )

    if blocks:

        send_tg_message(
            "\n\n━━━━━━━━━━━━━━\n\n".join(blocks)
        )

    # 8. Обновляем статус
    status_info["last_scan"] = (
        kyiv_now.strftime("%Y-%m-%d %H:%M:%S Kyiv")
    )

    status_info["tracked_items"] = len(liquid_items)

    status_info["last_error"] = None

    print(
        f"[Market] Проверка завершена. "
        f"Отслеживается товаров: {len(liquid_items)}"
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

        time.sleep(CHECK_INTERVAL_SEC)


# ================= HEALTH CHECK =================

@app.route("/")
@app.route("/health")
def health():

    return jsonify({
        "status": "running",
        "db": "neon_postgres",
        "stats": status_info
    }), 200


# ================= ЗАПУСК =================

if __name__ == "__main__":

    init_db()

    threading.Thread(
        target=worker_loop,
        daemon=True
    ).start()

    port = int(os.environ.get("PORT", 10000))

    app.run(
        host="0.0.0.0",
        port=port
    )
