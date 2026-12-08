import os
import re
import io
import csv
import json
import time
import hmac
import html
import hashlib
import logging
import threading
import urllib.parse
from datetime import datetime, timedelta, timezone

import requests
import telebot
from telebot import types
from telebot.apihelper import ApiTelegramException
from flask import Flask, request, jsonify, send_file, make_response

# ============================================================
# 1. CONFIG, TIMEZONE & LOCKS
# ============================================================
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(threadName)s: %(message)s")
logger = logging.getLogger("vip_multibot")

MMT = timezone(timedelta(hours=6, minutes=30))
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOCAL_DB_PATH = os.path.join(BASE_DIR, "kenbs_multi_db.json")

BOT_TOKENS = {}
for idx, env_names in [(1, ("BOT_TOKEN_1", "BOT_TOKEN")), (2, ("BOT_TOKEN_2",)), (3, ("BOT_TOKEN_3",))]:
    for en in env_names:
        val = (os.environ.get(en) or "").strip()
        if val:
            BOT_TOKENS[idx] = val
            break

if not BOT_TOKENS:
    raise RuntimeError("BOT_TOKEN_1 (or BOT_TOKEN) is required.")

ADMIN_IDS = []
for part in (os.environ.get("ADMIN_IDS") or os.environ.get("ADMIN_ID") or "").split(","):
    part = part.strip()
    if part.lstrip("-").isdigit():
        ADMIN_IDS.append(int(part))
ADMIN_ID_SET = set(ADMIN_IDS)

def _int_env(name):
    v = (os.environ.get(name) or "").strip()
    return int(v) if v and v.lstrip("-").isdigit() else None

DB_CHANNEL_ID = _int_env("DB_CHANNEL_ID")
SLIP_ARCHIVE_CHANNEL_ID = _int_env("SLIP_ARCHIVE_CHANNEL_ID")
BASE_URL = (os.environ.get("BASE_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
PORT = int(os.environ.get("PORT", "10000"))
KEEP_AWAKE_SECONDS = int(os.environ.get("KEEP_AWAKE_SECONDS", "240"))

db_lock = threading.RLock()
order_lock = threading.Lock()
jr_lock = threading.Lock()

bots = {}
bot_infos = {}
admin_states = {}

# ============================================================
# 2. STYLED BUTTON & HELPERS
# ============================================================
class StyledButton(types.InlineKeyboardButton):
    def __init__(self, text, style=None, **kwargs):
        super().__init__(text=text, **kwargs)
        self.style = style

    def to_dict(self):
        d = super().to_dict()
        if self.style in ("primary", "success", "danger"):
            d["style"] = self.style
        return d

def now_mmt():
    return datetime.now(MMT)

def fmt_mmt(dt=None):
    return (dt or now_mmt()).strftime("%Y-%m-%d %H:%M:%S")

def today_str_mmt():
    return now_mmt().strftime("%Y-%m-%d")

def parse_mmt_dt(s):
    if not s:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(s[:19] if len(fmt) > 10 else s[:10], fmt).replace(tzinfo=MMT)
        except Exception:
            continue
    return None

def fmt_num(n):
    try:
        return f"{int(round(float(n))):,}"
    except Exception:
        return "0"

def fmt_ks(n):
    return f"{fmt_num(n)} Ks"

def parse_price_int(val):
    if isinstance(val, (int, float)):
        return int(val)
    digits = re.sub(r"[^\d]", "", str(val or ""))
    return int(digits) if digits else 0

def esc(val):
    return html.escape(str(val if val is not None else ""))

def get_primary_bot_idx():
    return 1 if 1 in bots else sorted(bots.keys())[0]

def get_primary_bot():
    return bots[get_primary_bot_idx()]

def get_bot_label(bot_idx):
    info = bot_infos.get(bot_idx) or {}
    return f"Bot {bot_idx} (@{info['username']})" if info.get("username") else f"Bot {bot_idx}"

def get_miniapp_url(bot_idx, pkg=None):
    if not BASE_URL.startswith("https://"):
        return None
    q = {"bot": str(bot_idx)}
    if pkg:
        q["pkg"] = str(pkg)
    return f"{BASE_URL}/miniapp/upload?{urllib.parse.urlencode(q)}"

def make_webapp_button(text, bot_idx, pkg=None, style="success"):
    url = get_miniapp_url(bot_idx, pkg=pkg)
    if url:
        return StyledButton(text, style=style, web_app=types.WebAppInfo(url=url))
    return StyledButton(text, style=style, callback_data="no_https_url")

def send_long_message(bot_obj, cid, text, parse_mode="HTML", reply_markup=None):
    max_len = 3900
    if len(text) <= max_len:
        return bot_obj.send_message(cid, text, parse_mode=parse_mode, reply_markup=reply_markup, disable_web_page_preview=True)
    parts, rem = [], text
    while rem:
        if len(rem) <= max_len:
            parts.append(rem)
            break
        idx = rem.rfind("\n", 0, max_len)
        idx = idx if idx > 0 else max_len
        parts.append(rem[:idx])
        rem = rem[idx:].lstrip("\n")
    last = None
    for i, chunk in enumerate(parts):
        last = bot_obj.send_message(cid, chunk, parse_mode=parse_mode, reply_markup=(reply_markup if i == len(parts) - 1 else None), disable_web_page_preview=True)
    return last

# ============================================================
# 3. DATABASE (CHANNEL BIO JSON DB + LOCAL BACKUP)
# ============================================================
def default_db():
    return {
        "bot_open": True,
        "bot_states": {"1": True, "2": True, "3": True},
        "poster_link": "https://t.me/+f6ZEADkKaZQwNmRl",
        "special_price": "2,000 Ks",
        "contacts": ["@moon_translate25", "@beststoryken"],
        "payments": [{"type": "KPay", "number": "09764199664", "name": "Min Zayar Oo"}],
        "packages": {
            "1": {"key": "1", "name": "1 Movie", "price": "1,000 Ks", "link": "", "open": True, "is_upgrade": False, "movies": 1, "from_tier": 0, "to_tier": 0},
            "10": {"key": "10", "name": "10 Movies", "price": "5,000 Ks", "link": "", "open": True, "is_upgrade": False, "movies": 10, "from_tier": 0, "to_tier": 10},
            "20": {"key": "20", "name": "20 Movies", "price": "6,000 Ks", "link": "", "open": True, "is_upgrade": False, "movies": 20, "from_tier": 0, "to_tier": 20},
            "30": {"key": "30", "name": "30 Movies", "price": "8,000 Ks", "link": "", "open": True, "is_upgrade": False, "movies": 30, "from_tier": 0, "to_tier": 30},
            "upg_10_20": {"key": "upg_10_20", "name": "⬆️ Upgrade (10 → 20)", "price": "2,000 Ks", "link": "", "open": True, "is_upgrade": True, "from_tier": 10, "to_tier": 20},
            "upg_10_30": {"key": "upg_10_30", "name": "⬆️ Upgrade (10 → 30)", "price": "4,000 Ks", "link": "", "open": True, "is_upgrade": True, "from_tier": 10, "to_tier": 30},
            "upg_20_30": {"key": "upg_20_30", "name": "⬆️ Upgrade (20 → 30)", "price": "2,000 Ks", "link": "", "open": True, "is_upgrade": True, "from_tier": 20, "to_tier": 30},
            "upg_10_40": {"key": "upg_10_40", "name": "⬆️ Upgrade (10 → 40)", "price": "5,000 Ks", "link": "", "open": False, "is_upgrade": True, "from_tier": 10, "to_tier": 40},
            "upg_10_50": {"key": "upg_10_50", "name": "⬆️ Upgrade (10 → 50)", "price": "7,000 Ks", "link": "", "open": False, "is_upgrade": True, "from_tier": 10, "to_tier": 50},
            "upg_20_40": {"key": "upg_20_40", "name": "⬆️ Upgrade (20 → 40)", "price": "4,000 Ks", "link": "", "open": False, "is_upgrade": True, "from_tier": 20, "to_tier": 40},
            "upg_20_50": {"key": "upg_20_50", "name": "⬆️ Upgrade (20 → 50)", "price": "6,000 Ks", "link": "", "open": False, "is_upgrade": True, "from_tier": 20, "to_tier": 50},
            "upg_30_40": {"key": "upg_30_40", "name": "⬆️ Upgrade (30 → 40)", "price": "2,000 Ks", "link": "", "open": False, "is_upgrade": True, "from_tier": 30, "to_tier": 40},
            "upg_30_50": {"key": "upg_30_50", "name": "⬆️ Upgrade (30 → 50)", "price": "4,000 Ks", "link": "", "open": False, "is_upgrade": True, "from_tier": 30, "to_tier": 50},
            "upg_40_50": {"key": "upg_40_50", "name": "⬆️ Upgrade (40 → 50)", "price": "2,000 Ks", "link": "", "open": False, "is_upgrade": True, "from_tier": 40, "to_tier": 50},
        },
        "tier_groups": {
            "10": {"chat_id": None, "title": "", "value": 5000, "label": "10M ဟောင်း", "slot": "P.1"},
            "20": {"chat_id": None, "title": "", "value": 6000, "label": "20M ဟောင်း", "slot": "P.2"},
            "30": {"chat_id": None, "title": "", "value": 8000, "label": "30M ဟောင်း", "slot": "P.3"},
            "40": {"chat_id": None, "title": "", "value": 10000, "label": "40M ဟောင်း", "slot": "P.4"},
            "50": {"chat_id": None, "title": "", "value": 12000, "label": "50M ဟောင်း", "slot": "P.5"},
        },
        "orders": [],
        "expenses": [],
        "used_slips": {},
        "used_tx_ids": {},
        "tutorial_video": {"backup_chat_id": None, "backup_msg_id": None, "file_ids": {}, "caption": "🎥 <b>VIP Movie ဝယ်ယူနည်းနှင့် ပြေစာပို့နည်း လမ်းညွှန်</b>"},
        "users": {},
        "pending_jrs": {},
        "next_order_seq": 1001,
        "next_expense_seq": 101,
        "_db_msg_id": None,
        "_db_file_id": None,
    }

def merge_defaults(data):
    d = default_db()
    if not isinstance(data, dict):
        return d
    for k, v in d.items():
        if k not in data:
            data[k] = v
        elif v is not None and not isinstance(data[k], type(v)):
            data[k] = v
    for k, v in d["bot_states"].items():
        data["bot_states"].setdefault(k, v)
    for k, v in d["packages"].items():
        data["packages"].setdefault(k, v)
    for k, v in d["tier_groups"].items():
        if k not in data["tier_groups"] or not isinstance(data["tier_groups"][k], dict):
            data["tier_groups"][k] = v
        else:
            for tk, tv in v.items():
                data["tier_groups"][k].setdefault(tk, tv)
    for k, v in d["tutorial_video"].items():
        data["tutorial_video"].setdefault(k, v)
    return data

db = default_db()

def load_db():
    global db
    with db_lock:
        loaded = None
        if DB_CHANNEL_ID and bots:
            try:
                pbot = get_primary_bot()
                desc = getattr(pbot.get_chat(DB_CHANNEL_ID), "description", "") or ""
                m = re.search(r"DB:(\{.*?\})", desc, re.DOTALL)
                if m:
                    meta = json.loads(m.group(1))
                    if meta.get("m") and meta.get("f"):
                        raw = pbot.download_file(pbot.get_file(meta["f"]).file_path)
                        loaded = json.loads(raw.decode("utf-8"))
                        loaded["_db_msg_id"] = meta["m"]
                        loaded["_db_file_id"] = meta["f"]
                        logger.info(f"Loaded DB from DB_CHANNEL_ID bio (msg={meta['m']})")
            except Exception as e:
                logger.warning(f"Channel DB load skipped: {e}")

        if loaded is None and os.path.exists(LOCAL_DB_PATH):
            try:
                with open(LOCAL_DB_PATH, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
            except Exception as e:
                logger.warning(f"Local DB load failed: {e}")

        db = merge_defaults(loaded)
        with open(LOCAL_DB_PATH, "w", encoding="utf-8") as f:
            json.dump(db, f, ensure_ascii=False, indent=2)

def save_db(sync_channel=True):
    with db_lock:
        payload = json.dumps(db, ensure_ascii=False, indent=2).encode("utf-8")
        try:
            with open(LOCAL_DB_PATH, "w", encoding="utf-8") as f:
                f.write(payload.decode("utf-8"))
        except Exception as e:
            logger.error(f"Local DB save failed: {e}")

        if not sync_channel or not DB_CHANNEL_ID or not bots:
            return
        pbot = get_primary_bot()
        cap = f"📦 VIP Multi-Bot DB\n🕒 {fmt_mmt()}\n📊 Orders: {len(db['orders'])} | Expenses: {len(db['expenses'])}"

        def _send_new():
            buf = io.BytesIO(payload)
            buf.name = "kenbs_multi_db.json"
            s = pbot.send_document(DB_CHANNEL_ID, buf, caption=cap)
            db["_db_msg_id"] = s.message_id
            db["_db_file_id"] = s.document.file_id

        try:
            if db.get("_db_msg_id"):
                try:
                    buf = io.BytesIO(payload)
                    buf.name = "kenbs_multi_db.json"
                    ed = pbot.edit_message_media(types.InputMediaDocument(media=buf, caption=cap), chat_id=DB_CHANNEL_ID, message_id=db["_db_msg_id"])
                    db["_db_msg_id"] = ed.message_id
                    db["_db_file_id"] = ed.document.file_id
                except ApiTelegramException as ae:
                    if "not modified" not in str(ae).lower():
                        _send_new()
            else:
                _send_new()

            if db.get("_db_msg_id") and db.get("_db_file_id"):
                bio = f'DB:{json.dumps({"m": db["_db_msg_id"], "f": db["_db_file_id"]}, separators=(",", ":"))}'
                try:
                    pbot.set_chat_description(DB_CHANNEL_ID, bio)
                except ApiTelegramException:
                    pass
        except Exception as e:
            logger.error(f"DB channel sync failed: {e}")

# ============================================================
# 4. PACKAGE, USER & COMMAND SCOPE HELPERS
# ============================================================
def is_bot_available(bot_idx):
    with db_lock:
        return bool(db.get("bot_open", True)) and bool(db.get("bot_states", {}).get(str(bot_idx), True))

def get_regular_packages(only_open=True):
    with db_lock:
        pkgs = [p for p in db["packages"].values() if not p.get("is_upgrade") and (not only_open or p.get("open", True))]
    return sorted(pkgs, key=lambda x: (x.get("movies", 999), parse_price_int(x.get("price"))))

def get_upgrade_packages(only_open=True):
    with db_lock:
        pkgs = [p for p in db["packages"].values() if p.get("is_upgrade") and (not only_open or p.get("open", True))]
    return sorted(pkgs, key=lambda x: (x.get("from_tier", 0), x.get("to_tier", 0)))

def classify_package_key(pkg_key, pkg_name=""):
    k, n = str(pkg_key or "").lower(), str(pkg_name or "").lower()
    if k in ("1", "special") or "1 movie" in n or "အထူးကား" in n:
        return "single"
    if k.startswith("upg_") or "upgrade" in n or "→" in n or "->" in n:
        return "upgrade"
    return "full"

def record_user_profile(user):
    if not user:
        return
    with db_lock:
        u = db["users"].setdefault(str(user.id), {})
        u.update({"id": user.id, "first_name": user.first_name or "", "last_name": user.last_name or "", "username": user.username or "", "last_seen": fmt_mmt()})
        u.setdefault("kb_bots", [])

def user_display_name(u):
    if isinstance(u, dict):
        fn = f"{u.get('first_name', '')} {u.get('last_name', '')}".strip()
        return fn or (f"@{u['username']}" if u.get("username") else str(u.get("id", "User")))
    fn = f"{getattr(u, 'first_name', '') or ''} {getattr(u, 'last_name', '') or ''}".strip()
    un = getattr(u, "username", None)
    return fn or (f"@{un}" if un else str(getattr(u, "id", "User")))

def setup_bot_commands():
    cust_cmds = [
        types.BotCommand("start", "🏠 မူလမီနူး ဖွင့်ရန်"),
        types.BotCommand("pay", "🧾 ငွေလွှဲပြေစာ ပို့ရန်"),
        types.BotCommand("poster", "🖼️ Poster Channel ကြည့်ရန်"),
        types.BotCommand("guide", "🎥 ဝယ်နည်း / အကူအညီ"),
    ]
    adm_cmds = [
        types.BotCommand("admin", "⚙️ Admin Control Panel"),
        types.BotCommand("report", "📊 အဝင်/အထွက် စာရင်းချုပ်"),
        types.BotCommand("export", "📥 Excel/CSV ဖိုင်ထုတ်ရန်"),
        types.BotCommand("find", "🔍 Customer ရှာဖွေစစ်ဆေးရန်"),
        types.BotCommand("settings", "🛠️ System Settings ကြည့်ရန်"),
        types.BotCommand("start", "🏠 Customer မူလမီနူး"),
    ]
    for b_idx, b_obj in bots.items():
        try:
            b_obj.set_my_commands(cust_cmds, scope=types.BotCommandScopeDefault())
            for aid in ADMIN_IDS:
                try:
                    b_obj.set_my_commands(adm_cmds, scope=types.BotCommandScopeChat(chat_id=aid))
                except Exception:
                    pass
        except Exception as e:
            logger.warning(f"Command setup failed for bot {b_idx}: {e}")

# ============================================================
# 5. CUSTOMER UI
# ============================================================
def build_persistent_reply_keyboard(bot_idx):
    rk = types.ReplyKeyboardMarkup(resize_keyboard=True, is_persistent=True)
    url = get_miniapp_url(bot_idx)
    btn_pay = types.KeyboardButton("🧾 ပြေစာပို့ရန်", web_app=types.WebAppInfo(url=url)) if url else types.KeyboardButton("🧾 ပြေစာပို့ရန်")
    rk.row(types.KeyboardButton("🏠 မူလမီနူး"), btn_pay)
    return rk

def build_home_text_and_markup(bot_idx):
    with db_lock:
        contacts = " | ".join(db.get("contacts") or [])
        sp = db.get("special_price", "2,000 Ks")
    text = (
        f"🎬 <b>VIP Movie Multi-Bot</b> မှ ကြိုဆိုပါတယ်!\n\n"
        f"• အဖွဲ့ဝင်အသစ်ဝင်လိုပါက <b>VIP ဝင်မယ်</b> ကို နှိပ်ပါ။\n"
        f"• Member ဟောင်းများ <b>သက်တမ်းတိုး / Upgrade</b> ကို နှိပ်ပါ။\n"
        f"• 1 Movie (အထူးကား): <b>{esc(sp)}</b>\n\n"
        f"⚠️ <b>အရေးကြီးသတိပေးချက်:</b>\n"
        f"မန်ဘာအသစ်ဖြစ်စေ၊ <b>သက်တမ်းတိုး / Upgrade</b> ဖြစ်စေ ငွေလွှဲပြီးပါက Chat ထဲ ပုံတိုက်ရိုက်မပို့ဘဲ "
        f"<b>«🧾 ငွေလွှဲပြေစာ ပို့ရန်»</b> ခလုတ်မှသာ မဖြစ်မနေ ပေးပို့ပါ။\n\n"
        f"📩 ဆက်သွယ်ရန်: {esc(contacts)}"
    )
    mk = types.InlineKeyboardMarkup()
    mk.row(StyledButton("🎬 VIP ဝင်မယ် / ဈေးနှုန်းကြည့်မယ်", style="primary", callback_data="menu_vip"))
    mk.row(StyledButton("🔄 သက်တမ်းတိုး / Upgrade လုပ်မယ်", callback_data="menu_upgrade"))
    mk.row(make_webapp_button("🧾 ငွေလွှဲပြေစာ ပို့ရန်", bot_idx, style="success"))
    mk.row(StyledButton("🖼️ Poster များ", callback_data="menu_poster"), StyledButton("🎥 ဝယ်နည်း / အကူအညီ", callback_data="menu_guide"))
    mk.row(StyledButton("📋 ကျွန်ုပ်၏ Order များ", callback_data="my_orders"))
    return text, mk

def send_home_menu(bot_idx, cid, user=None):
    b_obj = bots[bot_idx]
    if not is_bot_available(bot_idx) and (not user or user.id not in ADMIN_ID_SET):
        b_obj.send_message(cid, "⛔ <b>ယခု Bot ကို ခေတ္တပိတ်ထားပါသည်။</b>", parse_mode="HTML")
        return
    need_kb = False
    if user:
        record_user_profile(user)
        with db_lock:
            kb_bots = db["users"][str(user.id)].setdefault("kb_bots", [])
            if bot_idx not in kb_bots:
                kb_bots.append(bot_idx)
                need_kb = True
                save_db(sync_channel=False)
    if need_kb:
        try:
            b_obj.send_message(cid, "✨ <b>မင်္ဂလာပါ!</b> အောက်ခြေခလုတ်များ အသင့်ဖြစ်ပါပြီ။", parse_mode="HTML", reply_markup=build_persistent_reply_keyboard(bot_idx))
        except Exception:
            pass
    text, mk = build_home_text_and_markup(bot_idx)
    b_obj.send_message(cid, text, parse_mode="HTML", reply_markup=mk, disable_web_page_preview=True)

def build_package_detail(bot_idx, pkg_key):
    with db_lock:
        pkg = db["packages"].get(pkg_key)
        payments = list(db.get("payments", []))
        sp = db.get("special_price", "2,000 Ks")
    if not pkg or not pkg.get("open", True):
        return None, None
    pay_lines = "\n".join([f"• <b>{esc(p.get('type'))}</b>: <code>{esc(p.get('number'))}</code> ({esc(p.get('name'))})" for p in payments]) or "• Admin ထံ မေးမြန်းပါ"
    extra = f"\n• 1 Movie (အထူးကား): <b>{esc(sp)}</b>" if pkg_key == "1" else ""
    text = (
        f"📦 <b>{esc(pkg['name'])}</b>\n💰 ကျသင့်ငွေ: <b>{esc(pkg['price'])}</b>{extra}\n\n"
        f"💳 <b>ငွေလွှဲရန် အကောင့်များ:</b>\n{pay_lines}\n\n"
        f"⚠️ <b>သတိပေးချက်:</b> မန်ဘာအသစ်ဖြစ်စေ၊ <b>သက်တမ်းတိုး / Upgrade</b> ဖြစ်စေ Chat ထဲ ပုံတိုက်ရိုက်မပို့ဘဲ "
        f"အောက်ပါ <b>«🧾 ငွေလွှဲပြေစာ ပို့ရန်»</b> ခလုတ်မှသာ ပေးပို့ပါ။"
    )
    mk = types.InlineKeyboardMarkup()
    link = (pkg.get("link") or "").strip()
    if not link and pkg.get("is_upgrade") and pkg.get("to_tier"):
        with db_lock:
            tp = db["packages"].get(str(pkg["to_tier"]))
            link = (tp.get("link") or "").strip() if tp else ""
    if link:
        mk.row(StyledButton("🔗 VIP Channel သို့ Join Request ပို့ရန်", style="primary", url=link))
    mk.row(make_webapp_button("🧾 ငွေလွှဲပြေစာ ပို့ရန်", bot_idx, pkg=pkg_key, style="success"))
    mk.row(StyledButton("⬅️ နောက်သို့", callback_data="menu_upgrade" if pkg.get("is_upgrade") else "menu_vip"))
    return text, mk

# ============================================================
# 6. JOIN REQUEST VERIFICATION & LIVE MULTI-BOT SYNC
# ============================================================
def check_user_existing_tiers(user_id, exclude_chat_id=None):
    with db_lock:
        tiers = dict(db.get("tier_groups", {}))
    found, max_val, max_lbl = [], 0, ""
    for tk in sorted(tiers.keys(), key=lambda x: int(x) if str(x).isdigit() else 999):
        t = tiers[tk]
        cid = t.get("chat_id")
        if not cid or cid == exclude_chat_id:
            continue
        is_mem = False
        for b_obj in bots.values():
            try:
                if b_obj.get_chat_member(cid, user_id).status in ("member", "administrator", "creator"):
                    is_mem = True
                break
            except Exception:
                continue
        if is_mem:
            val = int(t.get("value", 0))
            found.append({"tier": tk, "slot": t.get("slot", ""), "label": t.get("label", ""), "value": val, "title": t.get("title", "")})
            if val >= max_val:
                max_val = val
                max_lbl = t.get("label") or f"{tk}M ဟောင်း"
    return found, max_val, max_lbl

def evaluate_join_request_payment(user_id, target_chat_id):
    existing, max_ext_val, max_ext_lbl = check_user_existing_tiers(user_id, exclude_chat_id=target_chat_id)
    with db_lock:
        is_tier_target, req_val, target_slot = False, 0, ""
        for t in db.get("tier_groups", {}).values():
            if t.get("chat_id") == target_chat_id:
                is_tier_target = True
                req_val = int(t.get("value", 0))
                target_slot = t.get("slot", "")
                break
        single_tot = upgrade_tot = full_tot = pending_cnt = 0
        for o in db.get("orders", []):
            if o.get("user_id") != user_id:
                continue
            if o.get("status") == "pending":
                pending_cnt += 1
            elif o.get("status") == "approved":
                amt = int(o.get("amount", 0))
                cat = classify_package_key(o.get("package_key"), o.get("package_name"))
                if cat == "single":
                    single_tot += amt
                elif cat == "upgrade":
                    upgrade_tot += amt
                else:
                    full_tot += amt

    has_full_in_bot = full_tot > 0
    tier_paid = (full_tot + upgrade_tot) if has_full_in_bot else (max_ext_val + upgrade_tot)
    all_bot = single_tot + full_tot + upgrade_tot

    if is_tier_target:
        if full_tot == 0 and upgrade_tot == 0:
            style = "danger"
            btn_text = f"🔴 Upgrade မလွှဲရသေး ({max_ext_lbl}: {fmt_num(max_ext_val)} Ks)" if max_ext_val > 0 else "🔴 ငွေမလွှဲရသေးပါ (0 Ks)"
        elif tier_paid < req_val:
            style = "danger"
            btn_text = f"🔴 ငွေမပြည့်သေး ({fmt_num(tier_paid)} / {fmt_num(req_val)} Ks)"
        else:
            style = "success"
            if not has_full_in_bot and max_ext_val > 0:
                btn_text = f"🟢 ငွေပြည့်ပြီး (ဟောင်း {fmt_num(max_ext_val)} + Upg {fmt_num(upgrade_tot)} = {fmt_num(tier_paid)} Ks)"
            else:
                btn_text = f"🟢 ငွေပြည့်ပြီး : {fmt_num(tier_paid)} Ks"
    else:
        if all_bot > 0:
            style = "success"
            btn_text = f"🟢 ငွေလွှဲပြီး : {fmt_num(all_bot)} Ks"
        else:
            style = "danger"
            btn_text = f"🔴 ငွေမလွှဲရသေးပါ ({max_ext_lbl}: {fmt_num(max_ext_val)} Ks)" if max_ext_val > 0 else "🔴 ငွေမလွှဲရသေးပါ (0 Ks)"

    if len(btn_text) > 62:
        btn_text = f"🟢 ငွေပြည့်ပြီး : {fmt_num(tier_paid)} Ks" if style == "success" else f"🔴 Upgrade မလွှဲရသေး ({fmt_num(max_ext_val)} Ks)"

    tier_desc = ", ".join([f"{x['slot']}({fmt_num(x['value'])})" for x in existing]) or "မရှိ"
    alert_text = (
        f"💳 ငွေတိုက်စစ်မှု\n"
        f"• Full Pkg: {fmt_ks(full_tot)}\n"
        f"• Upgrade: {fmt_ks(upgrade_tot)}\n"
        f"• 1 Movie: {fmt_ks(single_tot)}\n"
        f"• ဟောင်း Tier: {tier_desc}\n"
        f"• Target: {target_slot or 'General'} ({fmt_ks(req_val) if is_tier_target else 'Non-Tier'})\n"
        f"• စုစုပေါင်း: {fmt_ks(tier_paid if is_tier_target else all_bot)}\n"
        f"• Pending: {pending_cnt} ခု"
    )[:195]
    return {"style": style, "btn_text": btn_text, "alert_text": alert_text}

def build_jr_markup(jr_key, eval_res):
    mk = types.InlineKeyboardMarkup()
    mk.row(StyledButton(eval_res["btn_text"], style=eval_res["style"], callback_data=f"jr_info:{jr_key}"))
    mk.row(StyledButton("✅ Accept", style="success", callback_data=f"jr_ok:{jr_key}"), StyledButton("❌ Decline", style="danger", callback_data=f"jr_no:{jr_key}"))
    return mk

def refresh_waiting_join_requests(user_id):
    with jr_lock, db_lock:
        keys = [k for k, v in db.get("pending_jrs", {}).items() if v.get("user_id") == user_id and v.get("status") == "pending"]
    for jr_key in keys:
        with db_lock:
            jr = db["pending_jrs"].get(jr_key)
            if not jr:
                continue
            target_cid, admin_msgs = jr["chat_id"], list(jr.get("admin_msgs", []))
        mk = build_jr_markup(jr_key, evaluate_join_request_payment(user_id, target_cid))
        for m in admin_msgs:
            b_obj = bots.get(m["bot_idx"])
            if b_obj:
                try:
                    b_obj.edit_message_reply_markup(chat_id=m["chat_id"], message_id=m["message_id"], reply_markup=mk)
                except Exception:
                    pass

def handle_join_request_event(bot_idx, req):
    user, chat = req.from_user, req.chat
    uid, cid = user.id, chat.id
    jr_key = f"{cid}:{uid}"
    record_user_profile(user)
    b_obj = bots[bot_idx]
    send_dm = False

    with jr_lock, db_lock:
        jr = db["pending_jrs"].get(jr_key)
        now_ts = time.time()
        if not jr or jr.get("status") != "pending" or (now_ts - jr.get("created_ts", 0) > 7200 and not jr.get("admin_msgs")):
            jr = {
                "jr_key": jr_key, "chat_id": cid, "chat_title": chat.title or str(cid),
                "user_id": uid, "user_name": user_display_name(user), "username": user.username or "",
                "status": "pending", "created_ts": now_ts, "created_at": fmt_mmt(),
                "customer_dm_sent": False, "admin_msgs": [], "notified_bots": [],
            }
            db["pending_jrs"][jr_key] = jr
        if not jr["customer_dm_sent"]:
            jr["customer_dm_sent"] = True
            send_dm = True
        if bot_idx in jr.get("notified_bots", []):
            save_db(sync_channel=False)
            return
        jr["notified_bots"].append(bot_idx)
        save_db(sync_channel=False)

    if send_dm:
        dm_mk = types.InlineKeyboardMarkup()
        dm_mk.row(make_webapp_button("🧾 ငွေလွှဲပြေစာ ပို့ရန်", bot_idx, style="success"))
        dm_mk.row(StyledButton("🏠 မူလမီနူး", callback_data="back_home"))
        try:
            b_obj.send_message(
                uid,
                f"👋 မင်္ဂလာပါ <b>{esc(user_display_name(user))}</b>!\n\n"
                f"📌 <b>{esc(chat.title or 'VIP Channel')}</b> သို့ Join Request ပို့ထားသည်ကို လက်ခံရရှိပါသည်။\n\n"
                f"⚠️ <b>သတိပေးချက်:</b> မန်ဘာအသစ်ဖြစ်စေ၊ <b>သက်တမ်းတိုး / Upgrade</b> ဖြစ်စေ ငွေလွှဲပြီးပါက Chat ထဲ ပုံတိုက်ရိုက်မပို့ဘဲ "
                f"အောက်ပါ <b>«🧾 ငွေလွှဲပြေစာ ပို့ရန်»</b> ခလုတ်မှသာ ပြေစာတင်ပေးပါ။",
                parse_mode="HTML", reply_markup=dm_mk,
            )
        except Exception:
            pass

    mk = build_jr_markup(jr_key, evaluate_join_request_payment(uid, cid))
    uname = f"@{user.username}" if user.username else "မရှိ"
    adm_txt = (
        f"🚪 <b>Join Request ({esc(get_bot_label(bot_idx))})</b>\n━━━━━━━━━━━━━━\n"
        f"📢 Channel: <b>{esc(chat.title or str(cid))}</b>\n"
        f"👤 Name: <b>{esc(user_display_name(user))}</b> ({esc(uname)})\n"
        f"🆔 User ID: <code>{uid}</code>\n🕒 {fmt_mmt()}\n\n"
        f"<i>(Reply ထောက်၍ Customer ဆီ စာပြန်ပို့နိုင်သည်)</i>"
    )
    new_msgs = []
    for aid in ADMIN_IDS:
        try:
            s = b_obj.send_message(aid, adm_txt, parse_mode="HTML", reply_markup=mk)
            new_msgs.append({"bot_idx": bot_idx, "chat_id": aid, "message_id": s.message_id})
        except Exception:
            pass
    if new_msgs:
        with jr_lock, db_lock:
            if jr_key in db["pending_jrs"]:
                db["pending_jrs"][jr_key]["admin_msgs"].extend(new_msgs)
                save_db(sync_channel=False)

# ============================================================
# 7. ORDER NOTIFICATIONS & SYNC
# ============================================================
def build_order_admin_caption(order):
    st = order.get("status", "pending")
    badge = {"pending": "⏳ PENDING", "approved": "✅ APPROVED", "rejected": "❌ REJECTED"}.get(st, st)
    uname = f"@{order['username']}" if order.get("username") else "မရှိ"
    extra = ""
    if st == "approved":
        extra = f"\n✅ Approved by: <code>{order.get('approved_by')}</code> ({order.get('approved_at')})"
    elif st == "rejected":
        extra = f"\n❌ Rejected by: <code>{order.get('rejected_by')}</code> ({order.get('rejected_at')})"
    return (
        f"🧾 <b>ငွေလွှဲပြေစာ [{badge}]</b>\n━━━━━━━━━━━━━━\n"
        f"🆔 Order ID: <code>{esc(order['order_id'])}</code>\n"
        f"🤖 Source: {esc(order.get('source') or get_bot_label(order.get('bot_idx', 1)))}\n"
        f"👤 Customer: <b>{esc(order.get('user_name'))}</b> ({esc(uname)})\n"
        f"🆔 User ID: <code>{order.get('user_id') or 0}</code>\n"
        f"📦 Package: <b>{esc(order.get('package_name'))}</b> (x{order.get('qty', 1)})\n"
        f"💰 Amount: <b>{fmt_ks(order.get('amount', 0))}</b>\n"
        f"🔢 TxID: <code>{esc(order.get('tx_id', '-'))}</code>\n"
        f"📝 Note/Movie: {esc(order.get('note') or 'မရှိ')}\n"
        f"🕒 Time: {esc(order.get('created_at'))}{extra}\n\n"
        f"<i>(Reply ထောက်၍ Customer ဆီ စာပို့နိုင်သည်)</i>"
    )

def build_order_action_markup(oid):
    mk = types.InlineKeyboardMarkup()
    mk.row(StyledButton("✅ Approve", style="success", callback_data=f"ord_ok:{oid}"), StyledButton("✏️ ငွေပြင်ပြီး Approve", style="primary", callback_data=f"ord_ed:{oid}"))
    mk.row(StyledButton("⚠️ Reject", style="danger", callback_data=f"ord_no:{oid}"))
    return mk

def dispatch_order_notifications(order, img_bytes, preferred_bot_idx=1):
    cap = build_order_admin_caption(order)
    mk = build_order_action_markup(order["order_id"])
    msgs = []
    p_idx = get_primary_bot_idx()
    pbot = bots[p_idx]
    pref_bot = bots.get(preferred_bot_idx, pbot)

    if SLIP_ARCHIVE_CHANNEL_ID:
        try:
            buf = io.BytesIO(img_bytes); buf.name = f"{order['order_id']}.jpg"
            s = pbot.send_photo(SLIP_ARCHIVE_CHANNEL_ID, buf, caption=cap, parse_mode="HTML", reply_markup=mk)
            order["archive_msg_id"] = s.message_id
            order["archive_file_id"] = s.photo[-1].file_id
            msgs.append({"bot_idx": p_idx, "chat_id": SLIP_ARCHIVE_CHANNEL_ID, "message_id": s.message_id, "has_photo": True})
        except Exception as e:
            logger.error(f"Archive error: {e}")

    for aid in ADMIN_IDS:
        for try_idx, try_bot in [(preferred_bot_idx, pref_bot), (p_idx, pbot)]:
            try:
                buf = io.BytesIO(img_bytes); buf.name = f"{order['order_id']}.jpg"
                s = try_bot.send_photo(aid, buf, caption=cap, parse_mode="HTML", reply_markup=mk)
                msgs.append({"bot_idx": try_idx, "chat_id": aid, "message_id": s.message_id, "has_photo": True})
                break
            except Exception:
                continue

    with db_lock:
        for o in db["orders"]:
            if o["order_id"] == order["order_id"]:
                o["notify_messages"] = msgs
                o["archive_msg_id"] = order.get("archive_msg_id")
                o["archive_file_id"] = order.get("archive_file_id")
                break
        save_db()

def sync_order_notifications(order):
    cap = build_order_admin_caption(order)
    for m in order.get("notify_messages", []):
        b_obj = bots.get(m["bot_idx"])
        if not b_obj:
            continue
        try:
            if m.get("has_photo", True):
                b_obj.edit_message_caption(caption=cap, chat_id=m["chat_id"], message_id=m["message_id"], parse_mode="HTML", reply_markup=None)
            else:
                b_obj.edit_message_text(text=cap, chat_id=m["chat_id"], message_id=m["message_id"], parse_mode="HTML", reply_markup=None)
        except Exception:
            pass

def approve_order_action(oid, admin_id, override_amount=None):
    with order_lock, db_lock:
        order = next((o for o in db["orders"] if o["order_id"] == oid), None)
        if not order:
            return None, "Order မတွေ့ပါ။"
        if order.get("status") != "pending":
            return order, f"ဤ Order သည် {order.get('status')} ဖြစ်ပြီးသားပါ။"
        if override_amount is not None:
            order["amount"] = int(override_amount)
        order["status"] = "approved"
        order["approved_by"] = admin_id
        order["approved_at"] = fmt_mmt()
        pkg = db["packages"].get(order.get("package_key"))
        save_db()

    sync_order_notifications(order)
    uid = order.get("user_id")
    if uid:
        b_idx = order.get("bot_idx") or get_primary_bot_idx()
        b_obj = bots.get(b_idx, get_primary_bot())
        link = (pkg.get("link") or "").strip() if pkg else ""
        if not link and pkg and pkg.get("is_upgrade") and pkg.get("to_tier"):
            with db_lock:
                tp = db["packages"].get(str(pkg["to_tier"]))
                link = (tp.get("link") or "").strip() if tp else ""
        cmk = types.InlineKeyboardMarkup() if link else None
        if cmk:
            cmk.row(StyledButton("🔗 VIP Channel သို့ Join Request ပို့ရန်", style="primary", url=link))
        try:
            b_obj.send_message(
                uid,
                f"✅ <b>ငွေလွှဲပြေစာ အတည်ပြုပြီးပါပြီ!</b>\n━━━━━━━━━━━━━━\n"
                f"🆔 Order ID: <code>{esc(oid)}</code>\n📦 Package: <b>{esc(order.get('package_name'))}</b> (x{order.get('qty', 1)})\n"
                f"💰 ပမာဏ: <b>{fmt_ks(order.get('amount'))}</b>\n\nကျေးဇူးတင်ပါတယ် 🙏",
                parse_mode="HTML", reply_markup=cmk,
            )
        except Exception:
            pass
        refresh_waiting_join_requests(uid)
    return order, "Approved!"

def reject_order_action(oid, admin_id):
    with order_lock, db_lock:
        order = next((o for o in db["orders"] if o["order_id"] == oid), None)
        if not order:
            return None, "Order မတွေ့ပါ။"
        if order.get("status") != "pending":
            return order, f"ဤ Order သည် {order.get('status')} ဖြစ်ပြီးသားပါ။"
        order["status"] = "rejected"
        order["rejected_by"] = admin_id
        order["rejected_at"] = fmt_mmt()
        if order.get("slip_hash") and db["used_slips"].get(order["slip_hash"]) == oid:
            db["used_slips"].pop(order["slip_hash"], None)
        if order.get("tx_id") and db["used_tx_ids"].get(order["tx_id"]) == oid:
            db["used_tx_ids"].pop(order["tx_id"], None)
        contacts = " | ".join(db.get("contacts") or [])
        save_db()

    sync_order_notifications(order)
    uid = order.get("user_id")
    if uid:
        b_idx = order.get("bot_idx") or get_primary_bot_idx()
        b_obj = bots.get(b_idx, get_primary_bot())
        mk = types.InlineKeyboardMarkup()
        mk.row(make_webapp_button("🧾 ပြေစာပြန်တင်ရန်", b_idx, style="success"))
        try:
            b_obj.send_message(
                uid,
                f"❌ <b>ငွေလွှဲပြေစာကို ငြင်းပယ်လိုက်ပါသည်</b>\n━━━━━━━━━━━━━━\n"
                f"🆔 Order ID: <code>{esc(oid)}</code>\n📦 Package: <b>{esc(order.get('package_name'))}</b>\n"
                f"🔢 TxID: <code>{esc(order.get('tx_id', '-'))}</code>\n\nပြေစာအမှန် ပြန်တင်ပေးပါ (သို့) Admin ထံ ဆက်သွယ်ပါ။\n📩 {esc(contacts)}",
                parse_mode="HTML", reply_markup=mk,
            )
        except Exception:
            pass
    return order, "Rejected!"

# ============================================================
# 8. REPORTS & CSV EXPORT
# ============================================================
def get_range_bounds(rkey, cs=None, ce=None):
    now = now_mmt()
    ts = now.replace(hour=0, minute=0, second=0, microsecond=0)
    te = now.replace(hour=23, minute=59, second=59, microsecond=999999)
    if rkey == "today":
        return ts, te, f"ယနေ့ ({ts.strftime('%Y-%m-%d')})"
    if rkey == "yesterday":
        return ts - timedelta(days=1), te - timedelta(days=1), f"မနေ့က ({(ts - timedelta(days=1)).strftime('%Y-%m-%d')})"
    if rkey == "7d":
        s = ts - timedelta(days=6)
        return s, te, f"၇ ရက်စာ ({s.strftime('%Y-%m-%d')} ~ {ts.strftime('%Y-%m-%d')})"
    if rkey == "this_month":
        s = ts.replace(day=1)
        return s, te, f"ယခုလ ({s.strftime('%Y-%m')})"
    if rkey == "last_month":
        lp = ts.replace(day=1) - timedelta(days=1)
        return lp.replace(day=1, hour=0, minute=0, second=0, microsecond=0), lp.replace(hour=23, minute=59, second=59, microsecond=999999), f"ပြီးခဲ့တဲ့လ ({lp.strftime('%Y-%m')})"
    if rkey == "custom" and cs and ce:
        s = datetime.strptime(cs, "%Y-%m-%d").replace(hour=0, minute=0, second=0, tzinfo=MMT)
        e = datetime.strptime(ce, "%Y-%m-%d").replace(hour=23, minute=59, second=59, tzinfo=MMT)
        return s, e, f"{cs} ~ {ce}"
    return None, None, "စုစုပေါင်း (All Time)"

def filter_records_by_range(s_dt, e_dt):
    sales, exps = [], []
    with db_lock:
        for o in db.get("orders", []):
            if o.get("status") != "approved":
                continue
            dt = parse_mmt_dt(o.get("approved_at") or o.get("created_at"))
            if s_dt and e_dt and (not dt or not (s_dt <= dt <= e_dt)):
                continue
            sales.append(dict(o))
        for ex in db.get("expenses", []):
            dt = parse_mmt_dt(ex.get("created_at"))
            if s_dt and e_dt and (not dt or not (s_dt <= dt <= e_dt)):
                continue
            exps.append(dict(ex))
    return sales, exps

def build_report_text_and_markup(rkey="today", cs=None, ce=None):
    s_dt, e_dt, label = get_range_bounds(rkey, cs, ce)
    sales, exps = filter_records_by_range(s_dt, e_dt)
    tot_in = sum(int(o.get("amount", 0)) for o in sales)
    tot_out = sum(int(e.get("amount", 0)) for e in exps)
    by_src, by_pkg = {}, {}
    for o in sales:
        src = o.get("source") or f"Bot {o.get('bot_idx', 1)}"
        by_src[src] = by_src.get(src, 0) + int(o.get("amount", 0))
        pn = o.get("package_name") or "Other"
        by_pkg[pn] = by_pkg.get(pn, 0) + int(o.get("amount", 0))

    src_blk = "\n".join([f"  • {esc(k)}: <b>{fmt_ks(v)}</b>" for k, v in sorted(by_src.items())]) or "  • မရှိသေးပါ"
    pkg_blk = "\n".join([f"  • {esc(k)}: <b>{fmt_ks(v)}</b>" for k, v in sorted(by_pkg.items(), key=lambda x: -x[1])]) or "  • မရှိသေးပါ"
    exp_blk = "\n".join([f"  • <code>{esc(x['expense_id'])}</code> | <b>{fmt_ks(x['amount'])}</b> — {esc(x.get('reason'))} ({esc(x.get('created_at', '')[:10])})" for x in exps[-15:]]) or "  • မရှိသေးပါ"

    text = (
        f"📊 <b>အဝင် / အထွက် စာရင်းချုပ်</b>\n📅 ကာလ: <b>{esc(label)}</b>\n━━━━━━━━━━━━━━\n"
        f"🟢 စုစုပေါင်းအဝင်: <b>{fmt_ks(tot_in)}</b> ({len(sales)} ခု)\n"
        f"🔴 စုစုပေါင်းအထွက်: <b>{fmt_ks(tot_out)}</b> ({len(exps)} ခု)\n"
        f"💰 <b>အသားတင်လက်ကျန် (Net): {fmt_ks(tot_in - tot_out)}</b>\n\n"
        f"🤖 <b>Bot / Source အလိုက်:</b>\n{src_blk}\n\n📦 <b>Package အလိုက်:</b>\n{pkg_blk}\n\n💸 <b>အထွက် / Refund:</b>\n{exp_blk}"
    )
    sa = s_dt.strftime("%Y-%m-%d") if s_dt else "all"
    ea = e_dt.strftime("%Y-%m-%d") if e_dt else "all"
    mk = types.InlineKeyboardMarkup()
    mk.row(StyledButton("ယနေ့", callback_data="rpt:today"), StyledButton("မနေ့က", callback_data="rpt:yesterday"), StyledButton("၇ ရက်စာ", callback_data="rpt:7d"))
    mk.row(StyledButton("ယခုလ", callback_data="rpt:this_month"), StyledButton("ပြီးခဲ့တဲ့လ", callback_data="rpt:last_month"), StyledButton("စုစုပေါင်း", callback_data="rpt:all"))
    mk.row(StyledButton("📅 ရက်စွဲအပိုင်းအခြား ရွေးကြည့်မည်", style="primary", callback_data="rpt:custom"))
    mk.row(StyledButton("📥 ဤရက်စွဲ Excel/CSV ဖိုင်ထုတ်မည်", style="success", callback_data=f"csv:{sa}:{ea}"))
    mk.row(StyledButton("⬅️ Admin Panel", callback_data="adm_home"))
    return text, mk

def generate_csv_bytes(s_str, e_str):
    if s_str == "all" or e_str == "all":
        s_dt, e_dt, lbl = None, None, "All_Time"
    else:
        s_dt, e_dt, _ = get_range_bounds("custom", s_str, e_str)
        lbl = f"{s_str}_to_{e_str}"
    sales, exps = filter_records_by_range(s_dt, e_dt)
    tot_in = sum(int(o.get("amount", 0)) for o in sales)
    tot_out = sum(int(e.get("amount", 0)) for e in exps)
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["Type", "ID", "Date (MMT)", "Source", "Customer/Reason", "User ID", "Package", "Qty", "TxID", "Amount (Ks)", "Note"])
    for o in sales:
        w.writerow(["SALE (+)", o.get("order_id"), o.get("approved_at") or o.get("created_at"), o.get("source"), o.get("user_name"), o.get("user_id"), o.get("package_name"), o.get("qty", 1), o.get("tx_id"), int(o.get("amount", 0)), o.get("note", "")])
    for ex in exps:
        w.writerow(["EXPENSE (-)", ex.get("expense_id"), ex.get("created_at"), "Admin", ex.get("reason"), "", "Expense/Refund", 1, "", -int(ex.get("amount", 0)), f"By {ex.get('admin_id')}"])
    w.writerow([])
    w.writerow(["SUMMARY", "Total Sales (+)", "", "", "", "", "", "", "", tot_in, ""])
    w.writerow(["SUMMARY", "Total Expenses (-)", "", "", "", "", "", "", "", -tot_out, ""])
    w.writerow(["SUMMARY", "Net Profit", "", "", "", "", "", "", "", tot_in - tot_out, ""])
    return ("\ufeff" + out.getvalue()).encode("utf-8"), f"vip_report_{lbl}.csv"

# ============================================================
# 9. ADMIN PANEL, FIND & REPLY HELPERS
# ============================================================
def build_admin_home():
    with db_lock:
        pend = sum(1 for o in db.get("orders", []) if o.get("status") == "pending")
        m_on = db.get("bot_open", True)
    sales_t, exp_t = filter_records_by_range(*get_range_bounds("today")[:2])
    in_t = sum(int(o.get("amount", 0)) for o in sales_t)
    out_t = sum(int(e.get("amount", 0)) for e in exp_t)
    bots_st = ", ".join([f"Bot {i}: {'🟢' if is_bot_available(i) else '🔴'}" for i in sorted(bots.keys())])
    text = (
        f"⚙️ <b>Admin Control Panel</b>\n━━━━━━━━━━━━━━\n"
        f"🔌 Master: {'🟢 ဖွင့်' if m_on else '🔴 ပိတ်'} | {bots_st}\n"
        f"⏳ Pending Slips: <b>{pend}</b> ခု\n\n"
        f"📅 <b>ယနေ့ ({today_str_mmt()}):</b>\n"
        f"• 🟢 အဝင်: <b>{fmt_ks(in_t)}</b> ({len(sales_t)} ခု) | 🔴 အထွက်: <b>{fmt_ks(out_t)}</b>\n"
        f"• 💰 Net: <b>{fmt_ks(in_t - out_t)}</b>"
    )
    mk = types.InlineKeyboardMarkup()
    mk.row(StyledButton(f"⏳ မစစ်ရသေးသော Slip များ ({pend})", style="danger" if pend > 0 else "primary", callback_data="adm_pending"))
    mk.row(StyledButton("➕ အပြင်ပြေစာ ထည့်ရန်", style="success", callback_data="adm_addsale"), StyledButton("➖ အထွက် / Refund ထည့်မည်", style="danger", callback_data="adm_addexp"))
    mk.row(StyledButton("📊 စာရင်းချုပ် (Report)", style="primary", callback_data="rpt:today"), StyledButton("🔍 Customer ရှာမည်", callback_data="adm_find"))
    mk.row(StyledButton("📦 Package & Upgrade", callback_data="adm_pkgs"), StyledButton("🏅 Tier Group သတ်မှတ်", callback_data="adm_tiers"))
    mk.row(StyledButton("💳 ငွေလွှဲ / Link / Contact", callback_data="adm_pay_cfg"), StyledButton("🎥 Video စီမံခန်း", callback_data="adm_video"))
    mk.row(StyledButton("🔌 Bot အဖွင့်/အပိတ်", callback_data="adm_switches"), StyledButton("🛠️ Settings", callback_data="adm_settings"))
    return text, mk

def build_find_customer_text(query):
    q = (query or "").strip()
    if not q:
        return "⚠️ နာမည် / User ID / TxID / Order ID ထည့်ပါ။"
    ql = q.lower().lstrip("@")
    uids, ext_ords = set(), []
    with db_lock:
        for o in db.get("orders", []):
            if ql in str(o.get("order_id", "")).lower() or ql == str(o.get("tx_id", "")).lower() or ql == str(o.get("user_id", "")).lower() or ql in str(o.get("user_name", "")).lower() or ql in str(o.get("username", "")).lower().lstrip("@"):
                if o.get("user_id"):
                    uids.add(int(o["user_id"]))
                else:
                    ext_ords.append(dict(o))
        for uid_s, u in db.get("users", {}).items():
            if ql == uid_s or ql in f"{u.get('first_name','')} {u.get('last_name','')}".lower() or ql in str(u.get("username", "")).lower().lstrip("@"):
                uids.add(int(uid_s))
    if q.isdigit():
        uids.add(int(q))
    if not uids and not ext_ords:
        return f"❌ <code>{esc(q)}</code> နှင့် ကိုက်ညီသော Customer / Order မတွေ့ပါ။"

    blocks = []
    st_map = {"pending": "⏳", "approved": "✅", "rejected": "❌"}
    for uid in sorted(uids)[:5]:
        with db_lock:
            u = db["users"].get(str(uid), {})
            u_ords = [o for o in db.get("orders", []) if o.get("user_id") == uid]
        tiers, _, _ = check_user_existing_tiers(uid)
        t_str = ", ".join([f"{t['slot']} ({t['title']})" for t in tiers]) or "မရှိ"
        af = sum(int(o.get("amount", 0)) for o in u_ords if o.get("status") == "approved" and classify_package_key(o.get("package_key"), o.get("package_name")) != "single")
        a1 = sum(int(o.get("amount", 0)) for o in u_ords if o.get("status") == "approved" and classify_package_key(o.get("package_key"), o.get("package_name")) == "single")
        name = user_display_name(u) if u else (u_ords[-1].get("user_name", "User") if u_ords else str(uid))
        uname = f"@{u['username']}" if u.get("username") else "မရှိ"
        olines = "\n".join([f"  {st_map.get(o.get('status'), '•')} <code>{esc(o['order_id'])}</code> | {esc(o.get('package_name'))} | <b>{fmt_ks(o.get('amount'))}</b> | Tx:<code>{esc(o.get('tx_id','-'))}</code>" for o in u_ords[-8:][::-1]]) or "  • မရှိသေး"
        blocks.append(f"👤 <b>{esc(name)}</b> ({esc(uname)})\n🆔 User ID: <code>{uid}</code>\n🏅 Tier Groups: {esc(t_str)}\n💰 Approved (Full/Upg): <b>{fmt_ks(af)}</b> | (1M): <b>{fmt_ks(a1)}</b>\n📋 <b>Orders:</b>\n{olines}")
    if ext_ords:
        blocks.append("🧾 <b>External Orders:</b>\n" + "\n".join([f"  ✅ <code>{esc(o['order_id'])}</code> | {esc(o.get('user_name'))} | {esc(o.get('package_name'))} | <b>{fmt_ks(o.get('amount'))}</b>" for o in ext_ords[-10:]]))
    return "🔍 <b>Customer ရှာဖွေမှုရလဒ်</b>\n━━━━━━━━━━━━━━\n" + "\n\n".join(blocks) + "\n\n<i>(Reply ထောက်၍ Customer ဆီ စာပို့နိုင်သည်)</i>"

def extract_target_user_id_from_reply(reply_msg):
    if not reply_msg:
        return None
    if getattr(reply_msg, "forward_from", None):
        return reply_msg.forward_from.id
    fo = getattr(reply_msg, "forward_origin", None)
    if fo and getattr(fo, "sender_user", None):
        return fo.sender_user.id
    txt = getattr(reply_msg, "text", None) or getattr(reply_msg, "caption", None) or ""
    for pat in (r"User ID:\s*(\d+)", r"🆔\s*(?:User ID:\s*)?(\d+)"):
        m = re.search(pat, txt)
        if m:
            return int(m.group(1))
    return None

def forward_admin_reply_to_customer(b_obj, admin_msg, target_uid):
    try:
        ct = admin_msg.content_type
        if ct == "text":
            b_obj.send_message(target_uid, f"📩 <b>Admin မှ ပြန်ကြားစာ:</b>\n\n{esc(admin_msg.text)}", parse_mode="HTML")
        elif ct == "photo":
            cap = f"📩 <b>Admin မှ ပြန်ကြားစာ:</b>\n{esc(admin_msg.caption)}" if admin_msg.caption else "📩 <b>Admin မှ ပုံပေးပို့ထားပါသည်</b>"
            b_obj.send_photo(target_uid, admin_msg.photo[-1].file_id, caption=cap, parse_mode="HTML")
        elif ct == "video":
            cap = f"📩 <b>Admin မှ ပြန်ကြားစာ:</b>\n{esc(admin_msg.caption)}" if admin_msg.caption else "📩 <b>Admin မှ Video ပေးပို့ထားပါသည်</b>"
            b_obj.send_video(target_uid, admin_msg.video.file_id, caption=cap, parse_mode="HTML")
        elif ct == "document":
            b_obj.send_document(target_uid, admin_msg.document.file_id, caption=esc(admin_msg.caption) if admin_msg.caption else None, parse_mode="HTML")
        elif ct == "voice":
            b_obj.send_voice(target_uid, admin_msg.voice.file_id)
        elif ct == "audio":
            b_obj.send_audio(target_uid, admin_msg.audio.file_id)
        elif ct == "sticker":
            b_obj.send_sticker(target_uid, admin_msg.sticker.file_id)
        else:
            b_obj.copy_message(target_uid, admin_msg.chat.id, admin_msg.message_id)
        b_obj.reply_to(admin_msg, f"✅ Customer (<code>{target_uid}</code>) ထံ ပေးပို့ပြီးပါပြီ။", parse_mode="HTML")
    except ApiTelegramException as ae:
        if any(w in str(ae).lower() for w in ("blocked", "deactivated", "chat not found")):
            b_obj.reply_to(admin_msg, f"❌ Customer (<code>{target_uid}</code>) သည် ဤ Bot ကို Block ထားသည် (သို့) မစတင်ရသေးပါ။", parse_mode="HTML")
        else:
            b_obj.reply_to(admin_msg, f"❌ Error: {esc(ae)}", parse_mode="HTML")

def sync_tutorial_video_across_bots(src_idx, file_id, caption_html):
    src_bot = bots[src_idx]
    fi = src_bot.get_file(file_id)
    if fi.file_size and fi.file_size > 15 * 1024 * 1024:
        raise ValueError("Video သည် 15 MB ထက် ကျော်နေပါသည်။")
    vbytes = src_bot.download_file(fi.file_path)
    p_idx = get_primary_bot_idx()
    pbot = bots[p_idx]
    target_cid = DB_CHANNEL_ID or ADMIN_IDS[0]
    fids = {str(src_idx): file_id}
    buf_p = io.BytesIO(vbytes); buf_p.name = "guide.mp4"
    sp = pbot.send_video(target_cid, buf_p, caption=f"🎥 Tutorial Backup\n{caption_html}", parse_mode="HTML")
    fids[str(p_idx)] = sp.video.file_id
    for b_idx, b_obj in bots.items():
        if str(b_idx) in fids:
            continue
        try:
            buf = io.BytesIO(vbytes); buf.name = "guide.mp4"
            s = b_obj.send_video(target_cid, buf, caption=f"Sync Bot {b_idx}")
            fids[str(b_idx)] = s.video.file_id
            try:
                b_obj.delete_message(target_cid, s.message_id)
            except Exception:
                pass
        except Exception:
            pass
    with db_lock:
        db["tutorial_video"] = {"backup_chat_id": target_cid, "backup_msg_id": sp.message_id, "file_ids": fids, "caption": caption_html}
        save_db()

# ============================================================
# 10. BOT HANDLERS
# ============================================================
def send_guide_to_chat(bot_idx, cid):
    b_obj = bots[bot_idx]
    with db_lock:
        tv = dict(db.get("tutorial_video", {}))
        contacts = " | ".join(db.get("contacts") or [])
    fid = (tv.get("file_ids") or {}).get(str(bot_idx))
    if fid:
        try:
            b_obj.send_video(cid, fid, caption=tv.get("caption") or "🎥 ဝယ်ယူနည်း လမ်းညွှန်", parse_mode="HTML")
        except Exception:
            pass
    mk = types.InlineKeyboardMarkup()
    mk.row(make_webapp_button("🧾 ငွေလွှဲပြေစာ ပို့ရန်", bot_idx, style="success"))
    mk.row(StyledButton("🏠 မူလမီနူး", callback_data="back_home"))
    b_obj.send_message(
        cid,
        f"🎥 <b>ဝယ်ယူနည်း & အကူအညီ</b>\n━━━━━━━━━━━━━━\n"
        f"1️⃣ Package ရွေးပြီး ငွေလွှဲပါ။\n2️⃣ Join Request ပို့ထားပါ။\n3️⃣ <b>«🧾 ငွေလွှဲပြေစာ ပို့ရန်»</b> မှတစ်ဆင့် ပြေစာ + TxID ၆ လုံး တင်ပါ။\n\n"
        f"⚠️ Chat ထဲ ပုံတိုက်ရိုက်မပို့ပါနှင့်။\n📩 {esc(contacts)}",
        parse_mode="HTML", reply_markup=mk,
    )

def show_switches_panel(b_obj, cid, mid):
    with db_lock:
        m_on = db.get("bot_open", True)
        bst = dict(db.get("bot_states", {}))
    mk = types.InlineKeyboardMarkup()
    mk.row(StyledButton(f"Master: {'🟢 ဖွင့်' if m_on else '🔴 ပိတ်'}", style="success" if m_on else "danger", callback_data="tog_master"))
    for i in sorted(bots.keys()):
        st = bst.get(str(i), True)
        mk.row(StyledButton(f"{get_bot_label(i)}: {'🟢 ဖွင့်' if st else '🔴 ပိတ်'}", style="success" if st else "danger", callback_data=f"tog_bot:{i}"))
    mk.row(StyledButton("⬅️ Admin Panel", callback_data="adm_home"))
    b_obj.edit_message_text("🔌 <b>Bot အဖွင့် / အပိတ်</b>", chat_id=cid, message_id=mid, parse_mode="HTML", reply_markup=mk)

def show_packages_panel(b_obj, cid, mid):
    regs, upgs = get_regular_packages(False), get_upgrade_packages(False)
    with db_lock:
        sp = db.get("special_price", "2,000 Ks")
    mk = types.InlineKeyboardMarkup()
    mk.row(StyledButton(f"⭐ Special (1 Movie အထူး): {sp}", style="primary", callback_data="edit_special_price"))
    for p in regs + upgs:
        st = "🟢" if p.get("open", True) else "🔴"
        mk.row(StyledButton(f"{st} {p['name']} ({p['price']})", callback_data=f"pkg_adm:{p['key']}"), StyledButton("ဖွင့်/ပိတ်", style="success" if p.get("open", True) else "danger", callback_data=f"tog_pkg:{p['key']}"))
    mk.row(StyledButton("⬆️ Upgrade အသစ်ထည့်ရန်", style="success", callback_data="adm_new_upg"))
    mk.row(StyledButton("⬅️ Admin Panel", callback_data="adm_home"))
    b_obj.edit_message_text("📦 <b>Package & Upgrade စီမံခန်း</b>", chat_id=cid, message_id=mid, parse_mode="HTML", reply_markup=mk)

def show_tiers_panel(b_obj, cid, mid):
    with db_lock:
        tiers = dict(db.get("tier_groups", {}))
    lines, mk = [], types.InlineKeyboardMarkup()
    for tk in sorted(tiers.keys(), key=lambda x: int(x) if str(x).isdigit() else 999):
        t = tiers[tk]
        linked = f"✅ {esc(t.get('title'))} (<code>{t.get('chat_id')}</code>)" if t.get("chat_id") else "❌ မချိတ်ရသေး"
        lines.append(f"• <b>{esc(t.get('slot'))} ({tk}M - {fmt_ks(t.get('value'))})</b>: {linked}")
        row = [StyledButton(f"🔗 {t.get('slot')} ({tk}M)", style="primary", callback_data=f"set_tier:{tk}")]
        if t.get("chat_id"):
            row.append(StyledButton("🗑️ ဖြုတ်", style="danger", callback_data=f"clr_tier:{tk}"))
        mk.row(*row)
    mk.row(StyledButton("⬅️ Admin Panel", callback_data="adm_home"))
    b_obj.edit_message_text("🏅 <b>Tier Group သတ်မှတ်ရန်</b>\n\n" + "\n".join(lines), chat_id=cid, message_id=mid, parse_mode="HTML", reply_markup=mk)

def show_pay_config_panel(b_obj, cid, mid):
    with db_lock:
        pays = list(db.get("payments", []))
        plink = db.get("poster_link", "")
        contacts = ", ".join(db.get("contacts") or [])
    lines, mk = [], types.InlineKeyboardMarkup()
    for i, p in enumerate(pays):
        lines.append(f"{i+1}. <b>{esc(p.get('type'))}</b>: <code>{esc(p.get('number'))}</code> ({esc(p.get('name'))})")
        mk.row(StyledButton(f"🗑️ ဖျက်: {p.get('type')} ({p.get('number')})", style="danger", callback_data=f"del_pay:{i}"))
    mk.row(StyledButton("➕ ငွေလွှဲအကောင့် ထည့်မည်", style="success", callback_data="add_pay"))
    mk.row(StyledButton("🖼️ Poster Link ပြင်", style="primary", callback_data="edit_poster"), StyledButton("📩 Contact ပြင်", style="primary", callback_data="edit_contacts"))
    mk.row(StyledButton("⬅️ Admin Panel", callback_data="adm_home"))
    b_obj.edit_message_text(f"💳 <b>ငွေလွှဲ & Link စီမံခန်း</b>\n\n{chr(10).join(lines) or 'မရှိသေး'}\n\n🖼️ Poster: {esc(plink)}\n📩 Contacts: {esc(contacts)}", chat_id=cid, message_id=mid, parse_mode="HTML", reply_markup=mk, disable_web_page_preview=True)

def show_video_panel(b_obj, cid, mid):
    with db_lock:
        tv = dict(db.get("tutorial_video", {}))
    fids = tv.get("file_ids") or {}
    synced = ", ".join([f"Bot {k}: {'✅' if fids.get(str(k)) else '❌'}" for k in sorted(bots.keys())])
    mk = types.InlineKeyboardMarkup()
    mk.row(StyledButton("📤 Video အသစ်တင်မည် (<15MB)", style="success", callback_data="vid_upload"))
    mk.row(StyledButton("▶️ စမ်းကြည့်မည်", style="primary", callback_data="vid_test"), StyledButton("🗑️ ဖျက်မည်", style="danger", callback_data="vid_del"))
    mk.row(StyledButton("⬅️ Admin Panel", callback_data="adm_home"))
    b_obj.edit_message_text(f"🎥 <b>Video စီမံခန်း</b>\nBackup Msg: <code>{tv.get('backup_msg_id') or 'မရှိ'}</code>\nSync: {synced}", chat_id=cid, message_id=mid, parse_mode="HTML", reply_markup=mk)

def build_settings_dump():
    with db_lock:
        s = json.loads(json.dumps(db))
    pays = "\n".join([f"  - {p.get('type')}: {p.get('number')} ({p.get('name')})" for p in s.get("payments", [])])
    pkgs = "\n".join([f"  - [{'ON' if p.get('open') else 'OFF'}] {k}: {p.get('name')} | {p.get('price')} | {p.get('link') or '-'}" for k, p in s.get("packages", {}).items()])
    tiers = "\n".join([f"  - {t.get('slot')} ({k}M, {fmt_ks(t.get('value'))}): {t.get('title') or '-'} ({t.get('chat_id') or '-'})" for k, t in s.get("tier_groups", {}).items()])
    return (
        f"🛠️ <b>System Settings</b>\n━━━━━━━━━━━━━━\n"
        f"• Master: {s.get('bot_open')} | States: {s.get('bot_states')}\n"
        f"• BASE_URL: {esc(BASE_URL or 'Not Set')}\n• DB_CHANNEL: <code>{DB_CHANNEL_ID}</code> | SLIP_CHANNEL: <code>{SLIP_ARCHIVE_CHANNEL_ID}</code>\n"
        f"• Special: {esc(s.get('special_price'))} | Poster: {esc(s.get('poster_link'))}\n• Contacts: {esc(', '.join(s.get('contacts', [])))}\n\n"
        f"💳 <b>Payments:</b>\n{esc(pays)}\n\n🏅 <b>Tiers:</b>\n{esc(tiers)}\n\n📦 <b>Packages:</b>\n{esc(pkgs)}"
    )

def process_add_expense(b_obj, cid, admin_id, raw):
    parts = [p.strip() for p in raw.split("|", 1)]
    amt = parse_price_int(parts[0])
    reason = parts[1] if len(parts) > 1 and parts[1] else "General Expense"
    if amt <= 0:
        b_obj.send_message(cid, "❌ ဥပမာ: <code>15000 | FB Boost</code>", parse_mode="HTML")
        return False
    with db_lock:
        seq = db.get("next_expense_seq", 101)
        db["next_expense_seq"] = seq + 1
        eid = f"EXP-{seq}"
        db["expenses"].append({"expense_id": eid, "amount": amt, "reason": reason, "admin_id": admin_id, "created_at": fmt_mmt()})
        save_db()
    b_obj.send_message(cid, f"💸 အထွက်စာရင်း <code>{esc(eid)}</code> (<b>{fmt_ks(amt)}</b> — {esc(reason)}) ထည့်ပြီးပါပြီ။", parse_mode="HTML")
    return True

def handle_admin_state_input(bot_idx, b_obj, msg):
    uid, cid = msg.from_user.id, msg.chat.id
    st = admin_states.get(uid)
    if not st:
        return False
    if msg.content_type == "text" and msg.text.startswith("/"):
        admin_states.pop(uid, None)
        return False
    act, txt = st.get("action"), (msg.text or "").strip()

    if act == "awaiting_edit_approve":
        amt = parse_price_int(txt)
        if amt <= 0:
            b_obj.send_message(cid, "❌ ငွေပမာဏ ဂဏန်းရိုက်ပို့ပါ:")
            return True
        oid = st["order_id"]
        admin_states.pop(uid, None)
        _, res = approve_order_action(oid, uid, override_amount=amt)
        b_obj.send_message(cid, f"✅ Order <code>{esc(oid)}</code> ကို <b>{fmt_ks(amt)}</b> ဖြင့် {esc(res)}", parse_mode="HTML")
        return True

    if act == "awaiting_find":
        admin_states.pop(uid, None)
        send_long_message(b_obj, cid, build_find_customer_text(txt))
        return True

    if act == "awaiting_report_range":
        pts = txt.split()
        if len(pts) != 2 or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", pts[0]) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", pts[1]):
            b_obj.send_message(cid, "❌ <code>2026-12-01 2026-12-08</code> ပုံစံဖြင့် ရိုက်ပို့ပါ:", parse_mode="HTML")
            return True
        admin_states.pop(uid, None)
        rt, rm = build_report_text_and_markup("custom", pts[0], pts[1])
        send_long_message(b_obj, cid, rt, reply_markup=rm)
        return True

    if act == "awaiting_addexp":
        if process_add_expense(b_obj, cid, uid, txt):
            admin_states.pop(uid, None)
        return True

    if act == "awaiting_addsale":
        if msg.content_type != "photo":
            b_obj.send_message(cid, "❌ ပြေစာပုံနှင့်အတူ Caption: <code>ငွေပမာဏ | Package | Customerနာမည် | UserID | TxID6လုံး</code> ပို့ပါ:", parse_mode="HTML")
            return True
        pts = [p.strip() for p in (msg.caption or "").split("|")]
        if len(pts) < 3 or parse_price_int(pts[0]) <= 0:
            b_obj.send_message(cid, "❌ Caption မှားနေပါသည်။ <code>5000 | 10 Movies | Ko Aung | 123456789 | 654321</code>", parse_mode="HTML")
            return True
        amt, pkg_name, cust_name = parse_price_int(pts[0]), pts[1], pts[2]
        cust_uid = int(pts[3]) if len(pts) > 3 and pts[3].lstrip("-").isdigit() else 0
        tx_id = pts[4].strip() if len(pts) > 4 and re.fullmatch(r"\d{6}", pts[4].strip()) else ""
        img_bytes = b_obj.download_file(b_obj.get_file(msg.photo[-1].file_id).file_path)
        ihash = hashlib.sha256(img_bytes).hexdigest()

        with order_lock, db_lock:
            if ihash in db["used_slips"]:
                b_obj.send_message(cid, f"⚠️ Duplicate Slip (Order: <code>{esc(db['used_slips'][ihash])}</code>)", parse_mode="HTML")
                return True
            if tx_id and tx_id in db["used_tx_ids"]:
                b_obj.send_message(cid, f"⚠️ Duplicate TxID (Order: <code>{esc(db['used_tx_ids'][tx_id])}</code>)", parse_mode="HTML")
                return True
            seq = db.get("next_order_seq", 1001); db["next_order_seq"] = seq + 1
            oid = f"EXT-{seq}"
            cat = classify_package_key("", pkg_name)
            order = {
                "order_id": oid, "bot_idx": bot_idx, "source": "External/Admin", "user_id": cust_uid, "user_name": cust_name, "username": "",
                "package_key": ("1" if cat == "single" else ("upg_ext" if cat == "upgrade" else "ext_full")),
                "package_name": pkg_name, "qty": 1, "amount": amt, "tx_id": tx_id or "EXT", "note": f"Admin {uid}",
                "slip_hash": ihash, "status": "approved", "created_at": fmt_mmt(), "approved_at": fmt_mmt(), "approved_by": uid, "notify_messages": [],
            }
            db["used_slips"][ihash] = oid
            if tx_id:
                db["used_tx_ids"][tx_id] = oid
            db["orders"].append(order)
            save_db()

        if SLIP_ARCHIVE_CHANNEL_ID:
            try:
                buf = io.BytesIO(img_bytes); buf.name = f"{oid}.jpg"
                s = get_primary_bot().send_photo(SLIP_ARCHIVE_CHANNEL_ID, buf, caption=build_order_admin_caption(order), parse_mode="HTML")
                with db_lock:
                    order["archive_msg_id"], order["archive_file_id"] = s.message_id, s.photo[-1].file_id
                    save_db()
            except Exception:
                pass
        if cust_uid:
            refresh_waiting_join_requests(cust_uid)
        admin_states.pop(uid, None)
        b_obj.send_message(cid, f"✅ External Sale <code>{esc(oid)}</code> (<b>{fmt_ks(amt)}</b>) ထည့်ပြီးပါပြီ။", parse_mode="HTML")
        return True

    if act == "awaiting_pkg_price":
        pk = st["pkg_key"]
        with db_lock:
            if pk in db["packages"]:
                db["packages"][pk]["price"] = txt
                save_db()
        admin_states.pop(uid, None)
        b_obj.send_message(cid, f"✅ {esc(pk)} ဈေးနှုန်း: <b>{esc(txt)}</b>", parse_mode="HTML")
        return True

    if act == "awaiting_pkg_link":
        pk = st["pkg_key"]
        with db_lock:
            if pk in db["packages"]:
                db["packages"][pk]["link"] = "" if txt.lower() == "clear" else txt
                save_db()
        admin_states.pop(uid, None)
        b_obj.send_message(cid, f"✅ {esc(pk)} Link ပြင်ပြီးပါပြီ။", parse_mode="HTML")
        return True

    if act == "awaiting_special_price":
        with db_lock:
            db["special_price"] = txt
            save_db()
        admin_states.pop(uid, None)
        b_obj.send_message(cid, f"✅ Special Price: <b>{esc(txt)}</b>", parse_mode="HTML")
        return True

    if act == "awaiting_new_upg":
        pts = [p.strip() for p in txt.split("|")]
        if len(pts) < 3 or not pts[0].isdigit() or not pts[1].isdigit():
            b_obj.send_message(cid, "❌ ဥပမာ: <code>50 | 60 | 2,000 Ks</code>", parse_mode="HTML")
            return True
        ft, tt, pv = int(pts[0]), int(pts[1]), parse_price_int(pts[2])
        pstr = f"{fmt_num(pv)} Ks" if pv > 0 else pts[2]
        pk, pname = f"upg_{ft}_{tt}", f"⬆️ Upgrade ({ft} → {tt})"
        with db_lock:
            db["packages"][pk] = {"key": pk, "name": pname, "price": pstr, "link": "", "open": True, "is_upgrade": True, "from_tier": ft, "to_tier": tt}
            save_db()
        admin_states.pop(uid, None)
        b_obj.send_message(cid, f"✅ <b>{esc(pname)}</b> ({esc(pstr)}) ထည့်ပြီးပါပြီ။", parse_mode="HTML")
        return True

    if act == "awaiting_tier_group":
        tkey = st["tier_key"]
        tcid, ttitle = None, ""
        if getattr(msg, "forward_from_chat", None):
            tcid, ttitle = msg.forward_from_chat.id, msg.forward_from_chat.title or ""
        elif getattr(msg, "forward_origin", None):
            ch = getattr(msg.forward_origin, "chat", None) or getattr(msg.forward_origin, "sender_chat", None)
            if ch:
                tcid, ttitle = ch.id, ch.title or ""
        elif txt.lstrip("-").isdigit():
            tcid = int(txt)
        if not tcid:
            b_obj.send_message(cid, "❌ Forward ပို့ပါ (သို့) <code>-100xxxxxxxxxx</code> ID ရိုက်ပို့ပါ။", parse_mode="HTML")
            return True
        try:
            ttitle = b_obj.get_chat(tcid).title or ttitle or str(tcid)
        except Exception as e:
            b_obj.send_message(cid, f"⚠️ ID <code>{tcid}</code> မဖတ်နိုင်ပါ ({esc(e)})။", parse_mode="HTML")
            return True
        with db_lock:
            db["tier_groups"][tkey]["chat_id"], db["tier_groups"][tkey]["title"] = tcid, ttitle
            save_db()
        admin_states.pop(uid, None)
        b_obj.send_message(cid, f"✅ Tier {esc(tkey)}M -> <b>{esc(ttitle)}</b> (<code>{tcid}</code>)", parse_mode="HTML")
        return True

    if act == "awaiting_add_pay":
        pts = [p.strip() for p in txt.split("|")]
        if len(pts) < 3:
            b_obj.send_message(cid, "❌ <code>WavePay | 09987654321 | Mg Mg</code>", parse_mode="HTML")
            return True
        with db_lock:
            db["payments"].append({"type": pts[0], "number": pts[1], "name": pts[2]})
            save_db()
        admin_states.pop(uid, None)
        b_obj.send_message(cid, f"✅ {esc(pts[0])} ထည့်ပြီးပါပြီ။", parse_mode="HTML")
        return True

    if act == "awaiting_poster_link":
        with db_lock:
            db["poster_link"] = txt
            save_db()
        admin_states.pop(uid, None)
        b_obj.send_message(cid, f"✅ Poster Link Updated!", parse_mode="HTML")
        return True

    if act == "awaiting_contacts":
        with db_lock:
            db["contacts"] = [c.strip() for c in txt.split(",") if c.strip()]
            save_db()
        admin_states.pop(uid, None)
        b_obj.send_message(cid, "✅ Contacts Updated!")
        return True

    if act == "awaiting_video":
        if msg.content_type != "video":
            b_obj.send_message(cid, "❌ 15 MB အောက် Video ပို့ပါ။")
            return True
        b_obj.send_message(cid, "⏳ Syncing video...")
        try:
            sync_tutorial_video_across_bots(bot_idx, msg.video.file_id, msg.caption or "🎥 <b>VIP Movie ဝယ်ယူနည်း လမ်းညွှန်</b>")
            admin_states.pop(uid, None)
            b_obj.send_message(cid, "✅ Video Sync ပြီးပါပြီ။")
        except Exception as e:
            b_obj.send_message(cid, f"❌ {esc(e)}", parse_mode="HTML")
        return True

    return False

def register_bot_handlers(bot_idx, b_obj):
    def _adm(uid):
        return uid in ADMIN_ID_SET

    @b_obj.chat_join_request_handler()
    def on_jr(req):
        try:
            handle_join_request_event(bot_idx, req)
        except Exception as e:
            logger.exception(f"JR error: {e}")

    @b_obj.message_handler(commands=["start"])
    def cmd_start(msg):
        if msg.chat.type == "private":
            admin_states.pop(msg.from_user.id, None)
            send_home_menu(bot_idx, msg.chat.id, user=msg.from_user)

    @b_obj.message_handler(commands=["pay"])
    def cmd_pay(msg):
        if msg.chat.type != "private":
            return
        admin_states.pop(msg.from_user.id, None)
        record_user_profile(msg.from_user)
        if not is_bot_available(bot_idx) and not _adm(msg.from_user.id):
            b_obj.send_message(msg.chat.id, "⛔ Bot ခေတ္တပိတ်ထားပါသည်။")
            return
        mk = types.InlineKeyboardMarkup()
        mk.row(make_webapp_button("🧾 ငွေလွှဲပြေစာ ပို့ရန်", bot_idx, style="success"))
        mk.row(StyledButton("🏠 မူလမီနူး", callback_data="back_home"))
        b_obj.send_message(msg.chat.id, "⚠️ Chat ထဲ ပုံတိုက်ရိုက်မပို့ဘဲ အောက်ပါခလုတ်မှသာ ပြေစာတင်ပေးပါ။", reply_markup=mk)

    @b_obj.message_handler(commands=["poster"])
    def cmd_poster(msg):
        if msg.chat.type == "private":
            with db_lock:
                plink = db.get("poster_link", "")
            mk = types.InlineKeyboardMarkup()
            if plink:
                mk.row(StyledButton("🖼️ Poster Channel", style="primary", url=plink))
            mk.row(StyledButton("🏠 မူလမီနူး", callback_data="back_home"))
            b_obj.send_message(msg.chat.id, "🖼️ VIP ဇာတ်ကား Poster များ ကြည့်ရှုရန်:", reply_markup=mk)

    @b_obj.message_handler(commands=["guide"])
    def cmd_guide(msg):
        if msg.chat.type == "private":
            send_guide_to_chat(bot_idx, msg.chat.id)

    @b_obj.message_handler(commands=["cancel"])
    def cmd_cancel(msg):
        if _adm(msg.from_user.id):
            admin_states.pop(msg.from_user.id, None)
            b_obj.send_message(msg.chat.id, "❎ Cancelled.")

    @b_obj.message_handler(commands=["admin"])
    def cmd_admin(msg):
        if msg.chat.type == "private" and _adm(msg.from_user.id):
            admin_states.pop(msg.from_user.id, None)
            t, m = build_admin_home()
            b_obj.send_message(msg.chat.id, t, parse_mode="HTML", reply_markup=m)

    @b_obj.message_handler(commands=["today", "report"])
    def cmd_report(msg):
        if msg.chat.type != "private" or not _adm(msg.from_user.id):
            return
        admin_states.pop(msg.from_user.id, None)
        args = (msg.text or "").split()[1:]
        if len(args) >= 2 and re.fullmatch(r"\d{4}-\d{2}-\d{2}", args[0]) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", args[1]):
            t, m = build_report_text_and_markup("custom", args[0], args[1])
        else:
            t, m = build_report_text_and_markup("today")
        send_long_message(b_obj, msg.chat.id, t, reply_markup=m)

    @b_obj.message_handler(commands=["export"])
    def cmd_export(msg):
        if msg.chat.type != "private" or not _adm(msg.from_user.id):
            return
        args = (msg.text or "").split()[1:]
        s_str, e_str = (args[0], args[1]) if len(args) >= 2 and re.fullmatch(r"\d{4}-\d{2}-\d{2}", args[0]) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", args[1]) else ("all", "all")
        cb, fn = generate_csv_bytes(s_str, e_str)
        buf = io.BytesIO(cb); buf.name = fn
        b_obj.send_document(msg.chat.id, buf, caption=f"📥 {fn}")

    @b_obj.message_handler(commands=["find"])
    def cmd_find(msg):
        if msg.chat.type != "private" or not _adm(msg.from_user.id):
            return
        q = (msg.text or "").partition(" ")[2].strip()
        if not q:
            admin_states[msg.from_user.id] = {"action": "awaiting_find"}
            b_obj.send_message(msg.chat.id, "🔍 နာမည် / User ID / TxID / Order ID ရိုက်ပို့ပါ:")
            return
        send_long_message(b_obj, msg.chat.id, build_find_customer_text(q))

    @b_obj.message_handler(commands=["settings"])
    def cmd_settings(msg):
        if msg.chat.type == "private" and _adm(msg.from_user.id):
            send_long_message(b_obj, msg.chat.id, build_settings_dump())

    @b_obj.message_handler(commands=["addsale"])
    def cmd_addsale(msg):
        if msg.chat.type == "private" and _adm(msg.from_user.id):
            admin_states[msg.from_user.id] = {"action": "awaiting_addsale"}
            b_obj.send_message(msg.chat.id, "➕ ပြေစာပုံကို Caption: <code>ငွေပမာဏ | Package | Customerနာမည် | UserID | TxID6လုံး</code> ဖြင့် ပို့ပါ:", parse_mode="HTML")

    @b_obj.message_handler(commands=["addexpense"])
    def cmd_addexpense(msg):
        if msg.chat.type != "private" or not _adm(msg.from_user.id):
            return
        raw = (msg.text or "").partition(" ")[2].strip()
        if not raw:
            admin_states[msg.from_user.id] = {"action": "awaiting_addexp"}
            b_obj.send_message(msg.chat.id, "➖ <code>ငွေပမာဏ | အကြောင်းအရာ</code> ရိုက်ပို့ပါ:", parse_mode="HTML")
        else:
            process_add_expense(b_obj, msg.chat.id, msg.from_user.id, raw)

    @b_obj.message_handler(commands=["delexpense"])
    def cmd_delexpense(msg):
        if msg.chat.type != "private" or not _adm(msg.from_user.id):
            return
        eid = (msg.text or "").partition(" ")[2].strip()
        with db_lock:
            n1 = len(db.get("expenses", []))
            db["expenses"] = [e for e in db.get("expenses", []) if e.get("expense_id") != eid]
            ok = len(db["expenses"]) != n1
            if ok:
                save_db()
        b_obj.send_message(msg.chat.id, f"🗑️ <code>{esc(eid)}</code> ဖျက်ပြီးပါပြီ။" if ok else "❌ မတွေ့ပါ။", parse_mode="HTML")

    @b_obj.message_handler(commands=["delorder"])
    def cmd_delorder(msg):
        if msg.chat.type != "private" or not _adm(msg.from_user.id):
            return
        oid = (msg.text or "").partition(" ")[2].strip()
        rem = None
        with order_lock, db_lock:
            for i, o in enumerate(db.get("orders", [])):
                if o.get("order_id") == oid:
                    rem = db["orders"].pop(i)
                    break
            if rem:
                if rem.get("slip_hash") and db["used_slips"].get(rem["slip_hash"]) == oid:
                    db["used_slips"].pop(rem["slip_hash"], None)
                if rem.get("tx_id") and db["used_tx_ids"].get(rem["tx_id"]) == oid:
                    db["used_tx_ids"].pop(rem["tx_id"], None)
                save_db()
        b_obj.send_message(msg.chat.id, f"🗑️ Order <code>{esc(oid)}</code> ဖျက်ပြီး Lock ဖွင့်ပြီးပါပြီ။" if rem else "❌ မတွေ့ပါ။", parse_mode="HTML")

    @b_obj.message_handler(commands=["sync"])
    def cmd_sync(msg):
        if msg.chat.type == "private" and _adm(msg.from_user.id):
            save_db(sync_channel=True)
            setup_bot_commands()
            b_obj.send_message(msg.chat.id, "🔄 Sync ပြီးပါပြီ။")

    @b_obj.callback_query_handler(func=lambda c: True)
    def on_cb(call):
        uid, cid, mid, data = call.from_user.id, call.message.chat.id, call.message.message_id, (call.data or "")
        record_user_profile(call.from_user)
        try:
            if data.startswith("jr_info:"):
                with db_lock:
                    jr = db["pending_jrs"].get(data.split(":", 1)[1])
                if not jr:
                    b_obj.answer_callback_query(call.id, "မှတ်တမ်းမရှိပါ။", show_alert=True)
                    return
                b_obj.answer_callback_query(call.id, evaluate_join_request_payment(jr["user_id"], jr["chat_id"])["alert_text"], show_alert=True)
                return

            if data.startswith(("jr_ok:", "jr_no:")):
                if not _adm(uid):
                    b_obj.answer_callback_query(call.id, "Admin Only", show_alert=True)
                    return
                act, jr_key = data.split(":", 1)
                with jr_lock, db_lock:
                    jr = db["pending_jrs"].get(jr_key)
                    if not jr or jr.get("status") != "pending":
                        b_obj.answer_callback_query(call.id, "ပြီးဆုံးပြီးသား ဖြစ်ပါသည်။", show_alert=True)
                        return
                    t_cid, t_uid, amsgs = jr["chat_id"], jr["user_id"], list(jr.get("admin_msgs", []))

                ok, err = False, ""
                for _, tb in [(bot_idx, b_obj)] + [(i, b) for i, b in bots.items() if i != bot_idx]:
                    try:
                        tb.approve_chat_join_request(t_cid, t_uid) if act == "jr_ok" else tb.decline_chat_join_request(t_cid, t_uid)
                        ok = True; break
                    except ApiTelegramException as ae:
                        err = str(ae)
                        if "already_participant" in err.lower() or "hide_requester_missing" in err.lower():
                            ok = True; break
                    except Exception as e:
                        err = str(e)
                if not ok:
                    b_obj.answer_callback_query(call.id, f"Error: {err[:120]}", show_alert=True)
                    return

                badge = "✅ ACCEPTED" if act == "jr_ok" else "❌ DECLINED"
                with jr_lock, db_lock:
                    if jr_key in db["pending_jrs"]:
                        db["pending_jrs"][jr_key]["status"] = "accepted" if act == "jr_ok" else "declined"
                        save_db(sync_channel=False)
                for m in amsgs:
                    tb = bots.get(m["bot_idx"])
                    if tb:
                        try:
                            tb.edit_message_text(f"🚪 <b>Join Request [{badge}]</b>\n📢 {esc(jr.get('chat_title'))}\n👤 {esc(jr.get('user_name'))} (<code>{t_uid}</code>)\n👮 Admin: <code>{uid}</code>", chat_id=m["chat_id"], message_id=m["message_id"], parse_mode="HTML", reply_markup=None)
                        except Exception:
                            pass
                b_obj.answer_callback_query(call.id, badge)
                return

            if data.startswith("ord_ok:"):
                if _adm(uid):
                    b_obj.answer_callback_query(call.id, approve_order_action(data.split(":", 1)[1], uid)[1])
                return
            if data.startswith("ord_no:"):
                if _adm(uid):
                    b_obj.answer_callback_query(call.id, reject_order_action(data.split(":", 1)[1], uid)[1])
                return
            if data.startswith("ord_ed:"):
                if not _adm(uid):
                    return
                oid = data.split(":", 1)[1]
                admin_states[uid] = {"action": "awaiting_edit_approve", "order_id": oid}
                b_obj.answer_callback_query(call.id)
                b_obj.send_message(cid, f"✏️ <code>{esc(oid)}</code> အတွက် အမှန်တကယ် ငွေပမာဏ (Ks) ရိုက်ပို့ပါ:", parse_mode="HTML")
                return
            if data.startswith("ord_v:"):
                if not _adm(uid):
                    return
                oid = data.split(":", 1)[1]
                with db_lock:
                    o = next((x for x in db["orders"] if x["order_id"] == oid), None)
                b_obj.answer_callback_query(call.id)
                if not o:
                    return
                mk = build_order_action_markup(oid) if o.get("status") == "pending" else None
                cap = build_order_admin_caption(o)
                if o.get("archive_file_id"):
                    try:
                        pbot = get_primary_bot()
                        if bot_idx == get_primary_bot_idx():
                            b_obj.send_photo(cid, o["archive_file_id"], caption=cap, parse_mode="HTML", reply_markup=mk)
                        else:
                            buf = io.BytesIO(pbot.download_file(pbot.get_file(o["archive_file_id"]).file_path)); buf.name = f"{oid}.jpg"
                            b_obj.send_photo(cid, buf, caption=cap, parse_mode="HTML", reply_markup=mk)
                        return
                    except Exception:
                        pass
                b_obj.send_message(cid, cap, parse_mode="HTML", reply_markup=mk)
                return

            if data == "no_https_url":
                b_obj.answer_callback_query(call.id, "HTTPS BASE_URL ထည့်သွင်းရန် လိုအပ်ပါသည်။", show_alert=True)
                return
            if data == "back_home":
                b_obj.answer_callback_query(call.id)
                t, m = build_home_text_and_markup(bot_idx)
                b_obj.edit_message_text(t, chat_id=cid, message_id=mid, parse_mode="HTML", reply_markup=m, disable_web_page_preview=True)
                return
            if data == "menu_vip":
                b_obj.answer_callback_query(call.id)
                mk = types.InlineKeyboardMarkup()
                for p in get_regular_packages(True):
                    mk.row(StyledButton(f"🎬 {p['name']} — {p['price']}", style="primary", callback_data=f"pkg:{p['key']}"))
                mk.row(StyledButton("⬅️ မူလမီနူးသို့", callback_data="back_home"))
                b_obj.edit_message_text("🎬 <b>VIP Packages & ဈေးနှုန်းများ</b>\nPackage ရွေးချယ်ပါ:", chat_id=cid, message_id=mid, parse_mode="HTML", reply_markup=mk)
                return
            if data == "menu_upgrade":
                b_obj.answer_callback_query(call.id)
                upgs = get_upgrade_packages(True)
                mk = types.InlineKeyboardMarkup()
                for u in upgs:
                    mk.row(StyledButton(f"{u['name']} — {u['price']}", style="primary", callback_data=f"pkg:{u['key']}"))
                mk.row(StyledButton("⬅️ မူလမီနူးသို့", callback_data="back_home"))
                b_obj.edit_message_text("🔄 <b>Member ဟောင်း သက်တမ်းတိုး / Upgrade</b>\nUpgrade Package ရွေးချယ်ပါ:" if upgs else "⛔ Upgrade များ ပိတ်ထားပါသည်။", chat_id=cid, message_id=mid, parse_mode="HTML", reply_markup=mk)
                return
            if data.startswith("pkg:"):
                t, m = build_package_detail(bot_idx, data.split(":", 1)[1])
                if not t:
                    b_obj.answer_callback_query(call.id, "ပိတ်ထားပါသည်။", show_alert=True)
                    return
                b_obj.answer_callback_query(call.id)
                b_obj.edit_message_text(t, chat_id=cid, message_id=mid, parse_mode="HTML", reply_markup=m, disable_web_page_preview=True)
                return
            if data == "menu_poster":
                b_obj.answer_callback_query(call.id)
                with db_lock:
                    pl = db.get("poster_link", "")
                mk = types.InlineKeyboardMarkup()
                if pl:
                    mk.row(StyledButton("🖼️ Poster Channel ဝင်ရန်", style="primary", url=pl))
                mk.row(StyledButton("⬅️ မူလမီနူးသို့", callback_data="back_home"))
                b_obj.edit_message_text("🖼️ <b>VIP ဇာတ်ကား Poster များ</b>", chat_id=cid, message_id=mid, parse_mode="HTML", reply_markup=mk)
                return
            if data == "menu_guide":
                b_obj.answer_callback_query(call.id)
                send_guide_to_chat(bot_idx, cid)
                return
            if data == "my_orders":
                b_obj.answer_callback_query(call.id)
                with db_lock:
                    ords = [dict(o) for o in db.get("orders", []) if o.get("user_id") == uid][-10:][::-1]
                st_lbl = {"pending": "⏳ စစ်နေဆဲ", "approved": "✅ အတည်ပြုပြီး", "rejected": "❌ ငြင်းပယ်"}
                txt = "📋 <b>ကျွန်ုပ်၏ Order များ</b>\n\nOrder မရှိသေးပါ။" if not ords else "📋 <b>ကျွန်ုပ်၏ Order များ</b>\n━━━━━━━━━━━━━━\n" + "\n\n".join([
                    f"• <code>{esc(o['order_id'])}</code> | {st_lbl.get(o.get('status'), '')}\n  📦 {esc(o.get('package_name'))} (x{o.get('qty',1)}) — <b>{fmt_ks(o.get('amount'))}</b> | Tx:<code>{esc(o.get('tx_id','-'))}</code>" for o in ords
                ])
                mk = types.InlineKeyboardMarkup()
                mk.row(make_webapp_button("🧾 ငွေလွှဲပြေစာ ပို့ရန်", bot_idx, style="success"))
                mk.row(StyledButton("⬅️ မူလမီနူးသို့", callback_data="back_home"))
                b_obj.edit_message_text(txt, chat_id=cid, message_id=mid, parse_mode="HTML", reply_markup=mk)
                return

            if not _adm(uid):
                return

            if data == "adm_home":
                b_obj.answer_callback_query(call.id); admin_states.pop(uid, None)
                t, m = build_admin_home()
                b_obj.edit_message_text(t, chat_id=cid, message_id=mid, parse_mode="HTML", reply_markup=m)
            elif data == "adm_pending":
                b_obj.answer_callback_query(call.id)
                with db_lock:
                    ps = [dict(o) for o in db.get("orders", []) if o.get("status") == "pending"]
                mk = types.InlineKeyboardMarkup()
                for o in ps[:20]:
                    mk.row(StyledButton(f"🧾 {o['order_id']} | {o.get('user_name','')[:14]} | {fmt_ks(o.get('amount'))}", style="primary", callback_data=f"ord_v:{o['order_id']}"))
                mk.row(StyledButton("⬅️ Admin Panel", callback_data="adm_home"))
                b_obj.edit_message_text(f"⏳ <b>Pending Slips ({len(ps)})</b>", chat_id=cid, message_id=mid, parse_mode="HTML", reply_markup=mk)
            elif data == "adm_addsale":
                b_obj.answer_callback_query(call.id); admin_states[uid] = {"action": "awaiting_addsale"}
                b_obj.send_message(cid, "➕ ပြေစာပုံကို Caption: <code>ငွေပမာဏ | Package | Customerနာမည် | UserID | TxID6လုံး</code> ဖြင့် ပို့ပါ:", parse_mode="HTML")
            elif data == "adm_addexp":
                b_obj.answer_callback_query(call.id); admin_states[uid] = {"action": "awaiting_addexp"}
                b_obj.send_message(cid, "➖ <code>ငွေပမာဏ | အကြောင်းအရာ</code> ရိုက်ပို့ပါ:", parse_mode="HTML")
            elif data == "adm_find":
                b_obj.answer_callback_query(call.id); admin_states[uid] = {"action": "awaiting_find"}
                b_obj.send_message(cid, "🔍 နာမည် / User ID / TxID / Order ID ရိုက်ပို့ပါ:")
            elif data.startswith("rpt:"):
                rk = data.split(":", 1)[1]; b_obj.answer_callback_query(call.id)
                if rk == "custom":
                    admin_states[uid] = {"action": "awaiting_report_range"}
                    b_obj.send_message(cid, "📅 <code>YYYY-MM-DD YYYY-MM-DD</code> ရိုက်ပို့ပါ (ဥပမာ: <code>2026-12-01 2026-12-08</code>):", parse_mode="HTML")
                    return
                rt, rm = build_report_text_and_markup(rk)
                if len(rt) <= 3900:
                    try:
                        b_obj.edit_message_text(rt, chat_id=cid, message_id=mid, parse_mode="HTML", reply_markup=rm)
                        return
                    except Exception:
                        pass
                send_long_message(b_obj, cid, rt, reply_markup=rm)
            elif data.startswith("csv:"):
                _, sa, ea = data.split(":", 2); b_obj.answer_callback_query(call.id, "Generating CSV...")
                cb, fn = generate_csv_bytes(sa, ea)
                buf = io.BytesIO(cb); buf.name = fn
                b_obj.send_document(cid, buf, caption=f"📥 {fn}")
            elif data == "adm_switches":
                b_obj.answer_callback_query(call.id); show_switches_panel(b_obj, cid, mid)
            elif data == "tog_master":
                with db_lock:
                    db["bot_open"] = not db.get("bot_open", True); save_db()
                b_obj.answer_callback_query(call.id, "Updated!"); show_switches_panel(b_obj, cid, mid)
            elif data.startswith("tog_bot:"):
                bs = data.split(":", 1)[1]
                with db_lock:
                    db["bot_states"][bs] = not db["bot_states"].get(bs, True); save_db()
                b_obj.answer_callback_query(call.id, "Updated!"); show_switches_panel(b_obj, cid, mid)
            elif data == "adm_pkgs":
                b_obj.answer_callback_query(call.id); show_packages_panel(b_obj, cid, mid)
            elif data.startswith("tog_pkg:"):
                pk = data.split(":", 1)[1]
                with db_lock:
                    if pk in db["packages"]:
                        db["packages"][pk]["open"] = not db["packages"][pk].get("open", True); save_db()
                b_obj.answer_callback_query(call.id, "Toggled!"); show_packages_panel(b_obj, cid, mid)
            elif data.startswith("pkg_adm:"):
                pk = data.split(":", 1)[1]; b_obj.answer_callback_query(call.id)
                with db_lock:
                    p = db["packages"].get(pk)
                if p:
                    mk = types.InlineKeyboardMarkup()
                    mk.row(StyledButton("💰 ဈေးနှုန်းပြင်", style="primary", callback_data=f"edit_pkg_price:{pk}"), StyledButton("🔗 Link ပြင်", style="primary", callback_data=f"edit_pkg_link:{pk}"))
                    mk.row(StyledButton("⬅️ Packages", callback_data="adm_pkgs"))
                    b_obj.edit_message_text(f"📦 <b>{esc(p['name'])}</b>\nPrice: {esc(p['price'])}\nLink: {esc(p.get('link') or '-')}", chat_id=cid, message_id=mid, parse_mode="HTML", reply_markup=mk)
            elif data.startswith("edit_pkg_price:"):
                b_obj.answer_callback_query(call.id); admin_states[uid] = {"action": "awaiting_pkg_price", "pkg_key": data.split(":", 1)[1]}
                b_obj.send_message(cid, "💰 ဈေးနှုန်းအသစ် ရိုက်ပို့ပါ:")
            elif data.startswith("edit_pkg_link:"):
                b_obj.answer_callback_query(call.id); admin_states[uid] = {"action": "awaiting_pkg_link", "pkg_key": data.split(":", 1)[1]}
                b_obj.send_message(cid, "🔗 Channel Link အသစ် ရိုက်ပို့ပါ (ဖျက်ရန် <code>clear</code>):", parse_mode="HTML")
            elif data == "edit_special_price":
                b_obj.answer_callback_query(call.id); admin_states[uid] = {"action": "awaiting_special_price"}
                b_obj.send_message(cid, "💰 Special Price အသစ် ရိုက်ပို့ပါ:")
            elif data == "adm_new_upg":
                b_obj.answer_callback_query(call.id); admin_states[uid] = {"action": "awaiting_new_upg"}
                b_obj.send_message(cid, "⬆️ <code>50 | 60 | 2,000 Ks</code> ပုံစံဖြင့် ရိုက်ပို့ပါ:", parse_mode="HTML")
            elif data == "adm_tiers":
                b_obj.answer_callback_query(call.id); show_tiers_panel(b_obj, cid, mid)
            elif data.startswith("set_tier:"):
                tk = data.split(":", 1)[1]; b_obj.answer_callback_query(call.id)
                admin_states[uid] = {"action": "awaiting_tier_group", "tier_key": tk}
                b_obj.send_message(cid, f"🏅 Tier {esc(tk)}M Group မှ Forward ပို့ပါ (သို့) <code>-100xxxxxxxxxx</code> ID ရိုက်ပို့ပါ:", parse_mode="HTML")
            elif data.startswith("clr_tier:"):
                tk = data.split(":", 1)[1]
                with db_lock:
                    db["tier_groups"][tk]["chat_id"], db["tier_groups"][tk]["title"] = None, ""; save_db()
                b_obj.answer_callback_query(call.id, "Cleared!"); show_tiers_panel(b_obj, cid, mid)
            elif data == "adm_pay_cfg":
                b_obj.answer_callback_query(call.id); show_pay_config_panel(b_obj, cid, mid)
            elif data == "add_pay":
                b_obj.answer_callback_query(call.id); admin_states[uid] = {"action": "awaiting_add_pay"}
                b_obj.send_message(cid, "💳 <code>WavePay | 09987654321 | Mg Mg</code> ပုံစံဖြင့် ပို့ပါ:", parse_mode="HTML")
            elif data.startswith("del_pay:"):
                idx_p = int(data.split(":", 1)[1])
                with db_lock:
                    if 0 <= idx_p < len(db["payments"]):
                        db["payments"].pop(idx_p); save_db()
                b_obj.answer_callback_query(call.id, "Deleted!"); show_pay_config_panel(b_obj, cid, mid)
            elif data == "edit_poster":
                b_obj.answer_callback_query(call.id); admin_states[uid] = {"action": "awaiting_poster_link"}
                b_obj.send_message(cid, "🖼️ Poster Link အသစ် ရိုက်ပို့ပါ:")
            elif data == "edit_contacts":
                b_obj.answer_callback_query(call.id); admin_states[uid] = {"action": "awaiting_contacts"}
                b_obj.send_message(cid, "📩 Contacts များကို ကော်မာခံ၍ ရိုက်ပို့ပါ:")
            elif data == "adm_video":
                b_obj.answer_callback_query(call.id); show_video_panel(b_obj, cid, mid)
            elif data == "vid_upload":
                b_obj.answer_callback_query(call.id); admin_states[uid] = {"action": "awaiting_video"}
                b_obj.send_message(cid, "🎥 15 MB အောက် Video ဖိုင် ပေးပို့ပါ:")
            elif data == "vid_test":
                b_obj.answer_callback_query(call.id); send_guide_to_chat(bot_idx, cid)
            elif data == "vid_del":
                with db_lock:
                    db["tutorial_video"] = {"backup_chat_id": None, "backup_msg_id": None, "file_ids": {}, "caption": "🎥 <b>VIP Movie ဝယ်ယူနည်း လမ်းညွှန်</b>"}
                    save_db()
                b_obj.answer_callback_query(call.id, "Deleted!"); show_video_panel(b_obj, cid, mid)
            elif data == "adm_settings":
                b_obj.answer_callback_query(call.id); send_long_message(b_obj, cid, build_settings_dump())
        except Exception as e:
            logger.exception(f"Callback error: {e}")
            try:
                b_obj.answer_callback_query(call.id, str(e)[:100], show_alert=True)
            except Exception:
                pass

    @b_obj.message_handler(content_types=["photo", "video", "document", "audio", "voice", "sticker", "text"])
    def on_msg(msg):
        if msg.chat.type != "private":
            return
        uid, cid = msg.from_user.id, msg.chat.id
        record_user_profile(msg.from_user)

        if _adm(uid) and uid in admin_states and handle_admin_state_input(bot_idx, b_obj, msg):
            return
        if _adm(uid) and msg.reply_to_message:
            t_uid = extract_target_user_id_from_reply(msg.reply_to_message)
            if t_uid and t_uid != uid:
                forward_admin_reply_to_customer(b_obj, msg, t_uid)
                return

        txt = (msg.text or "").strip()
        if txt == "🏠 မူလမီနူး":
            send_home_menu(bot_idx, cid, user=msg.from_user)
            return
        if txt == "🧾 ပြေစာပို့ရန်":
            cmd_pay(msg)
            return
        if not is_bot_available(bot_idx) and not _adm(uid):
            b_obj.send_message(cid, "⛔ Bot ခေတ္တပိတ်ထားပါသည်။")
            return

        if msg.content_type in ("photo", "document") and not _adm(uid):
            mk = types.InlineKeyboardMarkup()
            mk.row(make_webapp_button("🧾 ငွေလွှဲပြေစာ ပို့ရန်", bot_idx, style="success"))
            mk.row(StyledButton("🏠 မူလမီနူး", callback_data="back_home"))
            b_obj.reply_to(
                msg,
                "⚠️ <b>သတိပေးချက်!</b>\n\nမန်ဘာအသစ်ဖြစ်စေ၊ <b>သက်တမ်းတိုး / Upgrade</b> ဖြစ်စေ ငွေလွှဲပြေစာကို Chat ထဲ တိုက်ရိုက်မပို့ပါနှင့်။\n"
                "အောက်ပါ <b>«🧾 ငွေလွှဲပြေစာ ပို့ရန်»</b> ခလုတ်မှသာ TxID ၆ လုံးနှင့်အတူ ပေးပို့ပါ။",
                parse_mode="HTML", reply_markup=mk,
            )
            return

        if not _adm(uid):
            uname = f"@{msg.from_user.username}" if msg.from_user.username else "မရှိ"
            hdr = f"💬 <b>Customer စာ ({esc(get_bot_label(bot_idx))})</b>\n👤 {esc(user_display_name(msg.from_user))} ({esc(uname)})\n🆔 User ID: <code>{uid}</code>\n"
            for aid in ADMIN_IDS:
                try:
                    if msg.content_type == "text":
                        b_obj.send_message(aid, f"{hdr}\n📝 {esc(msg.text)}\n\n<i>(Reply ထောက်၍ ပြန်ဖြေနိုင်သည်)</i>", parse_mode="HTML")
                    else:
                        b_obj.send_message(aid, f"{hdr}<i>(Reply ထောက်၍ ပြန်ဖြေနိုင်သည်)</i>", parse_mode="HTML")
                        b_obj.copy_message(aid, cid, msg.message_id)
                except Exception:
                    pass
            b_obj.send_message(cid, "✅ သင့်စာကို Admin ထံ ပေးပို့ပြီးပါပြီ။", reply_markup=build_persistent_reply_keyboard(bot_idx))

# ============================================================
# 11. MINI APP HMAC VERIFICATION & FLASK SERVER
# ============================================================
def verify_telegram_init_data(init_data_raw, pref_bot_idx=1):
    if not init_data_raw:
        return None, None
    try:
        parsed = dict(urllib.parse.parse_qsl(init_data_raw, keep_blank_values=True))
    except Exception:
        return None, None
    rec_hash = parsed.pop("hash", None)
    if not rec_hash:
        return None, None
    ad = parsed.get("auth_date")
    if ad and ad.isdigit() and abs(time.time() - int(ad)) > 86400:
        return None, None
    dcs = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
    for b_idx in [pref_bot_idx] + [i for i in sorted(BOT_TOKENS.keys()) if i != pref_bot_idx]:
        tok = BOT_TOKENS.get(b_idx)
        if not tok:
            continue
        sec = hmac.new(b"WebAppData", tok.encode("utf-8"), hashlib.sha256).digest()
        if hmac.compare_digest(hmac.new(sec, dcs.encode("utf-8"), hashlib.sha256).hexdigest(), rec_hash):
            ujson = parsed.get("user")
            return (json.loads(ujson), b_idx) if ujson else (None, None)
    return None, None

app = Flask(__name__)

@app.route("/", methods=["GET"])
def route_index():
    return jsonify({"status": "ok", "mmt": fmt_mmt(), "bots": sorted(bots.keys())})

@app.route("/health", methods=["GET"])
def route_health():
    return jsonify({"status": "healthy", "mmt": fmt_mmt()}), 200

@app.route("/miniapp/upload", methods=["GET"])
def route_miniapp_upload():
    path = os.path.join(BASE_DIR, "upload.html")
    if not os.path.exists(path):
        return "upload.html not found", 404
    resp = make_response(send_file(path))
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return resp

@app.route("/api/upload-config", methods=["GET"])
def route_upload_config():
    b_raw = request.args.get("bot", "1")
    b_int = int(b_raw) if b_raw.isdigit() else 1
    with db_lock:
        sp_str = db.get("special_price", "2,000 Ks")
        vip_pkgs = []
        for p in get_regular_packages(True):
            vip_pkgs.append({"key": p["key"], "name": p["name"], "price": p["price"], "price_int": parse_price_int(p["price"]), "allow_qty": p["key"] == "1", "require_note": p["key"] == "1"})
            if p["key"] == "1":
                vip_pkgs.append({"key": "special", "name": "1 Movie (အထူးကား)", "price": sp_str, "price_int": parse_price_int(sp_str), "allow_qty": True, "require_note": True})
        upg_pkgs = [{"key": u["key"], "name": u["name"], "price": u["price"], "price_int": parse_price_int(u["price"]), "allow_qty": False, "require_note": False} for u in get_upgrade_packages(True)]
        return jsonify({"ok": True, "bot_open": is_bot_available(b_int), "payments": list(db.get("payments", [])), "vip_packages": vip_pkgs, "upgrade_packages": upg_pkgs, "contacts": list(db.get("contacts", []))})

@app.route("/api/upload-slip", methods=["POST"])
def route_upload_slip():
    b_raw = request.form.get("bot", "1")
    pref_idx = int(b_raw) if str(b_raw).isdigit() else get_primary_bot_idx()
    tg_user, v_idx = verify_telegram_init_data(request.form.get("initData", ""), pref_bot_idx=pref_idx)
    if not tg_user:
        return jsonify({"ok": False, "error": "Telegram initData verification မအောင်မြင်ပါ။ Bot ထဲမှ ခလုတ်ကို နှိပ်၍ ပြန်ဖွင့်ပါ။"}), 403

    uid, bot_idx = int(tg_user["id"]), (v_idx or pref_idx)
    if not is_bot_available(bot_idx) and uid not in ADMIN_ID_SET:
        return jsonify({"ok": False, "error": "Bot ခေတ္တပိတ်ထားပါသည်။"}), 403

    pkg_key = (request.form.get("package") or "").strip()
    tx_id = (request.form.get("tx_id") or "").strip()
    note = (request.form.get("note") or "").strip()
    qty_raw = (request.form.get("qty") or "1").strip()
    slip_file = request.files.get("slip")

    if not re.fullmatch(r"\d{6}", tx_id):
        return jsonify({"ok": False, "error": "Transaction ID နောက်ဆုံး ဂဏန်း ၆ လုံး ထည့်ပါ။"}), 400
    if not slip_file:
        return jsonify({"ok": False, "error": "ပြေစာပုံ ရွေးချယ်ပေးပါ။"}), 400
    img_bytes = slip_file.read()
    if not img_bytes or len(img_bytes) > 15 * 1024 * 1024:
        return jsonify({"ok": False, "error": "ပုံဖိုင် 15 MB အောက်သာ တင်ပါ။"}), 400

    with db_lock:
        if pkg_key == "special":
            bp = db["packages"].get("1")
            if not bp or not bp.get("open", True):
                return jsonify({"ok": False, "error": "Package ပိတ်ထားပါသည်။"}), 400
            pkg_name, unit_price, allow_qty, req_note = "1 Movie (အထူးကား)", parse_price_int(db.get("special_price", "2,000 Ks")), True, True
        else:
            p = db["packages"].get(pkg_key)
            if not p or not p.get("open", True):
                return jsonify({"ok": False, "error": "Package မရှိ (သို့) ပိတ်ထားပါသည်။"}), 400
            pkg_name, unit_price, allow_qty, req_note = p["name"], parse_price_int(p.get("price")), (pkg_key == "1"), (pkg_key == "1")

    qty = int(qty_raw) if qty_raw.isdigit() else 1
    if allow_qty:
        if not (1 <= qty <= 20):
            return jsonify({"ok": False, "error": "အရေအတွက် 1 မှ 20 အတွင်း ရွေးပါ။"}), 400
    else:
        qty = 1
    if req_note and not note:
        return jsonify({"ok": False, "error": "1 Movie / အထူးကား အတွက် ဇာတ်ကားနာမည် (Note) မဖြစ်မနေ ဖြည့်ပါ။"}), 400

    total_amt = unit_price * qty
    ihash = hashlib.sha256(img_bytes).hexdigest()
    fn, ln, un = tg_user.get("first_name", ""), tg_user.get("last_name", ""), tg_user.get("username", "")
    full_name = f"{fn} {ln}".strip() or (f"@{un}" if un else str(uid))

    with order_lock, db_lock:
        if ihash in db["used_slips"]:
            return jsonify({"ok": False, "error": "ဤပြေစာပုံကို အသုံးပြုပြီးသား ဖြစ်နေပါသည်။"}), 409
        if tx_id in db["used_tx_ids"]:
            return jsonify({"ok": False, "error": f"Transaction ID ({tx_id}) ကို အသုံးပြုပြီးသား ဖြစ်နေပါသည်။"}), 409
        seq = db.get("next_order_seq", 1001); db["next_order_seq"] = seq + 1
        oid = f"ORD-{seq}"
        order = {
            "order_id": oid, "bot_idx": bot_idx, "source": get_bot_label(bot_idx),
            "user_id": uid, "user_name": full_name, "username": un,
            "package_key": pkg_key, "package_name": pkg_name, "qty": qty, "amount": total_amt,
            "tx_id": tx_id, "note": note, "slip_hash": ihash, "status": "pending",
            "created_at": fmt_mmt(), "notify_messages": [],
        }
        db["used_slips"][ihash] = oid
        db["used_tx_ids"][tx_id] = oid
        db["users"].setdefault(str(uid), {}).update({"id": uid, "first_name": fn, "last_name": ln, "username": un, "last_seen": fmt_mmt()})
        db["orders"].append(order)
        save_db()

    def _notify():
        try:
            dispatch_order_notifications(order, img_bytes, preferred_bot_idx=bot_idx)
            bots.get(bot_idx, get_primary_bot()).send_message(
                uid,
                f"⏳ <b>ပြေစာလက်ခံရရှိပါသည်!</b>\n🆔 Order ID: <code>{esc(oid)}</code>\n📦 {esc(pkg_name)} (x{qty}) — <b>{fmt_ks(total_amt)}</b>\n🔢 TxID: <code>{esc(tx_id)}</code>",
                parse_mode="HTML",
            )
        except Exception:
            pass
    threading.Thread(target=_notify, daemon=True).start()
    return jsonify({"ok": True, "order_id": oid, "package_name": pkg_name, "qty": qty, "amount": total_amt, "tx_id": tx_id})

# ============================================================
# 12. KEEP-AWAKE & STARTUP
# ============================================================
def keep_awake_loop():
    if not BASE_URL.startswith("http"):
        return
    url = f"{BASE_URL}/health"
    while True:
        time.sleep(max(30, KEEP_AWAKE_SECONDS))
        try:
            requests.get(url, timeout=10)
        except Exception:
            pass

def bot_polling_loop(b_idx, b_obj):
    while True:
        try:
            b_obj.infinity_polling(timeout=30, long_polling_timeout=25, allowed_updates=["message", "callback_query", "chat_join_request"], skip_pending=False)
        except Exception as e:
            logger.error(f"Bot {b_idx} polling error: {e}")
            time.sleep(5)

def bootstrap():
    for idx, tok in sorted(BOT_TOKENS.items()):
        tb = telebot.TeleBot(tok, parse_mode="HTML", threaded=True)
        bots[idx] = tb
        try:
            me = tb.get_me()
            bot_infos[idx] = {"id": me.id, "username": me.username, "first_name": me.first_name}
        except Exception:
            bot_infos[idx] = {"id": 0, "username": f"bot{idx}", "first_name": f"Bot {idx}"}
    load_db()
    setup_bot_commands()
    for idx, tb in sorted(bots.items()):
        register_bot_handlers(idx, tb)
        threading.Thread(target=bot_polling_loop, args=(idx, tb), name=f"Bot-{idx}", daemon=True).start()
    threading.Thread(target=keep_awake_loop, name="KeepAwake", daemon=True).start()

if __name__ == "__main__":
    bootstrap()
    app.run(host="0.0.0.0", port=PORT, threaded=True, use_reloader=False)
