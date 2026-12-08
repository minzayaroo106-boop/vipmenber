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
           