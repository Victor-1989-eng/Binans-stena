import html, os, threading, time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
import requests
from flask import Flask, jsonify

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

POLL_INTERVAL_SEC = 300
MIN_PROFIT_SILVER = 5000
MIN_PROFIT_PCT = 12.0
MIN_DAILY_VOLUME = 10
MAX_PRICE_AGE_MIN = 60
BATCH_MULTIPLIER = 3
BM_TAX_MULTIPLIER = 0.96

ALLOWED_TIERS = ("T4", "T5", "T6", "T7", "T8")
ENCHANTABLE_KEYWORDS = ("_MAIN_", "_2H_", "_OFF_", "_HEAD_", "_ARMOR_", "_SHOES_", "_BAG", "_CAPE")
EXCLUDED_KEYWORDS = ("UNIQUE", "SKIN", "AVATAR", "FURNITURE", "DECORATION", "QUEST", "TROPHY", "JOURNAL", "TREASURE", "VANITY", "TRASH", "CRYSTAL", "ROYAL", "FACTION_TOKEN", "AVALON")
REQUEST_GAP_SEC = 0.75
MAX_ITEMS_PER_REQUEST = 80
REQUEST_TIMEOUT = 30

MAIN_KEYBOARD = {
    "keyboard": [[{"text": "🔍 Скан сейчас"}, {"text": "📊 Статус"}], [{"text": "▶️ Старт"}, {"text": "⏸️ Стоп"}]],
    "resize_keyboard": True,
    "is_persistent": True,
}

app = Flask(__name__)
session = requests.Session()
session.headers.update({"User-Agent": "Albion-Caerleon-Scanner/1.2"})
base_items_list, item_names_ru = [], {}
scan_lock = threading.Lock()
bot_active = True
status_info = {"status": "running", "active": True, "region": AODP_REGION, "last_scan": "не запускался", "scan_duration_sec": 0, "base_items_count": 0, "variants_scanned": 0, "signals_found": 0, "last_error": None}

def get_enchant_material_count(uid):
    if "_2H_" in uid: return 384
    if "_MAIN_" in uid: return 288
    if "_ARMOR_" in uid or "_BAG" in uid: return 192
    if any(t in uid for t in ("_HEAD_", "_SHOES_", "_OFF_", "_CAPE")): return 96
    return 0

def build_variant_id(base_id, lvl):
    return base_id if lvl == 0 else f"{base_id}@{lvl}"

def load_catalog():
    global base_items_list, item_names_ru
    for url in CATALOG_URLS:
        try:
            r = session.get(url, timeout=45)
            r.raise_for_status()
            bases, names = set(), {}
            if url.endswith(".txt"):
                for line in r.text.splitlines():
                    parts = [p.strip() for p in line.split(":")]
                    if len(parts) < 2: continue
                    uid = parts[1]
                    ru_name = parts[2] if len(parts) > 2 and parts[2] else uid
                    if "@" in uid or uid.split("_")[0] not in ALLOWED_TIERS: continue
                    if any(b in uid for b in EXCLUDED_KEYWORDS) or not any(g in uid for g in ENCHANTABLE_KEYWORDS): continue
                    if get_enchant_material_count(uid) == 0: continue
                    bases.add(uid); names[uid] = ru_name
            else:
                for e in r.json():
                    if not isinstance(e, dict): continue
                    uid = e.get("UniqueName")
                    if not uid or "@" in uid or uid.split("_")[0] not in ALLOWED_TIERS: continue
                    if any(b in uid for b in EXCLUDED_KEYWORDS) or not any(g in uid for g in ENCHANTABLE_KEYWORDS): continue
                    if get_enchant_material_count(uid) == 0: continue
                    loc = e.get("LocalizedNames") or {}
                    bases.add(uid); names[uid] = str(loc.get("RU-RU") or loc.get("EN-US") or uid)
            if bases:
                base_items_list, item_names_ru = sorted(bases), names
                status_info["base_items_count"] = len(base_items_list)
                status_info["last_error"] = None
                return
        except Exception as exc:
            print(f"[Catalog Error] {exc}")
    raise RuntimeError("Не удалось загрузить каталог предметов")
def build_url_batches(items, n=MAX_ITEMS_PER_REQUEST):
    return [items[i:i + n] for i in range(0, len(items), n)]

def request_json(url, params=None, timeout=REQUEST_TIMEOUT, retries=3):
    last_err = None
    for attempt in range(retries):
        try:
            r = session.get(url, params=params, timeout=timeout)
            if r.status_code == 429:
                reset = r.headers.get("RateLimit-Reset") or r.headers.get("ratelimit-reset")
                wait = max(5, min(120, int(float(reset)) - int(time.time()) + 1)) if reset else 30
                time.sleep(wait)
                continue
            r.raise_for_status()
            return r.json()
        except Exception as exc:
            last_err = exc
            if attempt < retries - 1: time.sleep(5)
    raise RuntimeError(f"AODP Error: {last_err}")

def age_minutes(val, now_utc):
    if not val or str(val).startswith("0001-01-01"): return 9999
    try:
        dt = datetime.fromisoformat(str(val).replace("Z", "+00:00"))
        if not dt.tzinfo: dt = dt.replace(tzinfo=timezone.utc)
        return max(0, int((now_utc - dt).total_seconds() / 60))
    except Exception: return 9999

def fetch_materials_prices():
    ids = [f"{t}_{k}" for t in ALLOWED_TIERS for k in ("RUNE", "SOUL", "RELIC")]
    rows = request_json(f"{AODP_BASE}/prices/{','.join(ids)}.json", {"locations": "Caerleon"}, 25)
    now_utc, mats = datetime.now(timezone.utc), {}
    for row in rows:
        if row.get("city") != "Caerleon": continue
        p = int(row.get("sell_price_min") or 0)
        age = age_minutes(row.get("sell_price_min_date"), now_utc)
        parts = row.get("item_id", "").split("_")
        if p > 0 and age <= MAX_PRICE_AGE_MIN and len(parts) == 2:
            mats[(parts[0], parts[1])] = (p, age)
    return mats

def fetch_prices_for_variants(variants, now_utc):
    c_sell, bm_buy = {}, {}
    for batch in build_url_batches(variants):
        if not bot_active: break
        try:
            rows = request_json(f"{AODP_BASE}/prices/{','.join(batch)}.json", {"locations": "Caerleon,Black Market", "qualities": "1,2,3"})
            for row in rows:
                city, iid, q = row.get("city"), row.get("item_id"), int(row.get("quality") or 1)
                if not iid or q not in (1, 2, 3): continue
                if city == "Caerleon":
                    p, age = int(row.get("sell_price_min") or 0), age_minutes(row.get("sell_price_min_date"), now_utc)
                    if p > 0 and age <= MAX_PRICE_AGE_MIN: c_sell[(iid, q)] = (p, age)
                elif city == "Black Market":
                    p, age = int(row.get("buy_price_max") or 0), age_minutes(row.get("buy_price_max_date"), now_utc)
                    if p > 0 and age <= MAX_PRICE_AGE_MIN: bm_buy[(iid, q)] = (p, age)
        except Exception as exc: print(f"[Prices Error] {exc}")
        time.sleep(REQUEST_GAP_SEC)
    return c_sell, bm_buy

def fetch_black_market_history(item_ids):
    h_map = {}
    for batch in build_url_batches(sorted(set(item_ids))):
        if not bot_active: break
        try:
            rows = request_json(f"{AODP_BASE}/history/{','.join(batch)}.json", {"locations": "Black Market", "time-scale": 24, "qualities": "1,2,3"})
            for e in rows:
                iid, q, data = e.get("item_id"), int(e.get("quality") or 1), e.get("data") or []
                if not iid or not data: continue
                latest = max(data, key=lambda pt: pt.get("timestamp") or 0)
                h_map[(iid, q)] = (int(latest.get("item_count") or 0), int(latest.get("avg_price") or 0))
        except Exception as exc: print(f"[History Error] {exc}")
        time.sleep(REQUEST_GAP_SEC)
    return h_map
def fmt(v): return f"{int(v):,}".replace(",", " ")

def register_telegram_commands():
    if not TELEGRAM_BOT_TOKEN: return
    cmds = [
        {"command": "scan", "description": "Просканировать рынок сейчас"},
        {"command": "status", "description": "Проверить статус бота"},
        {"command": "start", "description": "Включить бота и кнопки"},
        {"command": "stop", "description": "Поставить бота на паузу"},
    ]
    try: session.post(f"https://telegram.org{TELEGRAM_BOT_TOKEN}/setMyCommands", json={"commands": cmds}, timeout=15)
    except Exception: pass

def send_tg_message(msg, with_kb=True):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID: return
    url = f"https://telegram.org{TELEGRAM_BOT_TOKEN}/sendMessage"
    chunks, cur = [], ""
    for part in msg.split("\n\n---BLOCK---\n\n"):
        if cur and len(cur) + len(part) + 2 > 3800:
            chunks.append(cur); cur = part
        else: cur = f"{cur}\n\n{part}" if cur else part
    if cur: chunks.append(cur)
    for i, chunk in enumerate(chunks):
        payload = {"chat_id": TELEGRAM_CHAT_ID, "text": chunk, "parse_mode": "HTML", "disable_web_page_preview": True}
        if with_kb and i == len(chunks) - 1: payload["reply_markup"] = MAIN_KEYBOARD
        try:
            session.post(url, json=payload, timeout=20).raise_for_status()
            time.sleep(0.4)
        except Exception as exc: print(f"[TG Error] {exc}")

def build_telegram_report(verified, cand_cnt, elapsed, materials):
    q_names = {1: "Обычное", 2: "Хорошее", 3: "Выдающееся"}
    m_names = {"RUNE": "Руны", "SOUL": "Души", "RELIC": "Реликвии"}
    top = verified[:15]
    blocks = [f"🔨 <b>Caerleon → Black Market</b>\n⏱ Скан: <b>{elapsed:.1f}с</b> | Кандидатов: <b>{cand_cnt}</b>\n✅ Ликвидных: <b>{len(verified)}</b> | Топ: <b>{len(top)}</b>"]
    shop, tot_prof, tot_cost = {}, 0, 0
    for d in top:
        name = html.escape(item_names_ru.get(d["base_id"], d["base_id"]))
        qty = d["rec_qty"]
        blocks.append(
            f"⚔️ <b>{d['tier']}.{d['from_e']}→{d['tier']}.{d['to_e']} | {name}</b> ({q_names.get(d['qual'], '')})\n"
            f"📦 Партия: <b>{qty} шт.</b> (спрос BM: {d['daily_vol']} шт/д)\n"
            f"🛒 Заготовка: <b>{fmt(d['item_buy_price'])}</b> 🥈 ({d['buy_age']}м)\n"
            f"🔮 Материалы: {html.escape(d['mats_desc'])} = <b>{fmt(d['mats_cost'])}</b> 🥈\n"
            f"☠️ Сдать BM: <b>{fmt(d['bm_sell_price'])}</b> 🥈 ({d['bm_age']}м)\n"
            f"💰 <b>Профит: +{fmt(d['profit_silver'])} 🥈/шт (+{d['profit_pct']:.1f}%)</b> | За {qty} шт: <b>+{fmt(d['profit_silver']*qty)} 🥈</b>"
        )
        tot_prof += d["profit_silver"] * qty
        tot_cost += d["total_cost"] * qty
        for m in d["req_mats"]: shop[(d["tier"], m)] = shop.get((d["tier"], m), 0) + d["mat_qty"] * qty
    if shop:
        s_lines, m_cost = [f"🧾 <b>Закупка материалов на партию (топ-{len(top)}):</b>"], 0
        for (t, m), q in sorted(shop.items()):
            p, age = materials.get((t, m), (0, 9999))
            m_cost += q * p
            s_lines.append(f"• <b>[{t}] {m_names.get(m, m)}:</b> {q:,} шт. × {fmt(p)} = <b>{fmt(q*p)}</b> 🥈 ({age}м)")
        s_lines.append(f"\n🧮 Материалы: <b>{fmt(m_cost)}</b> 🥈 | Бюджет: <b>{fmt(tot_cost)}</b> 🥈\n📈 Прибыль партии: <b>+{fmt(tot_prof)}</b> 🥈")
        blocks.append("\n".join(s_lines))
    return "\n\n---BLOCK---\n\n".join(blocks)
def scan_caerleon_crafting(notify_empty=False):
    if not scan_lock.acquire(blocking=False): return
    start_ts = time.time()
    try:
        if not base_items_list: load_catalog()
        now_utc = datetime.now(timezone.utc)
        materials = fetch_materials_prices()
        if not materials:
            msg = "Нет свежих цен на руны/души/реликвии в Caerleon."
            status_info["last_error"] = msg
            if notify_empty: send_tg_message(f"⚠️ {msg}")
            return
        variants = [build_variant_id(b, e) for b in base_items_list for e in (0, 1, 2, 3)]
        c_sell, bm_buy = fetch_prices_for_variants(variants, now_utc)
        if not bot_active: return
        cands = []
        for bid in base_items_list:
            t, mq = bid.split("_")[0], get_enchant_material_count(bid)
            for fe, te, reqs in ((0,1,("RUNE",)), (1,2,("SOUL",)), (2,3,("RELIC",)), (0,2,("RUNE","SOUL"))):
                m_cost, m_desc, miss = 0, [], False
                for mt in reqs:
                    info = materials.get((t, mt))
                    if not info: miss = True; break
                    m_cost += info[0] * mq
                    m_desc.append(f"{mq} {mt} по {fmt(info[0])}")
                if miss: continue
                sid, did = build_variant_id(bid, fe), build_variant_id(bid, te)
                for q in (1, 2, 3):
                    sd, dd = c_sell.get((sid, q)), bm_buy.get((did, q))
                    if not sd or not dd: continue
                    tot = sd[0] + m_cost
                    prof = (dd[0] * BM_TAX_MULTIPLIER) - tot
                    pct = (prof / tot) * 100.0
                    if prof >= MIN_PROFIT_SILVER and pct >= MIN_PROFIT_PCT:
                        cands.append({"base_id": bid, "dst_id": did, "tier": t, "from_e": fe, "to_e": te, "qual": q, "mat_qty": mq, "req_mats": reqs, "item_buy_price": sd[0], "buy_age": sd[1], "mats_desc": "+".join(m_desc), "mats_cost": m_cost, "total_cost": tot, "bm_sell_price": dd[0], "bm_age": dd[1], "profit_silver": int(prof), "profit_pct": pct})
        verified, h_map = [], fetch_black_market_history([c["dst_id"] for c in cands]) if cands else {}
        for c in cands:
            vol, avg = h_map.get((c["dst_id"], c["qual"]), (0, 0))
            if vol >= MIN_DAILY_VOLUME and avg > 0 and c["bm_sell_price"] <= avg * 1.6:
                c.update({"daily_vol": vol, "avg_24h": avg, "rec_qty": max(1, min(BATCH_MULTIPLIER, vol // 5))})
                verified.append(c)
        verified.sort(key=lambda x: x["profit_silver"], reverse=True)
        elapsed = round(time.time() - start_ts, 1)
        status_info.update({"last_scan": datetime.now(ZoneInfo("Europe/Kyiv")).strftime("%Y-%m-%d %H:%M:%S"), "scan_duration_sec": elapsed, "signals_found": len(verified), "last_error": None})
        if verified: send_tg_message(build_telegram_report(verified, len(cands), elapsed, materials))
        elif notify_empty: send_tg_message(f"ℹ️ Скан за {elapsed}с: выгодных рецептов не найдено.")
    except Exception as exc:
        status_info["last_error"] = str(exc)
        if notify_empty: send_tg_message(f"❌ Ошибка: {html.escape(str(exc))}")
    finally: scan_lock.release()

def telegram_command_listener():
    global bot_active
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID: return
    register_telegram_commands()
    offset, base_url = 0, f"https://telegram.org{TELEGRAM_BOT_TOKEN}"
    try:
        u = session.get(f"{base_url}/getUpdates", params={"timeout": 1}, timeout=10).json().get("result") or []
        if u: offset = u[-1]["update_id"] + 1
    except Exception: pass
    while True:
        try:
            for upd in session.get(f"{base_url}/getUpdates", params={"offset": offset, "timeout": 25}, timeout=35).json().get("result") or []:
                offset = upd["update_id"] + 1
                msg = upd.get("message") or {}
                if str(msg.get("chat", {}).get("id", "")) != str(TELEGRAM_CHAT_ID): continue
                txt = (msg.get("text") or "").strip().lower()
                if txt.startswith("/start") or txt in ("старт", "▶️ старт"):
                    bot_active = True; status_info["active"] = True
                    send_tg_message("▶️ <b>Мониторинг запущен!</b> Запускаю скан...")
                    threading.Thread(target=scan_caerleon_crafting, args=(True,), daemon=True).start()
                elif txt.startswith("/stop") or txt in ("стоп", "соп", "⏸️ стоп"):
                    bot_active = False; status_info["active"] = False
                    send_tg_message("⏸️ <b>Мониторинг на паузе.</b>")
                elif txt.startswith("/scan") or txt in ("скан", "🔍 скан сейчас"):
                    if scan_lock.locked(): send_tg_message("⏳ Скан уже идёт.")
                    else:
                        send_tg_message("🔍 Запускаю скан рынка...")
                        threading.Thread(target=scan_caerleon_crafting, args=(True,), daemon=True).start()
                elif txt.startswith("/status") or txt in ("статус", "📊 статус"):
                    st = "🟢 Активен" if bot_active else "⏸️ Пауза"
                    send_tg_message(f"📊 <b>Статус:</b> {st}\n🕒 Скан: <code>{status_info['last_scan']}</code> ({status_info['scan_duration_sec']}с)\n🎯 Связок: {status_info['signals_found']}")
        except Exception: time.sleep(5)

def worker_loop():
    while True:
        if bot_active: scan_caerleon_crafting(False)
        time.sleep(POLL_INTERVAL_SEC)

@app.route("/")
@app.route("/health")
def health():
    return jsonify({"status": "running", "stats": status_info}), 200

if __name__ == "__main__":
    threading.Thread(target=telegram_command_listener, daemon=True).start()
    threading.Thread(target=worker_loop, daemon=True).start()
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 10000)))
