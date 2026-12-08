```python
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
# 1. LOGGING, TIMEZONE & ENVIRONMENT CONFIGURATION
# ============================================================
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(threadName)s: %(message)s",
)
logger = logging.getLogger("vip_multibot")

MMT = timezone(timedelta(hours=6, minutes=30))

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOCAL_DB_PATH = os.path.join(BASE_DIR, "kenbs_multi_db.json")

BOT_TOKENS = {}
t1 = os.environ.get("BOT_TOKEN_1") or os.environ.get("BOT_TOKEN") or ""
t2 = os.environ.get("BOT_TOKEN_2") or ""
t3 = os.environ.get("BOT_TOKEN_3") or ""
if t1.strip():
    BOT_TOKENS[1] = t1.strip()
if t2.strip():
    BOT_TOKENS[2] = t2.strip()
if t3.strip():
    BOT_TOKENS[3] = t3.strip()

if not BOT_TOKENS:
    raise RuntimeError("No BOT_TOKEN_1 / BOT_TOKEN provided in environment variables.")

ADMIN_IDS = []
raw_admins = os.environ.get("ADMIN_IDS") or os.environ.get("ADMIN_ID") or ""
for part in raw_admins.split(","):
    part = part.strip()
    if part.lstrip("-").isdigit():
        ADMIN_IDS.append(int(part))
ADMIN_ID_SET = set(ADMIN_IDS)

def _parse_int_env(name, default=None):
    val = (os.environ.get(name) or "").strip()
    if val and val.lstrip("-").isdigit():
        return int(val)
    return default

DB_CHANNEL_ID = _parse_int_env("DB_CHANNEL_ID")
SLIP_ARCHIVE_CHANNEL_ID = _parse_int_env("SLIP_ARCHIVE_CHANNEL_ID")
BASE_URL = (os.environ.get("BASE_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
PORT = int(os.environ.get("PORT", "10000"))
KEEP_AWAKE_SECONDS = int(os.environ.get("KEEP_AWAKE_SECONDS", "240"))

# Locks (RLock for DB to allow safe nested reads/writes)
db_lock = threading.RLock()
order_lock = threading.Lock()
jr_lock = threading.Lock()

# Runtime states
bots = {}          # {bot_idx: TeleBot}
bot_infos = {}     # {bot_idx: {"id": ..., "username": ..., "first_name": ...}}
admin_states = {}  # {admin_id: {"action": ..., ...}}

# ============================================================
# 2. CUSTOM STYLED INLINE BUTTON (Bot API 9.4+ style support)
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

# ============================================================
# 3. TIME & FORMATTING HELPERS
# ============================================================
def now_mmt():
    return datetime.now(MMT)

def fmt_mmt(dt=None):
    dt = dt or now_mmt()
    return dt.strftime("%Y-%m-%d %H:%M:%S")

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
    if 1 in bots:
        return 1
    return sorted(bots.keys())[0]

def get_primary_bot():
    return bots[get_primary_bot_idx()]

def get_bot_label(bot_idx):
    info = bot_infos.get(bot_idx) or {}
    uname = info.get("username")
    return f"Bot {bot_idx} (@{uname})" if uname else f"Bot {bot_idx}"

def get_miniapp_url(bot_idx, pkg=None):
    if not BASE_URL or not BASE_URL.startswith("https://"):
        return None
    params = {"bot": str(bot_idx)}
    if pkg:
        params["pkg"] = str(pkg)
    return f"{BASE_URL}/miniapp/upload?{urllib.parse.urlencode(params)}"

def make_webapp_button(text, bot_idx, pkg=None, style="success"):
    url = get_miniapp_url(bot_idx, pkg=pkg)
    if url:
        return StyledButton(text, style=style, web_app=types.WebAppInfo(url=url))
    return StyledButton(text, style=style, callback_data="no_https_url")

def send_long_message(bot_obj, chat_id, text, parse_mode="HTML", reply_markup=None, **kwargs):
    max_len = 3900
    if len(text) <= max_len:
        return bot_obj.send_message(
            chat_id, text, parse_mode=parse_mode, reply_markup=reply_markup,
            disable_web_page_preview=True, **kwargs
        )
    parts = []
    remaining = text
    while remaining:
        if len(remaining) <= max_len:
            parts.append(remaining)
            break
        split_at = remaining.rfind("\n", 0, max_len)
        if split_at <= 0:
            split_at = max_len
        parts.append(remaining[:split_at])
        remaining = remaining[split_at:].lstrip("\n")
    last_msg = None
    for idx, chunk in enumerate(parts):
        rm = reply_markup if idx == len(parts) - 1 else None
        last_msg = bot_obj.send_message(
            chat_id, chunk, parse_mode=parse_mode, reply_markup=rm,
            disable_web_page_preview=True, **kwargs
        )
    return last_msg

# ============================================================
# 4. DATABASE (CHANNEL BIO JSON DB + LOCAL BACKUP)
# ============================================================
def default_db():
    return {
        "bot_open": True,
        "bot_states": {"1": True, "2": True, "3": True},
        "poster_link": "https://t.me/+f6ZEADkKaZQwNmRl",
        "special_price": "2,000 Ks",
        "contacts": ["@moon_translate25", "@beststoryken"],
        "payments": [
            {"type": "KPay", "number": "09764199664", "name": "Min Zayar Oo"}
        ],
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
        "tutorial_video": {
            "backup_chat_id": None,
            "backup_msg_id": None,
            "file_ids": {},
            "caption": "🎥 <b>VIP Movie ဝယ်ယူနည်းနှင့် ပြေစာပို့နည်း လမ်းညွှန်</b>",
        },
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
    for k, v in d["bot_states"].items():
        data["bot_states"].setdefault(k, v)
    for k, v in d["packages"].items():
        data["packages"].setdefault(k, v)
    for k, v in d["tier_groups"].items():
        if k not in data["tier_groups"]:
            data["tier_groups"][k] = v
        else:
            for tk, tv in v.items():
                data["tier_groups"][k].setdefault(tk, tv)
    if not isinstance(data.get("used_slips"), dict):
        data["used_slips"] = {}
    if not isinstance(data.get("used_tx_ids"), dict):
        data["used_tx_ids"] = {}
    if not isinstance(data.get("tutorial_video"), dict):
        data["tutorial_video"] = d["tutorial_video"]
    else:
        for tk, tv in d["tutorial_video"].items():
            data["tutorial_video"].setdefault(tk, tv)
    return data

db = default_db()

def _extract_db_meta_from_bio(description):
    if not description:
        return None
    m = re.search(r"DB:(\{.*?\})", description, re.DOTALL)
    if not m:
        return None
    try:
        meta = json.loads(m.group(1))
        if isinstance(meta, dict) and meta.get("m") and meta.get("f"):
            return meta
    except Exception:
        pass
    return None

def load_db():
    global db
    with db_lock:
        loaded = None
        if DB_CHANNEL_ID and bots:
            try:
                pbot = get_primary_bot()
                chat_info = pbot.get_chat(DB_CHANNEL_ID)
                meta = _extract_db_meta_from_bio(getattr(chat_info, "description", "") or "")
                if meta:
                    file_info = pbot.get_file(meta["f"])
                    raw_bytes = pbot.download_file(file_info.file_path)
                    loaded = json.loads(raw_bytes.decode("utf-8"))
                    loaded["_db_msg_id"] = meta["m"]
                    loaded["_db_file_id"] = meta["f"]
                    logger.info(f"Loaded DB from DB_CHANNEL_ID bio (msg={meta['m']}).")
            except Exception as e:
                logger.warning(f"Could not load DB from DB_CHANNEL_ID bio: {e}")

        if loaded is None and os.path.exists(LOCAL_DB_PATH):
            try:
                with open(LOCAL_DB_PATH, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                logger.info("Loaded DB from local backup file.")
            except Exception as e:
                logger.warning(f"Could not load local DB backup: {e}")

        db = merge_defaults(loaded)
        try:
            with open(LOCAL_DB_PATH, "w", encoding="utf-8") as f:
                json.dump(db, f, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.error(f"Local DB write error: {e}")

def save_db(sync_channel=True):
    with db_lock:
        payload_bytes = json.dumps(db, ensure_ascii=False, indent=2).encode("utf-8")
        try:
            with open(LOCAL_DB_PATH, "w", encoding="utf-8") as f:
                f.write(payload_bytes.decode("utf-8"))
        except Exception as e:
            logger.error(f"Failed writing local DB backup: {e}")

        if not sync_channel or not DB_CHANNEL_ID or not bots:
            return

        pbot = get_primary_bot()
        caption = f"📦 VIP Multi-Bot DB Backup\n🕒 MMT: {fmt_mmt()}\n📊 Orders: {len(db.get('orders', []))} | Expenses: {len(db.get('expenses', []))}"
        msg_id = db.get("_db_msg_id")

        def _upload_new():
            bio_buf = io.BytesIO(payload_bytes)
            bio_buf.name = "kenbs_multi_db.json"
            sent = pbot.send_document(DB_CHANNEL_ID, bio_buf, caption=caption)
            db["_db_msg_id"] = sent.message_id
            db["_db_file_id"] = sent.document.file_id
            return sent.message_id, sent.document.file_id

        try:
            if msg_id:
                try:
                    bio_buf = io.BytesIO(payload_bytes)
                    bio_buf.name = "kenbs_multi_db.json"
                    media = types.InputMediaDocument(media=bio_buf, caption=caption)
                    edited = pbot.edit_message_media(media=media, chat_id=DB_CHANNEL_ID, message_id=msg_id)
                    db["_db_msg_id"] = edited.message_id
                    db["_db_file_id"] = edited.document.file_id
                except ApiTelegramException as ae:
                    if "message is not modified" in str(ae).lower():
                        pass
                    else:
                        _upload_new()
            else:
                _upload_new()

            if db.get("_db_msg_id") and db.get("_db_file_id"):
                new_bio = f'DB:{json.dumps({"m": db["_db_msg_id"], "f": db["_db_file_id"]}, separators=(",", ":"))}'
                try:
                    pbot.set_chat_description(DB_CHANNEL_ID, new_bio)
                except ApiTelegramException as ae:
                    if "not modified" not in str(ae).lower():
                        logger.warning(f"set_chat_description warning: {ae}")
        except Exception as e:
            logger.error(f"DB Channel sync failed: {e}")

# ============================================================
# 5. PACKAGE & BOT STATUS HELPERS
# ============================================================
def is_bot_available(bot_idx):
    with db_lock:
        if not db.get("bot_open", True):
            return False
        return bool(db.get("bot_states", {}).get(str(bot_idx), True))

def get_regular_packages(only_open=True):
    with db_lock:
        pkgs = [
            p for p in db["packages"].values()
            if not p.get("is_upgrade") and (not only_open or p.get("open", True))
        ]
    pkgs.sort(key=lambda x: (x.get("movies", 999), parse_price_int(x.get("price"))))
    return pkgs

def get_upgrade_packages(only_open=True):
    with db_lock:
        pkgs = [
            p for p in db["packages"].values()
            if p.get("is_upgrade") and (not only_open or p.get("open", True))
        ]
    pkgs.sort(key=lambda x: (x.get("from_tier", 0), x.get("to_tier", 0)))
    return pkgs

def classify_package_key(pkg_key, pkg_name=""):
    k = str(pkg_key or "").lower()
    n = str(pkg_name or "").lower()
    if k in ("1", "special") or "1 movie" in n or "အထူးကား" in n:
        return "single"
    if k.startswith("upg_") or "upgrade" in n or "→" in n or "->" in n:
        return "upgrade"
    return "full"

def record_user_profile(user):
    if not user:
        return
    uid = str(user.id)
    with db_lock:
        u = db["users"].setdefault(uid, {})
        u["id"] = user.id
        u["first_name"] = user.first_name or ""
        u["last_name"] = user.last_name or ""
        u["username"] = user.username or ""
        u["last_seen"] = fmt_mmt()
        u.setdefault("kb_bots", [])

def user_display_name(u):
    if isinstance(u, dict):
        fn = f"{u.get('first_name', '')} {u.get('last_name', '')}".strip()
        return fn or (f"@{u['username']}" if u.get("username") else str(u.get("id", "User")))
    fn = f"{getattr(u, 'first_name', '') or ''} {getattr(u, 'last_name', '') or ''}".strip()
    un = getattr(u, "username", None)
    return fn or (f"@{un}" if un else str(getattr(u, "id", "User")))

# ============================================================
# 6. BOT COMMAND SCOPES (CUSTOMER VS ADMIN SEPARATION)
# ============================================================
def setup_bot_commands():
    customer_cmds = [
        types.BotCommand("start", "🏠 မူလမီနူး ဖွင့်ရန်"),
        types.BotCommand("pay", "🧾 ငွေလွှဲပြေစာ ပို့ရန်"),
        types.BotCommand("poster", "🖼️ Poster Channel ကြည့်ရန်"),
        types.BotCommand("guide", "🎥 ဝယ်နည်း / အကူအညီ"),
    ]
    admin_cmds = [
        types.BotCommand("admin", "⚙️ Admin Control Panel"),
        types.BotCommand("report", "📊 အဝင်/အထွက် စာရင်းချုပ်"),
        types.BotCommand("export", "📥 Excel/CSV ဖိုင်ထုတ်ရန်"),
        types.BotCommand("find", "🔍 Customer ရှာဖွေစစ်ဆေးရန်"),
        types.BotCommand("settings", "🛠️ System Settings ကြည့်ရန်"),
        types.BotCommand("start", "🏠 Customer မူလမီနူး"),
    ]
    for b_idx, bot_obj in bots.items():
        try:
            bot_obj.set_my_commands(customer_cmds, scope=types.BotCommandScopeDefault())
            for aid in ADMIN_IDS:
                try:
                    bot_obj.set_my_commands(admin_cmds, scope=types.BotCommandScopeChat(chat_id=aid))
                except Exception as ae:
                    logger.warning(f"Bot {b_idx} set admin commands for {aid} failed: {ae}")
        except Exception as e:
            logger.warning(f"Bot {b_idx} command scope setup failed: {e}")

# ============================================================
# 7. CUSTOMER UI BUILDERS
# ============================================================
def build_persistent_reply_keyboard(bot_idx):
    rk = types.ReplyKeyboardMarkup(resize_keyboard=True, is_persistent=True)
    url = get_miniapp_url(bot_idx)
    if url:
        btn_pay = types.KeyboardButton("🧾 ပြေစာပို့ရန်", web_app=types.WebAppInfo(url=url))
    else:
        btn_pay = types.KeyboardButton("🧾 ပြေစာပို့ရန်")
    rk.row(types.KeyboardButton("🏠 မူလမီနူး"), btn_pay)
    return rk

def build_home_text_and_markup(bot_idx):
    with db_lock:
        contacts_str = " | ".join(db.get("contacts") or [])
        special_p = db.get("special_price", "2,000 Ks")

    text = (
        f"🎬 <b>VIP Movie Multi-Bot</b> မှ ကြိုဆိုပါတယ်!\n\n"
        f"• အဖွဲ့ဝင်အသစ်ဝင်လိုပါက <b>VIP ဝင်မယ်</b> ကို နှိပ်ပါ။\n"
        f"• Member ဟောင်းများ <b>သက်တမ်းတိုး / Upgrade</b> ကို နှိပ်ပါ။\n"
        f"• 1 Movie (အထူးကား): <b>{esc(special_p)}</b>\n\n"
        f"⚠️ <b>အရေးကြီးသတိပေးချက်:</b>\n"
        f"မန်ဘာအသစ်ဖြစ်စေ၊ <b>သက်တမ်းတိုး / Upgrade</b> ဖြစ်စေ ငွေလွှဲပြီးပါက Chat ထဲ ပုံတိုက်ရိုက်မပို့ဘဲ "
        f"<b>«🧾 ငွေလွှဲပြေစာ ပို့ရန်»</b> ခလုတ်မှသာ မဖြစ်မနေ ပေးပို့ပါ။\n\n"
        f"📩 ဆက်သွယ်ရန်: {esc(contacts_str)}"
    )

    mk = types.InlineKeyboardMarkup()
    mk.row(StyledButton("🎬 VIP ဝင်မယ် / ဈေးနှုန်းကြည့်မယ်", style="primary", callback_data="menu_vip"))
    mk.row(StyledButton("🔄 သက်တမ်းတိုး / Upgrade လုပ်မယ်", callback_data="menu_upgrade"))
    mk.row(make_webapp_button("🧾 ငွေလွှဲပြေစာ ပို့ရန်", bot_idx, style="success"))
    mk.row(
        StyledButton("🖼️ Poster များ", callback_data="menu_poster"),
        StyledButton("🎥 ဝယ်နည်း / အကူအညီ", callback_data="menu_guide"),
    )
    mk.row(StyledButton("📋 ကျွန်ုပ်၏ Order များ", callback_data="my_orders"))
    return text, mk

def send_home_menu(bot_idx, chat_id, user=None, force_kb_init=False):
    bot_obj = bots[bot_idx]
    if not is_bot_available(bot_idx) and (not user or user.id not in ADMIN_ID_SET):
        bot_obj.send_message(chat_id, "⛔ <b>ယခု Bot ကို ခေတ္တပိတ်ထားပါသည်။</b>\nနောက်မှ ပြန်လည်ကြိုးစားပါ။", parse_mode="HTML")
        return

    need_kb = False
    if user:
        record_user_profile(user)
        with db_lock:
            u = db["users"].get(str(user.id), {})
            kb_bots = u.get("kb_bots", [])
            if bot_idx not in kb_bots or force_kb_init:
                need_kb = True
                if bot_idx not in kb_bots:
                    kb_bots.append(bot_idx)
                    u["kb_bots"] = kb_bots
                    save_db(sync_channel=False)

    if need_kb:
        try:
            bot_obj.send_message(
                chat_id,
                "✨ <b>မင်္ဂလာပါ!</b> အောက်ခြေခလုတ်များကို အသင့်ပြင်ဆင်ပြီးပါပြီ။",
                parse_mode="HTML",
                reply_markup=build_persistent_reply_keyboard(bot_idx),
            )
        except Exception as e:
            logger.warning(f"Keyboard init failed: {e}")

    text, mk = build_home_text_and_markup(bot_idx)
    bot_obj.send_message(chat_id, text, parse_mode="HTML", reply_markup=mk, disable_web_page_preview=True)

def build_package_detail(bot_idx, pkg_key):
    with db_lock:
        pkg = db["packages"].get(pkg_key)
        payments = list(db.get("payments", []))
        special_price = db.get("special_price", "2,000 Ks")
        tier_groups = db.get("tier_groups", {})

    if not pkg or not pkg.get("open", True):
        return None, None

    pay_lines = []
    for p in payments:
        pay_lines.append(
            f"• <b>{esc(p.get('type', 'KPay'))}</b>: <code>{esc(p.get('number', ''))}</code> ({esc(p.get('name', ''))})"
        )
    pay_block = "\n".join(pay_lines) if pay_lines else "• Admin ထံ မေးမြန်းပါ"

    extra_note = ""
    if pkg_key == "1":
        extra_note = f"\n• 1 Movie (အထူးကား): <b>{esc(special_price)}</b>"

    text = (
        f"📦 <b>{esc(pkg['name'])}</b>\n"
        f"💰 ကျသင့်ငွေ: <b>{esc(pkg['price'])}</b>{extra_note}\n\n"
        f"💳 <b>ငွေလွှဲရန် အကောင့်များ (နှိပ်၍ Copy ယူနိုင်):</b>\n{pay_block}\n\n"
        f"⚠️ <b>သတိပေးချက်:</b>\n"
        f"မန်ဘာအသစ်ဖြစ်စေ၊ <b>သက်တမ်းတိုး / Upgrade</b> ဖြစ်စေ ငွေလွှဲပြီးပါက Chat ထဲ ပုံတိုက်ရိုက်မပို့ဘဲ "
        f"အောက်ပါ <b>«🧾 ငွေလွှဲပြေစာ ပို့ရန်»</b> ခလုတ်နေရာတွင်သာ မဖြစ်မနေ ထည့်ပေးပါ။\n"
        f"(Channel Link ရှိပါက Join Request ပါ တစ်ခါတည်း ပို့ထားနိုင်ပါသည်။)"
    )

    mk = types.InlineKeyboardMarkup()
    link = (pkg.get("link") or "").strip()
    if link:
        mk.row(StyledButton("🔗 VIP Channel သို့ Join Request ပို့ရန်", style="primary", url=link))
    elif pkg.get("is_upgrade") and pkg.get("to_tier"):
        # If upgrade has no custom link, check if target tier package has a link
        target_pkg = db["packages"].get(str(pkg.get("to_tier")))
        if target_pkg and (target_pkg.get("link") or "").strip():
            mk.row(StyledButton("🔗 Target VIP Channel သို့ Join Request ပို့ရန်", style="primary", url=target_pkg["link"].strip()))

    mk.row(make_webapp_button("🧾 ငွေလွှဲပြေစာ ပို့ရန်", bot_idx, pkg=pkg_key, style="success"))
    mk.row(StyledButton("⬅️ နောက်သို့", callback_data="menu_upgrade" if pkg.get("is_upgrade") else "menu_vip"))
    return text, mk

# ============================================================
# 8. JOIN REQUEST MONEY VERIFICATION & MULTI-BOT LIVE SYNC
# ============================================================
def check_user_existing_tiers(user_id, exclude_chat_id=None):
    with db_lock:
        tiers = dict(db.get("tier_groups", {}))
    found = []
    max_val = 0
    max_label = ""
    for t_key in sorted(tiers.keys(), key=lambda x: int(x) if str(x).isdigit() else 999):
        t = tiers[t_key]
        cid = t.get("chat_id")
        if not cid or cid == exclude_chat_id:
            continue
        is_member = False
        for b_idx, b_obj in bots.items():
            try:
                cm = b_obj.get_chat_member(cid, user_id)
                if cm.status in ("member", "administrator", "creator"):
                    is_member = True
                break
            except Exception:
                continue
        if is_member:
            val = int(t.get("value", 0))
            found.append({"tier": t_key, "slot": t.get("slot", ""), "label": t.get("label", ""), "value": val, "title": t.get("title", "")})
            if val >= max_val:
                max_val = val
                max_label = t.get("label") or f"{t_key}M ဟောင်း"
    return found, max_val, max_label

def evaluate_join_request_payment(user_id, target_chat_id):
    existing_tiers, max_existing_val, max_existing_label = check_user_existing_tiers(user_id, exclude_chat_id=target_chat_id)

    with db_lock:
        tiers = db.get("tier_groups", {})
        is_tier_target = False
        required_val = 0
        target_slot = ""
        target_title = ""
        for t_key, t in tiers.items():
            if t.get("chat_id") == target_chat_id:
                is_tier_target = True
                required_val = int(t.get("value", 0))
                target_slot = t.get("slot", "")
                target_title = t.get("title", "")
                break

        single_total = 0
        upgrade_total = 0
        full_total = 0
        pending_count = 0
        approved_count = 0

        for o in db.get("orders", []):
            if o.get("user_id") != user_id:
                continue
            st = o.get("status")
            if st == "pending":
                pending_count += 1
            elif st == "approved":
                approved_count += 1
                amt = int(o.get("amount", 0))
                cat = classify_package_key(o.get("package_key"), o.get("package_name"))
                if cat == "single":
                    single_total += amt
                elif cat == "upgrade":
                    upgrade_total += amt
                else:
                    full_total += amt

    has_full_pkg_in_bot = full_total > 0
    if has_full_pkg_in_bot:
        tier_paid_total = full_total + upgrade_total
    else:
        tier_paid_total = max_existing_val + upgrade_total

    all_bot_approved = single_total + full_total + upgrade_total

    if is_tier_target:
        if full_total == 0 and upgrade_total == 0:
            style = "danger"
            if max_existing_val > 0:
                btn_text = f"🔴 Upgrade မလွှဲရသေး ({max_existing_label}: {fmt_num(max_existing_val)} Ks)"
            else:
                btn_text = "🔴 ငွေမလွှဲရသေးပါ (0 Ks)"
        elif tier_paid_total < required_val:
            style = "danger"
            btn_text = f"🔴 ငွေမပြည့်သေး ({fmt_num(tier_paid_total)} / {fmt_num(required_val)} Ks)"
        else:
            style = "success"
            if not has_full_pkg_in_bot and max_existing_val > 0:
                btn_text = f"🟢 ငွေပြည့်ပြီး (ဟောင်း {fmt_num(max_existing_val)} + Upg {fmt_num(upgrade_total)} = {fmt_num(tier_paid_total)} Ks)"
            else:
                btn_text = f"🟢 ငွေပြည့်ပြီး : {fmt_num(tier_paid_total)} Ks"
    else:
        if all_bot_approved > 0:
            style = "success"
            btn_text = f"🟢 ငွေလွှဲပြီး : {fmt_num(all_bot_approved)} Ks"
        else:
            style = "danger"
            if max_existing_val > 0:
                btn_text = f"🔴 ငွေမလွှဲရသေးပါ ({max_existing_label}: {fmt_num(max_existing_val)} Ks)"
            else:
                btn_text = "🔴 ငွေမလွှဲရသေးပါ (0 Ks)"

    # Keep button label within comfortable length
    if len(btn_text) > 62:
        if style == "success" and is_tier_target:
            btn_text = f"🟢 ငွေပြည့်ပြီး : {fmt_num(tier_paid_total)} Ks"
        elif style == "danger" and max_existing_val > 0:
            btn_text = f"🔴 Upgrade မလွှဲရသေး ({fmt_num(max_existing_val)} Ks)"

    tier_desc = ", ".join([f"{x['slot']}({fmt_num(x['value'])})" for x in existing_tiers]) or "မရှိ"
    alert_text = (
        f"💳 ငွေတိုက်စစ်မှု အသေးစိတ်\n"
        f"━━━━━━━━━━━━━━\n"
        f"• Full Package: {fmt_ks(full_total)}\n"
        f"• Upgrade: {fmt_ks(upgrade_total)}\n"
        f"• 1 Movie/Special: {fmt_ks(single_total)}\n"
        f"• Member ဟောင်း Tier: {tier_desc}\n"
        f"• Target: {target_slot or 'General'} ({fmt_ks(required_val) if is_tier_target else 'Non-Tier'})\n"
        f"• တွက်ချက်ပြီးငွေ: {fmt_ks(tier_paid_total if is_tier_target else all_bot_approved)}\n"
        f"• Pending Slip: {pending_count} ခု"
    )
    if len(alert_text) > 195:
        alert_text = alert_text[:192] + "..."

    return {
        "style": style,
        "btn_text": btn_text,
        "alert_text": alert_text,
        "is_tier_target": is_tier_target,
        "required_val": required_val,
        "tier_paid_total": tier_paid_total,
        "all_bot_approved": all_bot_approved,
        "pending_count": pending_count,
    }

def build_jr_markup(jr_key, eval_res):
    mk = types.InlineKeyboardMarkup()
    mk.row(StyledButton(eval_res["btn_text"], style=eval_res["style"], callback_data=f"jr_info:{jr_key}"))
    mk.row(
        StyledButton("✅ Accept", style="success", callback_data=f"jr_ok:{jr_key}"),
        StyledButton("❌ Decline", style="danger", callback_data=f"jr_no:{jr_key}"),
    )
    return mk

def refresh_waiting_join_requests(user_id):
    with jr_lock:
        with db_lock:
            matching_keys = [
                k for k, v in db.get("pending_jrs", {}).items()
                if v.get("user_id") == user_id and v.get("status") == "pending"
            ]
    for jr_key in matching_keys:
        with db_lock:
            jr = db["pending_jrs"].get(jr_key)
            if not jr:
                continue
            target_chat_id = jr["chat_id"]
            admin_msgs = list(jr.get("admin_msgs", []))
        eval_res = evaluate_join_request_payment(user_id, target_chat_id)
        mk = build_jr_markup(jr_key, eval_res)
        for m in admin_msgs:
            b_obj = bots.get(m["bot_idx"])
            if not b_obj:
                continue
            try:
                b_obj.edit_message_reply_markup(
                    chat_id=m["chat_id"],
                    message_id=m["message_id"],
                    reply_markup=mk,
                )
            except ApiTelegramException as ae:
                if "message is not modified" not in str(ae).lower():
                    logger.warning(f"JR live refresh error (bot {m['bot_idx']}): {ae}")
            except Exception as e:
                logger.warning(f"JR live refresh error: {e}")

def handle_join_request_event(bot_idx, req):
    user = req.from_user
    chat = req.chat
    user_id = user.id
    chat_id = chat.id
    jr_key = f"{chat_id}:{user_id}"

    record_user_profile(user)
    bot_obj = bots[bot_idx]

    send_customer_dm = False
    with jr_lock:
        with db_lock:
            jr = db["pending_jrs"].get(jr_key)
            now_ts = time.time()
            # Reset if previous request was already resolved or older than 2 hours
            if not jr or jr.get("status") != "pending" or (now_ts - jr.get("created_ts", 0) > 7200 and not jr.get("admin_msgs")):
                jr = {
                    "jr_key": jr_key,
                    "chat_id": chat_id,
                    "chat_title": chat.title or str(chat_id),
                    "user_id": user_id,
                    "user_name": user_display_name(user),
                    "username": user.username or "",
                    "status": "pending",
                    "created_ts": now_ts,
                    "created_at": fmt_mmt(),
                    "customer_dm_sent": False,
                    "admin_msgs": [],
                    "notified_bots": [],
                }
                db["pending_jrs"][jr_key] = jr

            if not jr["customer_dm_sent"]:
                jr["customer_dm_sent"] = True
                send_customer_dm = True

            if bot_idx in jr.get("notified_bots", []):
                save_db(sync_channel=False)
                return
            jr["notified_bots"].append(bot_idx)
            save_db(sync_channel=False)

    # 1. Single Auto-DM to Customer (only once across all 3 bots)
    if send_customer_dm:
        dm_text = (
            f"👋 မင်္ဂလာပါ <b>{esc(user_display_name(user))}</b>!\n\n"
            f"📌 <b>{esc(chat.title or 'VIP Channel')}</b> သို့ Join Request ပို့ထားသည်ကို လက်ခံရရှိပါသည်။\n\n"
            f"⚠️ <b>အရေးကြီးသတိပေးချက်:</b>\n"
            f"မန်ဘာအသစ်ဖြစ်စေ၊ <b>သက်တမ်းတိုး / Upgrade</b> ဖြစ်စေ ငွေလွှဲပြီးပါက Chat ထဲ ပုံတိုက်ရိုက်မပို့ဘဲ "
            f"အောက်ပါ <b>«🧾 ငွေလွှဲပြေစာ ပို့ရန်»</b> ခလုတ်မှတစ်ဆင့်သာ ပြေစာတင်ပေးပါ။\n"
            f"(ငွေလွှဲပြေစာ တင်ပြီးသားဖြစ်ပါက Admin မှ စစ်ဆေးပြီး ခွင့်ပြုပေးပါမည်။)"
        )
        dm_mk = types.InlineKeyboardMarkup()
        dm_mk.row(make_webapp_button("🧾 ငွေလွှဲပြေစာ ပို့ရန်", bot_idx, style="success"))
        dm_mk.row(StyledButton("🏠 မူလမီနူး", callback_data="back_home"))
        try:
            bot_obj.send_message(user_id, dm_text, parse_mode="HTML", reply_markup=dm_mk)
        except Exception as e:
            logger.info(f"Auto-DM to user {user_id} via bot {bot_idx} failed (user may not have started this bot): {e}")

    # 2. Notify Admins with Green/Red status button + Accept/Decline
    eval_res = evaluate_join_request_payment(user_id, chat_id)
    mk = build_jr_markup(jr_key, eval_res)
    uname_str = f"@{user.username}" if user.username else "မရှိ"
    admin_text = (
        f"🚪 <b>Join Request အသစ် ({esc(get_bot_label(bot_idx))})</b>\n"
        f"━━━━━━━━━━━━━━\n"
        f"📢 Channel: <b>{esc(chat.title or str(chat_id))}</b>\n"
        f"👤 Name: <b>{esc(user_display_name(user))}</b>\n"
        f"🔗 Username: {esc(uname_str)}\n"
        f"🆔 User ID: <code>{user_id}</code>\n"
        f"🕒 Time: {fmt_mmt()}\n\n"
        f"<i>(ဤစာကို Reply ထောက်၍ Customer ထံ စာပြန်ပို့နိုင်သည်)</i>"
    )

    new_msgs = []
    for aid in ADMIN_IDS:
        try:
            sent = bot_obj.send_message(aid, admin_text, parse_mode="HTML", reply_markup=mk)
            new_msgs.append({"bot_idx": bot_idx, "chat_id": aid, "message_id": sent.message_id})
        except Exception as e:
            logger.warning(f"Send JR admin alert to {aid} via bot {bot_idx} failed: {e}")

    if new_msgs:
        with jr_lock:
            with db_lock:
                jr = db["pending_jrs"].get(jr_key)
                if jr:
                    jr["admin_msgs"].extend(new_msgs)
                    save_db(sync_channel=False)

# ============================================================
# 9. ORDER NOTIFICATIONS & APPROVE / EDIT / REJECT SYNC
# ============================================================
def build_order_admin_caption(order):
    status = order.get("status", "pending")
    badge = {"pending": "⏳ PENDING", "approved": "✅ APPROVED", "rejected": "❌ REJECTED"}.get(status, status)
    uname = f"@{order['username']}" if order.get("username") else "မရှိ"
    note = order.get("note") or "မရှိ"
    bot_src = order.get("source") or get_bot_label(order.get("bot_idx", 1))
    extra = ""
    if status == "approved":
        extra = f"\n✅ Approved by: <code>{order.get('approved_by')}</code> ({order.get('approved_at')})"
    elif status == "rejected":
        extra = f"\n❌ Rejected by: <code>{order.get('rejected_by')}</code> ({order.get('rejected_at')})"

    return (
        f"🧾 <b>ငွေလွှဲပြေစာ [{badge}]</b>\n"
        f"━━━━━━━━━━━━━━\n"
        f"🆔 Order ID: <code>{esc(order['order_id'])}</code>\n"
        f"🤖 Source: {esc(bot_src)}\n"
        f"👤 Customer: <b>{esc(order.get('user_name', 'User'))}</b> ({esc(uname)})\n"
        f"🆔 User ID: <code>{order.get('user_id') or 0}</code>\n"
        f"📦 Package: <b>{esc(order.get('package_name'))}</b> (x{order.get('qty', 1)})\n"
        f"💰 Amount: <b>{fmt_ks(order.get('amount', 0))}</b>\n"
        f"🔢 TxID (6 digits): <code>{esc(order.get('tx_id', '-'))}</code>\n"
        f"📝 Note/Movie: {esc(note)}\n"
        f"🕒 Time: {esc(order.get('created_at'))}"
        f"{extra}\n\n"
        f"<i>(Reply ထောက်၍ Customer ဆီ စာပို့နိုင်သည်)</i>"
    )

def build_order_action_markup(order_id):
    mk = types.InlineKeyboardMarkup()
    mk.row(
        StyledButton("✅ Approve", style="success", callback_data=f"ord_ok:{order_id}"),
        StyledButton("✏️ ငွေပြင်ပြီး Approve", style="primary", callback_data=f"ord_ed:{order_id}"),
    )
    mk.row(StyledButton("⚠️ Reject", style="danger", callback_data=f"ord_no:{order_id}"))
    return mk

def dispatch_order_notifications(order, img_bytes, preferred_bot_idx=1):
    caption = build_order_admin_caption(order)
    mk = build_order_action_markup(order["order_id"])
    notify_msgs = []
    pbot = get_primary_bot()
    pref_bot = bots.get(preferred_bot_idx, pbot)

    # 1. Archive to SLIP_ARCHIVE_CHANNEL_ID
    if SLIP_ARCHIVE_CHANNEL_ID:
        try:
            buf = io.BytesIO(img_bytes)
            buf.name = f"{order['order_id']}.jpg"
            sent = pbot.send_photo(SLIP_ARCHIVE_CHANNEL_ID, buf, caption=caption, parse_mode="HTML", reply_markup=mk)
            order["archive_msg_id"] = sent.message_id
            order["archive_file_id"] = sent.photo[-1].file_id
            notify_msgs.append({
                "bot_idx": get_primary_bot_idx(),
                "chat_id": SLIP_ARCHIVE_CHANNEL_ID,
                "message_id": sent.message_id,
                "has_photo": True,
            })
        except Exception as e:
            logger.error(f"Failed archiving slip to SLIP_ARCHIVE_CHANNEL_ID: {e}")

    # 2. Send to all ADMIN_IDS
    for aid in ADMIN_IDS:
        sent_ok = False
        for try_idx, try_bot in [(preferred_bot_idx, pref_bot), (get_primary_bot_idx(), pbot)]:
            if sent_ok:
                break
            try:
                buf = io.BytesIO(img_bytes)
                buf.name = f"{order['order_id']}.jpg"
                sent = try_bot.send_photo(aid, buf, caption=caption, parse_mode="HTML", reply_markup=mk)
                notify_msgs.append({
                    "bot_idx": try_idx,
                    "chat_id": aid,
                    "message_id": sent.message_id,
                    "has_photo": True,
                })
                sent_ok = True
            except Exception as e:
                logger.warning(f"Notify admin {aid} via bot {try_idx} failed: {e}")

    with db_lock:
        for o in db["orders"]:
            if o["order_id"] == order["order_id"]:
                o["notify_messages"] = notify_msgs
                o["archive_msg_id"] = order.get("archive_msg_id")
                o["archive_file_id"] = order.get("archive_file_id")
                break
        save_db()

def sync_order_notifications(order):
    caption = build_order_admin_caption(order)
    for m in order.get("notify_messages", []):
        b_obj = bots.get(m["bot_idx"])
        if not b_obj:
            continue
        try:
            if m.get("has_photo", True):
                b_obj.edit_message_caption(
                    caption=caption,
                    chat_id=m["chat_id"],
                    message_id=m["message_id"],
                    parse_mode="HTML",
                    reply_markup=None,
                )
            else:
                b_obj.edit_message_text(
                    text=caption,
                    chat_id=m["chat_id"],
                    message_id=m["message_id"],
                    parse_mode="HTML",
                    reply_markup=None,
                )
        except ApiTelegramException as ae:
            if "message is not modified" not in str(ae).lower():
                logger.warning(f"Sync order msg failed: {ae}")
        except Exception as e:
            logger.warning(f"Sync order msg error: {e}")

def approve_order_action(order_id, admin_id, override_amount=None):
    with order_lock:
        with db_lock:
            order = next((o for o in db["orders"] if o["order_id"] == order_id), None)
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
        # Notify customer
        b_idx = order.get("bot_idx") or get_primary_bot_idx()
        b_obj = bots.get(b_idx, get_primary_bot())
        link = (pkg.get("link") or "").strip() if pkg else ""
        if not link and pkg and pkg.get("is_upgrade") and pkg.get("to_tier"):
            with db_lock:
                tp = db["packages"].get(str(pkg["to_tier"]))
                link = (tp.get("link") or "").strip() if tp else ""

        cust_text = (
            f"✅ <b>ငွေလွှဲပြေစာ အတည်ပြုပြီးပါပြီ!</b>\n"
            f"━━━━━━━━━━━━━━\n"
            f"🆔 Order ID: <code>{esc(order_id)}</code>\n"
            f"📦 Package: <b>{esc(order.get('package_name'))}</b> (x{order.get('qty', 1)})\n"
            f"💰 ပမာဏ: <b>{fmt_ks(order.get('amount', 0))}</b>\n\n"
            f"ကျေးဇူးတင်ပါတယ်ခင်ဗျာ 🙏"
        )
        cust_mk = None
        if link:
            cust_mk = types.InlineKeyboardMarkup()
            cust_mk.row(StyledButton("🔗 VIP Channel သို့ Join Request ပို့ရန်", style="primary", url=link))
        try:
            b_obj.send_message(uid, cust_text, parse_mode="HTML", reply_markup=cust_mk)
        except Exception as e:
            logger.warning(f"Could not notify customer {uid} on approve: {e}")

        # Live update any waiting Join Request buttons across all 3 bots!
        refresh_waiting_join_requests(uid)

    return order, "Approved!"

def reject_order_action(order_id, admin_id):
    with order_lock:
        with db_lock:
            order = next((o for o in db["orders"] if o["order_id"] == order_id), None)
            if not order:
                return None, "Order မတွေ့ပါ။"
            if order.get("status") != "pending":
                return order, f"ဤ Order သည် {order.get('status')} ဖြစ်ပြီးသားပါ။"
            order["status"] = "rejected"
            order["rejected_by"] = admin_id
            order["rejected_at"] = fmt_mmt()
            # Unlock Image Hash and 6-digit TxID
            img_hash = order.get("slip_hash")
            tx_id = order.get("tx_id")
            if img_hash and db["used_slips"].get(img_hash) == order_id:
                db["used_slips"].pop(img_hash, None)
            if tx_id and db["used_tx_ids"].get(tx_id) == order_id:
                db["used_tx_ids"].pop(tx_id, None)
            contacts_str = " | ".join(db.get("contacts") or [])
            save_db()

    sync_order_notifications(order)

    uid = order.get("user_id")
    if uid:
        b_idx = order.get("bot_idx") or get_primary_bot_idx()
        b_obj = bots.get(b_idx, get_primary_bot())
        cust_text = (
            f"❌ <b>ငွေလွှဲပြေစာကို ငြင်းပယ်လိုက်ပါသည်</b>\n"
            f"━━━━━━━━━━━━━━\n"
            f"🆔 Order ID: <code>{esc(order_id)}</code>\n"
            f"📦 Package: <b>{esc(order.get('package_name'))}</b>\n"
            f"🔢 TxID: <code>{esc(order.get('tx_id', '-'))}</code>\n\n"
            f"ပြေစာမှန်ကန်စွာ ပြန်လည်တင်ပေးပါ (သို့) Admin ထံ ဆက်သွယ်ပါ။\n"
            f"📩 {esc(contacts_str)}"
        )
        mk = types.InlineKeyboardMarkup()
        mk.row(make_webapp_button("🧾 ပြေစာပြန်တင်ရန်", b_idx, style="success"))
        try:
            b_obj.send_message(uid, cust_text, parse_mode="HTML", reply_markup=mk)
        except Exception as e:
            logger.warning(f"Could not notify customer {uid} on reject: {e}")

    return order, "Rejected!"

# ============================================================
# 10. DATE-RANGE REPORT & CSV EXPORT ENGINE
# ============================================================
def get_range_bounds(range_key, custom_start=None, custom_end=None):
    now = now_mmt()
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    today_end = now.replace(hour=23, minute=59, second=59, microsecond=999999)

    if range_key == "today":
        return today_start, today_end, f"ယနေ့ ({today_start.strftime('%Y-%m-%d')})"
    if range_key == "yesterday":
        ys = today_start - timedelta(days=1)
        ye = today_end - timedelta(days=1)
        return ys, ye, f"မနေ့က ({ys.strftime('%Y-%m-%d')})"
    if range_key == "7d":
        s = today_start - timedelta(days=6)
        return s, today_end, f"၇ ရက်စာ ({s.strftime('%Y-%m-%d')} ~ {today_start.strftime('%Y-%m-%d')})"
    if range_key == "this_month":
        s = today_start.replace(day=1)
        return s, today_end, f"ယခုလ ({s.strftime('%Y-%m')})"
    if range_key == "last_month":
        first_this = today_start.replace(day=1)
        last_prev = first_this - timedelta(days=1)
        s = last_prev.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        e = last_prev.replace(hour=23, minute=59, second=59, microsecond=999999)
        return s, e, f"ပြီးခဲ့တဲ့လ ({s.strftime('%Y-%m')})"
    if range_key == "custom" and custom_start and custom_end:
        s = datetime.strptime(custom_start, "%Y-%m-%d").replace(hour=0, minute=0, second=0, tzinfo=MMT)
        e = datetime.strptime(custom_end, "%Y-%m-%d").replace(hour=23, minute=59, second=59, tzinfo=MMT)
        return s, e, f"{custom_start} ~ {custom_end}"
    return None, None, "စုစုပေါင်း (All Time)"

def filter_records_by_range(start_dt, end_dt):
    sales = []
    expenses = []
    with db_lock:
        for o in db.get("orders", []):
            if o.get("status") != "approved":
                continue
            dt = parse_mmt_dt(o.get("approved_at") or o.get("created_at"))
            if start_dt and end_dt:
                if not dt or not (start_dt <= dt <= end_dt):
                    continue
            sales.append(dict(o))

        for ex in db.get("expenses", []):
            dt = parse_mmt_dt(ex.get("created_at"))
            if start_dt and end_dt:
                if not dt or not (start_dt <= dt <= end_dt):
                    continue
            expenses.append(dict(ex))
    return sales, expenses

def build_report_text_and_markup(range_key="today", custom_start=None, custom_end=None):
    start_dt, end_dt, label = get_range_bounds(range_key, custom_start, custom_end)
    sales, expenses = filter_records_by_range(start_dt, end_dt)

    total_in = sum(int(o.get("amount", 0)) for o in sales)
    total_out = sum(int(e.get("amount", 0)) for e in expenses)
    net_profit = total_in - total_out

    by_source = {}
    by_pkg = {}
    for o in sales:
        src = o.get("source") or f"Bot {o.get('bot_idx', 1)}"
        by_source[src] = by_source.get(src, 0) + int(o.get("amount", 0))
        pname = o.get("package_name") or "Other"
        by_pkg[pname] = by_pkg.get(pname, 0) + int(o.get("amount", 0))

    src_lines = "\n".join([f"  • {esc(k)}: <b>{fmt_ks(v)}</b>" for k, v in sorted(by_source.items())]) or "  • မရှိသေးပါ"
    pkg_lines = "\n".join([f"  • {esc(k)}: <b>{fmt_ks(v)}</b>" for k, v in sorted(by_pkg.items(), key=lambda x: -x[1])]) or "  • မရှိသေးပါ"

    exp_lines_list = []
    for ex in expenses[-15:]:
        exp_lines_list.append(
            f"  • <code>{esc(ex['expense_id'])}</code> | <b>{fmt_ks(ex['amount'])}</b> — {esc(ex.get('reason', ''))} ({esc(ex.get('created_at', '')[:10])})"
        )
    exp_block = "\n".join(exp_lines_list) if exp_lines_list else "  • မရှိသေးပါ"
    if len(expenses) > 15:
        exp_block += f"\n  <i>... နှင့် နောက်ထပ် {len(expenses) - 15} ခု (CSV တွင် အပြည့်အစုံကြည့်နိုင်)</i>"

    text = (
        f"📊 <b>အဝင် / အထွက် စာရင်းချုပ်</b>\n"
        f"📅 ကာလ: <b>{esc(label)}</b>\n"
        f"━━━━━━━━━━━━━━\n"
        f"🟢 စုစုပေါင်းအဝင် (Sales): <b>{fmt_ks(total_in)}</b> ({len(sales)} ခု)\n"
        f"🔴 စုစုပေါင်းအထွက် (Expense): <b>{fmt_ks(total_out)}</b> ({len(expenses)} ခု)\n"
        f"💰 <b>အသားတင်လက်ကျန် (Net): {fmt_ks(net_profit)}</b>\n\n"
        f"🤖 <b>Bot / Source အလိုက်ဝင်ငွေ:</b>\n{src_lines}\n\n"
        f"📦 <b>Package အလိုက်ဝင်ငွေ:</b>\n{pkg_lines}\n\n"
        f"💸 <b>အထွက် / Refund မှတ်တမ်း:</b>\n{exp_block}"
    )

    s_arg = start_dt.strftime("%Y-%m-%d") if start_dt else "all"
    e_arg = end_dt.strftime("%Y-%m-%d") if end_dt else "all"

    mk = types.InlineKeyboardMarkup()
    mk.row(
        StyledButton("ယနေ့", callback_data="rpt:today"),
        StyledButton("မနေ့က", callback_data="rpt:yesterday"),
        StyledButton("၇ ရက်စာ", callback_data="rpt:7d"),
    )
    mk.row(
        StyledButton("ယခုလ", callback_data="rpt:this_month"),
        StyledButton("ပြီးခဲ့တဲ့လ", callback_data="rpt:last_month"),
        StyledButton("စုစုပေါင်း", callback_data="rpt:all"),
    )
    mk.row(StyledButton("📅 ရက်စွဲအပိုင်းအခြား ရွေးကြည့်မည်", style="primary", callback_data="rpt:custom"))
    mk.row(StyledButton("📥 ဤရက်စွဲ Excel/CSV ဖိုင်ထုတ်မည်", style="success", callback_data=f"csv:{s_arg}:{e_arg}"))
    mk.row(StyledButton("⬅️ Admin Panel", callback_data="adm_home"))
    return text, mk

def generate_csv_bytes(start_str, end_str):
    if start_str == "all" or end_str == "all":
        start_dt, end_dt, label = None, None, "All_Time"
    else:
        start_dt, end_dt, _ = get_range_bounds("custom", start_str, end_str)
        label = f"{start_str}_to_{end_str}"

    sales, expenses = filter_records_by_range(start_dt, end_dt)
    total_in = sum(int(o.get("amount", 0)) for o in sales)
    total_out = sum(int(e.get("amount", 0)) for e in expenses)

    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["Type", "ID", "Date (MMT)", "Source/Bot", "Customer/Reason", "User ID", "Package", "Qty", "TxID", "Amount (Ks)", "Note"])
    for o in sales:
        writer.writerow([
            "SALE (+)",
            o.get("order_id"),
            o.get("approved_at") or o.get("created_at"),
            o.get("source") or f"Bot {o.get('bot_idx', 1)}",
            o.get("user_name", ""),
            o.get("user_id", ""),
            o.get("package_name", ""),
            o.get("qty", 1),
            o.get("tx_id", ""),
            int(o.get("amount", 0)),
            o.get("note", ""),
        ])
    for ex in expenses:
        writer.writerow([
            "EXPENSE (-)",
            ex.get("expense_id"),
            ex.get("created_at"),
            "Admin",
            ex.get("reason", ""),
            "",
            "Expense/Refund",
            1,
            "",
            -int(ex.get("amount", 0)),
            f"By {ex.get('admin_id', '')}",
        ])
    writer.writerow([])
    writer.writerow(["SUMMARY", "Total Sales (+)", "", "", "", "", "", "", "", total_in, ""])
    writer.writerow(["SUMMARY", "Total Expenses (-)", "", "", "", "", "", "", "", -total_out, ""])
    writer.writerow(["SUMMARY", "Net Profit", "", "", "", "", "", "", "", total_in - total_out, ""])

    csv_bytes = ("\ufeff" + out.getvalue()).encode("utf-8")
    filename = f"vip_report_{label}.csv"
    return csv_bytes, filename

# ============================================================
# 11. ADMIN PANEL UI BUILDERS
# ============================================================
def build_admin_home():
    with db_lock:
        pending_cnt = sum(1 for o in db.get("orders", []) if o.get("status") == "pending")
        master_on = db.get("bot_open", True)

    sales_today, exp_today = filter_records_by_range(*get_range_bounds("today")[:2])
    in_t = sum(int(o.get("amount", 0)) for o in sales_today)
    out_t = sum(int(e.get("amount", 0)) for e in exp_today)

    active_bots_str = ", ".join([f"Bot {i}: {'🟢' if is_bot_available(i) else '🔴'}" for i in sorted(bots.keys())])

    text = (
        f"⚙️ <b>Admin Control Panel</b>\n"
        f"━━━━━━━━━━━━━━\n"
        f"🔌 Master Switch: {'🟢 ဖွင့်ထား' if master_on else '🔴 ပိတ်ထား'}\n"
        f"🤖 Bots: {active_bots_str}\n"
        f"⏳ Pending Slips: <b>{pending_cnt}</b> ခု\n\n"
        f"📅 <b>ယနေ့ ({today_str_mmt()}):</b>\n"
        f"• 🟢 အဝင်: <b>{fmt_ks(in_t)}</b> ({len(sales_today)} ခု)\n"
        f"• 🔴 အထွက်: <b>{fmt_ks(out_t)}</b>\n"
        f"• 💰 Net: <b>{fmt_ks(in_t - out_t)}</b>"
    )

    mk = types.InlineKeyboardMarkup()
    mk.row(StyledButton(f"⏳ မစစ်ရသေးသော Slip များ ({pending_cnt})", style="danger" if pending_cnt > 0 else "primary", callback_data="adm_pending"))
    mk.row(
        StyledButton("➕ အပြင်ပြေစာ ထည့်ရန်", style="success", callback_data="adm_addsale"),
        StyledButton("➖ အထွက် / Refund ထည့်မည်", style="danger", callback_data="adm_addexp"),
    )
    mk.row(
        StyledButton("📊 စာရင်းချုပ် (Report)", style="primary", callback_data="rpt:today"),
        StyledButton("🔍 Customer ရှာမည်", callback_data="adm_find"),
    )
    mk.row(
        StyledButton("📦 Package & Upgrade စီမံ", callback_data="adm_pkgs"),
        StyledButton("🏅 Tier Group သတ်မှတ်ရန်", callback_data="adm_tiers"),
    )
    mk.row(
        StyledButton("💳 ငွေလွှဲ / Link / Contact", callback_data="adm_pay_cfg"),
        StyledButton("🎥 အသုံးပြုနည်း Video စီမံရန်", callback_data="adm_video"),
    )
    mk.row(
        StyledButton("🔌 Bot အဖွင့်/အပိတ်", callback_data="adm_switches"),
        StyledButton("🛠️ Settings ကြည့်ရန်", callback_data="adm_settings"),
    )
    return text, mk

def build_find_customer_text(query):
    q = (query or "").strip()
    if not q:
        return "⚠️ ရှာဖွေလိုသော နာမည် / User ID / TxID / Order ID ထည့်ပါ။"

    q_lower = q.lower().lstrip("@")
    matched_uids = set()
    matched_orders = []

    with db_lock:
        for o in db.get("orders", []):
            if (
                q_lower in str(o.get("order_id", "")).lower()
                or q_lower == str(o.get("tx_id", "")).lower()
                or q_lower == str(o.get("user_id", "")).lower()
                or q_lower in str(o.get("user_name", "")).lower()
                or q_lower in str(o.get("username", "")).lower().lstrip("@")
            ):
                matched_orders.append(dict(o))
                if o.get("user_id"):
                    matched_uids.add(int(o["user_id"]))

        for uid_str, u in db.get("users", {}).items():
            if (
                q_lower == uid_str
                or q_lower in f"{u.get('first_name', '')} {u.get('last_name', '')}".lower()
                or q_lower in str(u.get("username", "")).lower().lstrip("@")
            ):
                matched_uids.add(int(uid_str))

    if q.isdigit():
        matched_uids.add(int(q))

    if not matched_uids and not matched_orders:
        return f"❌ <code>{esc(q)}</code> နှင့် ကိုက်ညီသော Customer / Order မတွေ့ပါ။"

    blocks = []
    for uid in sorted(matched_uids)[:5]:
        with db_lock:
            u = db["users"].get(str(uid), {})
            u_orders = [o for o in db.get("orders", []) if o.get("user_id") == uid]

        tiers, max_t_val, _ = check_user_existing_tiers(uid)
        tier_str = ", ".join([f"{t['slot']} ({t['title']})" for t in tiers]) or "မရှိ"

        app_full = sum(int(o.get("amount", 0)) for o in u_orders if o.get("status") == "approved" and classify_package_key(o.get("package_key"), o.get("package_name")) != "single")
        app_single = sum(int(o.get("amount", 0)) for o in u_orders if o.get("status") == "approved" and classify_package_key(o.get("package_key"), o.get("package_name")) == "single")
        name = user_display_name(u) if u else (u_orders[-1].get("user_name", "User") if u_orders else str(uid))
        uname = f"@{u['username']}" if u.get("username") else (f"@{u_orders[-1]['username']}" if u_orders and u_orders[-1].get("username") else "မရှိ")

        ord_lines = []
        for o in u_orders[-8:][::-1]:
            st_icon = {"pending": "⏳", "approved": "✅", "rejected": "❌"}.get(o.get("status"), "•")
            ord_lines.append(f"  {st_icon} <code>{esc(o['order_id'])}</code> | {esc(o.get('package_name'))} | <b>{fmt_ks(o.get('amount'))}</b> | Tx:<code>{esc(o.get('tx_id', '-'))}</code>")
        ord_block = "\n".join(ord_lines) if ord_lines else "  • Order မှတ်တမ်းမရှိသေးပါ"

        blocks.append(
            f"👤 <b>{esc(name)}</b> ({esc(uname)})\n"
            f"🆔 User ID: <code>{uid}</code>\n"
            f"🏅 Tier Groups: {esc(tier_str)}\n"
            f"💰 Approved (Full/Upgrade): <b>{fmt_ks(app_full)}</b> | (1 Movie): <b>{fmt_ks(app_single)}</b>\n"
            f"📋 <b>Orders ({len(u_orders)}):</b>\n{ord_block}"
        )

    # Also include external orders matched that had user_id == 0
    ext_orders = [o for o in matched_orders if not o.get("user_id")]
    if ext_orders:
        lines = []
        for o in ext_orders[-10:]:
            lines.append(f"  ✅ <code>{esc(o['order_id'])}</code> | {esc(o.get('user_name'))} | {esc(o.get('package_name'))} | <b>{fmt_ks(o.get('amount'))}</b> | Tx:<code>{esc(o.get('tx_id', '-'))}</code>")
        blocks.append("🧾 <b>External Orders (User ID မပါ):</b>\n" + "\n".join(lines))

    return "🔍 <b>Customer ရှာဖွေမှုရလဒ်</b>\n━━━━━━━━━━━━━━\n" + "\n\n".join(blocks) + "\n\n<i>(User ID ပါသော ရလဒ်ကို Reply ထောက်၍ စာပို့နိုင်သည်)</i>"

# ============================================================
# 12. ADMIN REPLY-TO-CUSTOMER & MEDIA HELPERS
# ============================================================
def extract_target_user_id_from_reply(reply_msg):
    if not reply_msg:
        return None
    if getattr(reply_msg, "forward_from", None):
        return reply_msg.forward_from.id
    fo = getattr(reply_msg, "forward_origin", None)
    if fo and getattr(fo, "sender_user", None):
        return fo.sender_user.id
    txt = (getattr(reply_msg, "text", None) or getattr(reply_msg, "caption", None) or "")
    for pat in (r"User ID:\s*(\d+)", r"🆔\s*(?:User ID:\s*)?(\d+)"):
        m = re.search(pat, txt)
        if m:
            return int(m.group(1))
    return None

def forward_admin_reply_to_customer(bot_obj, admin_msg, target_uid):
    try:
        ct = admin_msg.content_type
        if ct == "text":
            bot_obj.send_message(target_uid, f"📩 <b>Admin မှ ပြန်ကြားစာ:</b>\n\n{esc(admin_msg.text)}", parse_mode="HTML")
        elif ct == "photo":
            cap = f"📩 <b>Admin မှ ပြန်ကြားစာ:</b>\n{esc(admin_msg.caption)}" if admin_msg.caption else "📩 <b>Admin မှ ပုံပေးပို့ထားပါသည်</b>"
            bot_obj.send_photo(target_uid, admin_msg.photo[-1].file_id, caption=cap, parse_mode="HTML")
        elif ct == "video":
            cap = f"📩 <b>Admin မှ ပြန်ကြားစာ:</b>\n{esc(admin_msg.caption)}" if admin_msg.caption else "📩 <b>Admin မှ Video ပေးပို့ထားပါသည်</b>"
            bot_obj.send_video(target_uid, admin_msg.video.file_id, caption=cap, parse_mode="HTML")
        elif ct == "document":
            cap = f"📩 <b>Admin မှ ပြန်ကြားစာ:</b>\n{esc(admin_msg.caption)}" if admin_msg.caption else None
            bot_obj.send_document(target_uid, admin_msg.document.file_id, caption=cap, parse_mode="HTML")
        elif ct == "voice":
            bot_obj.send_voice(target_uid, admin_msg.voice.file_id, caption=esc(admin_msg.caption or ""))
        elif ct == "audio":
            bot_obj.send_audio(target_uid, admin_msg.audio.file_id, caption=esc(admin_msg.caption or ""))
        elif ct == "sticker":
            bot_obj.send_sticker(target_uid, admin_msg.sticker.file_id)
        else:
            bot_obj.copy_message(target_uid, admin_msg.chat.id, admin_msg.message_id)

        bot_obj.reply_to(admin_msg, f"✅ Customer (<code>{target_uid}</code>) ထံ ပေးပို့ပြီးပါပြီ။", parse_mode="HTML")
    except ApiTelegramException as ae:
        err = str(ae).lower()
        if "blocked" in err or "deactivated" in err or "chat not found" in err:
            bot_obj.reply_to(
                admin_msg,
                f"❌ <b>ပို့၍မရပါ!</b>\nCustomer (<code>{target_uid}</code>) သည် ဤ Bot ကို Block ထားသည် (သို့) Bot ကို မစတင်ရသေးပါ။",
                parse_mode="HTML",
            )
        else:
            bot_obj.reply_to(admin_msg, f"❌ Error: {esc(ae)}", parse_mode="HTML")
    except Exception as e:
        bot_obj.reply_to(admin_msg, f"❌ Error: {esc(e)}", parse_mode="HTML")

# ============================================================
# 13. VIDEO SYNC HELPER ACROSS ALL BOTS
# ============================================================
def sync_tutorial_video_across_bots(source_bot_idx, file_id, caption_html):
    src_bot = bots[source_bot_idx]
    finfo = src_bot.get_file(file_id)
    if finfo.file_size and finfo.file_size > 15 * 1024 * 1024:
        raise ValueError("Video ဖိုင်အရွယ်အစား 15 MB ထက် ကျော်နေပါသည်။ 15 MB အောက်သာ တင်ပါ။")

    video_bytes = src_bot.download_file(finfo.file_path)
    p_idx = get_primary_bot_idx()
    pbot = bots[p_idx]
    target_chat = DB_CHANNEL_ID or ADMIN_IDS[0]

    backup_msg_id = None
    file_ids = {}
    file_ids[str(source_bot_idx)] = file_id

    # Store backup in DB_CHANNEL_ID using primary bot
    buf_p = io.BytesIO(video_bytes)
    buf_p.name = "tutorial_guide.mp4"
    sent_p = pbot.send_video(target_chat, buf_p, caption=f"🎥 Tutorial Video Backup\n{caption_html}", parse_mode="HTML")
    backup_msg_id = sent_p.message_id
    file_ids[str(p_idx)] = sent_p.video.file_id

    # Sync file_id for remaining active bots
    for b_idx, b_obj in bots.items():
        if str(b_idx) in file_ids:
            continue
        try:
            buf = io.BytesIO(video_bytes)
            buf.name = "tutorial_guide.mp4"
            sent = b_obj.send_video(target_chat, buf, caption=f"🔄 Video Sync (Bot {b_idx})")
            file_ids[str(b_idx)] = sent.video.file_id
            # Clean up duplicate sync message in DB channel
            try:
                b_obj.delete_message(target_chat, sent.message_id)
            except Exception:
                pass
        except Exception as e:
            logger.warning(f"Video sync for bot {b_idx} failed: {e}")

    with db_lock:
        db["tutorial_video"] = {
            "backup_chat_id": target_chat,
            "backup_msg_id": backup_msg_id,
            "file_ids": file_ids,
            "caption": caption_html,
        }
        save_db()

# ============================================================
# 14. REGISTER BOT HANDLERS FOR EACH BOT INSTANCE
# ============================================================
def register_bot_handlers(bot_idx, bot_obj):
    def _is_admin(uid):
        return uid in ADMIN_ID_SET

    # ---------- JOIN REQUEST ----------
    @bot_obj.chat_join_request_handler()
    def on_join_request(req):
        try:
            handle_join_request_event(bot_idx, req)
        except Exception as e:
            logger.exception(f"Join request handler error (Bot {bot_idx}): {e}")

    # ---------- CUSTOMER & ADMIN COMMANDS ----------
    @bot_obj.message_handler(commands=["start"])
    def cmd_start(msg):
        if msg.chat.type != "private":
            return
        admin_states.pop(msg.from_user.id, None)
        send_home_menu(bot_idx, msg.chat.id, user=msg.from_user)

    @bot_obj.message_handler(commands=["pay"])
    def cmd_pay(msg):
        if msg.chat.type != "private":
            return
        admin_states.pop(msg.from_user.id, None)
        record_user_profile(msg.from_user)
        if not is_bot_available(bot_idx) and not _is_admin(msg.from_user.id):
            bot_obj.send_message(msg.chat.id, "⛔ ယခု Bot ကို ခေတ္တပိတ်ထားပါသည်။")
            return
        text = (
            "🧾 <b>ငွေလွှဲပြေစာ ပို့ရန်</b>\n\n"
            "⚠️ မန်ဘာအသစ်ဖြစ်စေ၊ <b>သက်တမ်းတိုး / Upgrade</b> ဖြစ်စေ ငွေလွှဲပြီးပါက Chat ထဲ ပုံတိုက်ရိုက်မပို့ဘဲ "
            "အောက်ပါခလုတ်ကို နှိပ်၍ Mini App မှတစ်ဆင့် ပေးပို့ပါ။"
        )
        mk = types.InlineKeyboardMarkup()
        mk.row(make_webapp_button("🧾 ငွေလွှဲပြေစာ ပို့ရန်", bot_idx, style="success"))
        mk.row(StyledButton("🏠 မူလမီနူး", callback_data="back_home"))
        bot_obj.send_message(msg.chat.id, text, parse_mode="HTML", reply_markup=mk)

    @bot_obj.message_handler(commands=["poster"])
    def cmd_poster(msg):
        if msg.chat.type != "private":
            return
        record_user_profile(msg.from_user)
        with db_lock:
            plink = db.get("poster_link", "")
        mk = types.InlineKeyboardMarkup()
        if plink:
            mk.row(StyledButton("🖼️ Poster Channel သို့ ဝင်ကြည့်ရန်", style="primary", url=plink))
        mk.row(StyledButton("🏠 မူလမီနူး", callback_data="back_home"))
        bot_obj.send_message(msg.chat.id, "🖼️ <b>VIP ဇာတ်ကား Poster များ ကြည့်ရှုရန်</b>\nအောက်ပါခလုတ်ကို နှိပ်ပါ။", parse_mode="HTML", reply_markup=mk)

    @bot_obj.message_handler(commands=["guide"])
    def cmd_guide(msg):
        if msg.chat.type != "private":
            return
        send_guide_to_chat(bot_idx, msg.chat.id, msg.from_user)

    @bot_obj.message_handler(commands=["cancel"])
    def cmd_cancel(msg):
        if _is_admin(msg.from_user.id):
            admin_states.pop(msg.from_user.id, None)
            bot_obj.send_message(msg.chat.id, "❎ လုပ်ဆောင်ချက်ကို ပယ်ဖျက်လိုက်ပါပြီ။")

    @bot_obj.message_handler(commands=["admin"])
    def cmd_admin(msg):
        if msg.chat.type != "private" or not _is_admin(msg.from_user.id):
            return
        admin_states.pop(msg.from_user.id, None)
        text, mk = build_admin_home()
        bot_obj.send_message(msg.chat.id, text, parse_mode="HTML", reply_markup=mk)

    @bot_obj.message_handler(commands=["today", "report"])
    def cmd_report(msg):
        if msg.chat.type != "private" or not _is_admin(msg.from_user.id):
            return
        admin_states.pop(msg.from_user.id, None)
        args = (msg.text or "").split()[1:]
        if len(args) >= 2 and re.fullmatch(r"\d{4}-\d{2}-\d{2}", args[0]) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", args[1]):
            text, mk = build_report_text_and_markup("custom", args[0], args[1])
        else:
            text, mk = build_report_text_and_markup("today")
        send_long_message(bot_obj, msg.chat.id, text, reply_markup=mk)

    @bot_obj.message_handler(commands=["export"])
    def cmd_export(msg):
        if msg.chat.type != "private" or not _is_admin(msg.from_user.id):
            return
        admin_states.pop(msg.from_user.id, None)
        args = (msg.text or "").split()[1:]
        if len(args) >= 2 and re.fullmatch(r"\d{4}-\d{2}-\d{2}", args[0]) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", args[1]):
            s_str, e_str = args[0], args[1]
        else:
            s_str, e_str = "all", "all"
        csv_bytes, fname = generate_csv_bytes(s_str, e_str)
        buf = io.BytesIO(csv_bytes)
        buf.name = fname
        bot_obj.send_document(msg.chat.id, buf, caption=f"📥 Excel/CSV Report ({fname})")

    @bot_obj.message_handler(commands=["find"])
    def cmd_find(msg):
        if msg.chat.type != "private" or not _is_admin(msg.from_user.id):
            return
        admin_states.pop(msg.from_user.id, None)
        q = (msg.text or "").partition(" ")[2].strip()
        if not q:
            admin_states[msg.from_user.id] = {"action": "awaiting_find"}
            bot_obj.send_message(msg.chat.id, "🔍 ရှာဖွေလိုသော <b>နာမည် / User ID / TxID / Order ID</b> ကို ရိုက်ပို့ပါ။", parse_mode="HTML")
            return
        res = build_find_customer_text(q)
        send_long_message(bot_obj, msg.chat.id, res)

    @bot_obj.message_handler(commands=["settings"])
    def cmd_settings(msg):
        if msg.chat.type != "private" or not _is_admin(msg.from_user.id):
            return
        admin_states.pop(msg.from_user.id, None)
        send_long_message(bot_obj, msg.chat.id, build_settings_dump())

    @bot_obj.message_handler(commands=["addsale"])
    def cmd_addsale(msg):
        if msg.chat.type != "private" or not _is_admin(msg.from_user.id):
            return
        admin_states[msg.from_user.id] = {"action": "awaiting_addsale"}
        bot_obj.send_message(
            msg.chat.id,
            "➕ <b>အပြင်ပြေစာ ထည့်ရန်</b>\n\n"
            "ပြေစာပုံကို အောက်ပါ Caption ပုံစံဖြင့် ပေးပို့ပါ:\n"
            "<code>ငွေပမာဏ | Package | Customerနာမည် | UserID(မထည့်လည်းရ) | TxID6လုံး(မထည့်လည်းရ)</code>\n\n"
            "ဥပမာ:\n"
            "<code>5000 | 10 Movies | Ko Aung | 123456789 | 654321</code>\n"
            "<code>2000 | Upgrade (10 -> 20) | Ma Su</code>\n\n"
            "<i>(/cancel ဖြင့် ပယ်ဖျက်နိုင်)</i>",
            parse_mode="HTML",
        )

    @bot_obj.message_handler(commands=["addexpense"])
    def cmd_addexpense(msg):
        if msg.chat.type != "private" or not _is_admin(msg.from_user.id):
            return
        raw = (msg.text or "").partition(" ")[2].strip()
        if not raw:
            admin_states[msg.from_user.id] = {"action": "awaiting_addexp"}
            bot_obj.send_message(
                msg.chat.id,
                "➖ <b>အထွက် / Refund စာရင်းထည့်ရန်</b>\n\n"
                "<code>ငွေပမာဏ | အကြောင်းအရာ</code> ပုံစံဖြင့် ပေးပို့ပါ:\n"
                "ဥပမာ: <code>15000 | FB Boost</code>",
                parse_mode="HTML",
            )
            return
        process_add_expense_text(bot_obj, msg.chat.id, msg.from_user.id, raw)

    @bot_obj.message_handler(commands=["delexpense"])
    def cmd_delexpense(msg):
        if msg.chat.type != "private" or not _is_admin(msg.from_user.id):
            return
        eid = (msg.text or "").partition(" ")[2].strip()
        if not eid:
            bot_obj.send_message(msg.chat.id, "သုံးနည်း: <code>/delexpense EXP-101</code>", parse_mode="HTML")
            return
        with db_lock:
            before = len(db.get("expenses", []))
            db["expenses"] = [e for e in db.get("expenses", []) if e.get("expense_id") != eid]
            after = len(db["expenses"])
            if before != after:
                save_db()
        if before != after:
            bot_obj.send_message(msg.chat.id, f"🗑️ Expense <code>{esc(eid)}</code> ကို ဖျက်ပြီးပါပြီ။", parse_mode="HTML")
        else:
            bot_obj.send_message(msg.chat.id, f"❌ Expense <code>{esc(eid)}</code> မတွေ့ပါ။", parse_mode="HTML")

    @bot_obj.message_handler(commands=["delorder"])
    def cmd_delorder(msg):
        if msg.chat.type != "private" or not _is_admin(msg.from_user.id):
            return
        oid = (msg.text or "").partition(" ")[2].strip()
        if not oid:
            bot_obj.send_message(msg.chat.id, "သုံးနည်း: <code>/delorder ORD-1001</code>", parse_mode="HTML")
            return
        removed = None
        with order_lock:
            with db_lock:
                for idx, o in enumerate(db.get("orders", [])):
                    if o.get("order_id") == oid:
                        removed = db["orders"].pop(idx)
                        break
                if removed:
                    if removed.get("slip_hash") and db["used_slips"].get(removed["slip_hash"]) == oid:
                        db["used_slips"].pop(removed["slip_hash"], None)
                    if removed.get("tx_id") and db["used_tx_ids"].get(removed["tx_id"]) == oid:
                        db["used_tx_ids"].pop(removed["tx_id"], None)
                    save_db()
        if removed:
            bot_obj.send_message(msg.chat.id, f"🗑️ Order <code>{esc(oid)}</code> ကို ဖျက်ပြီး Slip/TxID Lock များပါ ဖွင့်ပေးပြီးပါပြီ။", parse_mode="HTML")
        else:
            bot_obj.send_message(msg.chat.id, f"❌ Order <code>{esc(oid)}</code> မတွေ့ပါ။", parse_mode="HTML")

    @bot_obj.message_handler(commands=["sync"])
    def cmd_sync(msg):
        if msg.chat.type != "private" or not _is_admin(msg.from_user.id):
            return
        save_db(sync_channel=True)
        setup_bot_commands()
        bot_obj.send_message(msg.chat.id, "🔄 DB Channel Backup နှင့် Bot Command Menu များ Sync လုပ်ပြီးပါပြီ။")

    # ---------- CALLBACK QUERY HANDLER ----------
    @bot_obj.callback_query_handler(func=lambda c: True)
    def on_callback(call):
        uid = call.from_user.id
        cid = call.message.chat.id
        mid = call.message.message_id
        data = call.data or ""
        record_user_profile(call.from_user)

        try:
            # --- Join Request callbacks ---
            if data.startswith("jr_info:"):
                jr_key = data.split(":", 1)[1]
                with db_lock:
                    jr = db["pending_jrs"].get(jr_key)
                if not jr:
                    bot_obj.answer_callback_query(call.id, "Join Request မှတ်တမ်း မရှိတော့ပါ။", show_alert=True)
                    return
                eval_res = evaluate_join_request_payment(jr["user_id"], jr["chat_id"])
                bot_obj.answer_callback_query(call.id, eval_res["alert_text"], show_alert=True)
                return

            if data.startswith("jr_ok:") or data.startswith("jr_no:"):
                if not _is_admin(uid):
                    bot_obj.answer_callback_query(call.id, "Admin Only", show_alert=True)
                    return
                action, jr_key = data.split(":", 1)
                with jr_lock:
                    with db_lock:
                        jr = db["pending_jrs"].get(jr_key)
                        if not jr:
                            bot_obj.answer_callback_query(call.id, "မှတ်တမ်း မရှိတော့ပါ။", show_alert=True)
                            return
                        if jr.get("status") != "pending":
                            bot_obj.answer_callback_query(call.id, f"ပြီးဆုံးပြီးသား ({jr.get('status')}) ဖြစ်ပါသည်။", show_alert=True)
                            return
                        target_chat = jr["chat_id"]
                        target_user = jr["user_id"]
                        admin_msgs = list(jr.get("admin_msgs", []))

                done_ok = False
                last_err = ""
                for b_idx, b_obj in [(bot_idx, bot_obj)] + [(i, b) for i, b in bots.items() if i != bot_idx]:
                    try:
                        if action == "jr_ok":
                            b_obj.approve_chat_join_request(target_chat, target_user)
                        else:
                            b_obj.decline_chat_join_request(target_chat, target_user)
                        done_ok = True
                        break
                    except ApiTelegramException as ae:
                        last_err = str(ae)
                        if "user_already_participant" in last_err.lower() or "hide_requester_missing" in last_err.lower():
                            done_ok = True
                            break
                    except Exception as e:
                        last_err = str(e)

                if not done_ok:
                    bot_obj.answer_callback_query(call.id, f"Failed: {last_err[:120]}", show_alert=True)
                    return

                new_status = "accepted" if action == "jr_ok" else "declined"
                status_badge = "✅ ACCEPTED" if action == "jr_ok" else "❌ DECLINED"
                with jr_lock:
                    with db_lock:
                        if jr_key in db["pending_jrs"]:
                            db["pending_jrs"][jr_key]["status"] = new_status
                            db["pending_jrs"][jr_key]["resolved_at"] = fmt_mmt()
                            db["pending_jrs"][jr_key]["resolved_by"] = uid
                            # Keep db lean by cleaning old resolved entries
                            if len(db["pending_jrs"]) > 150:
                                for rk in list(db["pending_jrs"].keys()):
                                    if db["pending_jrs"][rk].get("status") != "pending":
                                        db["pending_jrs"].pop(rk, None)
                            save_db(sync_channel=False)

                # Hide buttons across ALL bots simultaneously
                for m in admin_msgs:
                    b_obj = bots.get(m["bot_idx"])
                    if not b_obj:
                        continue
                    try:
                        updated_txt = (
                            f"🚪 <b>Join Request [{status_badge}]</b>\n"
                            f"📢 Channel: <b>{esc(jr.get('chat_title'))}</b>\n"
                            f"👤 Customer: <b>{esc(jr.get('user_name'))}</b>\n"
                            f"🆔 User ID: <code>{target_user}</code>\n"
                            f"👮 By Admin: <code>{uid}</code> ({fmt_mmt()})"
                        )
                        b_obj.edit_message_text(updated_txt, chat_id=m["chat_id"], message_id=m["message_id"], parse_mode="HTML", reply_markup=None)
                    except Exception as e:
                        logger.warning(f"Hide JR buttons error: {e}")

                bot_obj.answer_callback_query(call.id, status_badge)
                return

            # --- Order callbacks ---
            if data.startswith("ord_ok:"):
                if not _is_admin(uid):
                    bot_obj.answer_callback_query(call.id, "Admin Only", show_alert=True)
                    return
                oid = data.split(":", 1)[1]
                _, msg_res = approve_order_action(oid, uid)
                bot_obj.answer_callback_query(call.id, msg_res)
                return

            if data.startswith("ord_no:"):
                if not _is_admin(uid):
                    bot_obj.answer_callback_query(call.id, "Admin Only", show_alert=True)
                    return
                oid = data.split(":", 1)[1]
                _, msg_res = reject_order_action(oid, uid)
                bot_obj.answer_callback_query(call.id, msg_res)
                return

            if data.startswith("ord_ed:"):
                if not _is_admin(uid):
                    bot_obj.answer_callback_query(call.id, "Admin Only", show_alert=True)
                    return
                oid = data.split(":", 1)[1]
                with db_lock:
                    order = next((o for o in db["orders"] if o["order_id"] == oid), None)
                if not order or order.get("status") != "pending":
                    bot_obj.answer_callback_query(call.id, "Order သည် Pending မဟုတ်တော့ပါ။", show_alert=True)
                    return
                admin_states[uid] = {"action": "awaiting_edit_approve", "order_id": oid}
                bot_obj.answer_callback_query(call.id)
                bot_obj.send_message(
                    cid,
                    f"✏️ Order <code>{esc(oid)}</code> ({esc(order.get('user_name'))}) အတွက် <b>အမှန်တကယ်ဝင်သော ငွေပမာဏ (Ks)</b> ကို ဂဏန်းသီးသန့် ရိုက်ပို့ပါ:\n(လက်ရှိ: {fmt_ks(order.get('amount'))} | /cancel ဖြင့် ပယ်ဖျက်နိုင်)",
                    parse_mode="HTML",
                )
                return

            if data.startswith("ord_v:"):
                if not _is_admin(uid):
                    return
                oid = data.split(":", 1)[1]
                with db_lock:
                    order = next((o for o in db["orders"] if o["order_id"] == oid), None)
                if not order:
                    bot_obj.answer_callback_query(call.id, "Order မတွေ့ပါ။", show_alert=True)
                    return
                bot_obj.answer_callback_query(call.id)
                cap = build_order_admin_caption(order)
                mk = build_order_action_markup(oid) if order.get("status") == "pending" else None
                fid = order.get("archive_file_id")
                sent_photo = False
                if fid:
                    try:
                        # file_id from primary bot; try primary or forward from archive
                        pbot = get_primary_bot()
                        if bot_idx == get_primary_bot_idx():
                            bot_obj.send_photo(cid, fid, caption=cap, parse_mode="HTML", reply_markup=mk)
                            sent_photo = True
                        else:
                            finfo = pbot.get_file(fid)
                            b_bytes = pbot.download_file(finfo.file_path)
                            buf = io.BytesIO(b_bytes)
                            buf.name = f"{oid}.jpg"
                            bot_obj.send_photo(cid, buf, caption=cap, parse_mode="HTML", reply_markup=mk)
                            sent_photo = True
                    except Exception:
                        sent_photo = False
                if not sent_photo:
                    bot_obj.send_message(cid, cap, parse_mode="HTML", reply_markup=mk)
                return

            # --- Customer menu callbacks ---
            if data == "no_https_url":
                bot_obj.answer_callback_query(call.id, "HTTPS BASE_URL မသတ်မှတ်ရသေးပါ။ Admin မှ BASE_URL ထည့်ပေးရန်လိုအပ်ပါသည်။", show_alert=True)
                return

            if data == "back_home":
                bot_obj.answer_callback_query(call.id)
                text, mk = build_home_text_and_markup(bot_idx)
                try:
                    bot_obj.edit_message_text(text, chat_id=cid, message_id=mid, parse_mode="HTML", reply_markup=mk, disable_web_page_preview=True)
                except Exception:
                    bot_obj.send_message(cid, text, parse_mode="HTML", reply_markup=mk, disable_web_page_preview=True)
                return

            if data == "menu_vip":
                if not is_bot_available(bot_idx) and not _is_admin(uid):
                    bot_obj.answer_callback_query(call.id, "Bot ခေတ္တပိတ်ထားပါသည်။", show_alert=True)
                    return
                bot_obj.answer_callback_query(call.id)
                pkgs = get_regular_packages(only_open=True)
                with db_lock:
                    sp = db.get("special_price", "2,000 Ks")
                text = (
                    f"🎬 <b>VIP Packages & ဈေးနှုန်းများ</b>\n\n"
                    f"မိမိဝယ်ယူလိုသော Package ကို ရွေးချယ်ပါ:\n"
                    f"<i>(1 Movie အထူးကား: {esc(sp)})</i>"
                )
                mk = types.InlineKeyboardMarkup()
                for p in pkgs:
                    mk.row(StyledButton(f"🎬 {p['name']} — {p['price']}", style="primary", callback_data=f"pkg:{p['key']}"))
                mk.row(StyledButton("⬅️ မူလမီနူးသို့", callback_data="back_home"))
                bot_obj.edit_message_text(text, chat_id=cid, message_id=mid, parse_mode="HTML", reply_markup=mk)
                return

            if data == "menu_upgrade":
                if not is_bot_available(bot_idx) and not _is_admin(uid):
                    bot_obj.answer_callback_query(call.id, "Bot ခေတ္တပိတ်ထားပါသည်။", show_alert=True)
                    return
                bot_obj.answer_callback_query(call.id)
                upgs = get_upgrade_packages(only_open=True)
                text = (
                    "🔄 <b>Member ဟောင်း သက်တမ်းတိုး / Upgrade</b>\n\n"
                    "မိမိတိုးမြှင့်လိုသော Upgrade Package ကို ရွေးချယ်ပါ:\n"
                    "<i>(ငွေလွှဲပြီးပါက Chat ထဲ ပုံတိုက်ရိုက်မပို့ဘဲ «🧾 ငွေလွှဲပြေစာ ပို့ရန်» ခလုတ်မှသာ ပေးပို့ပါ)</i>"
                )
                mk = types.InlineKeyboardMarkup()
                if upgs:
                    for u in upgs:
                        mk.row(StyledButton(f"{u['name']} — {u['price']}", style="primary", callback_data=f"pkg:{u['key']}"))
                else:
                    text += "\n\n⛔ လောလောဆယ် Upgrade Package များ ပိတ်ထားပါသည်။"
                mk.row(StyledButton("⬅️ မူလမီနူးသို့", callback_data="back_home"))
                bot_obj.edit_message_text(text, chat_id=cid, message_id=mid, parse_mode="HTML", reply_markup=mk)
                return

            if data.startswith("pkg:"):
                pkg_key = data.split(":", 1)[1]
                text, mk = build_package_detail(bot_idx, pkg_key)
                if not text:
                    bot_obj.answer_callback_query(call.id, "ဤ Package ကို ပိတ်ထားပါသည်။", show_alert=True)
                    return
                bot_obj.answer_callback_query(call.id)
                bot_obj.edit_message_text(text, chat_id=cid, message_id=mid, parse_mode="HTML", reply_markup=mk, disable_web_page_preview=True)
                return

            if data == "menu_poster":
                bot_obj.answer_callback_query(call.id)
                with db_lock:
                    plink = db.get("poster_link", "")
                mk = types.InlineKeyboardMarkup()
                if plink:
                    mk.row(StyledButton("🖼️ Poster Channel သို့ ဝင်ကြည့်ရန်", style="primary", url=plink))
                mk.row(StyledButton("⬅️ မူလမီနူးသို့", callback_data="back_home"))
                bot_obj.edit_message_text(
                    "🖼️ <b>VIP ဇာတ်ကား Poster များ ကြည့်ရှုရန်</b>\n\nအောက်ပါခလုတ်ကို နှိပ်၍ ဝင်ရောက်ကြည့်ရှုနိုင်ပါသည်။",
                    chat_id=cid, message_id=mid, parse_mode="HTML", reply_markup=mk,
                )
                return

            if data == "menu_guide":
                bot_obj.answer_callback_query(call.id)
                send_guide_to_chat(bot_idx, cid, call.from_user)
                return

            if data == "my_orders":
                bot_obj.answer_callback_query(call.id)
                with db_lock:
                    my_ords = [dict(o) for o in db.get("orders", []) if o.get("user_id") == uid][-10:][::-1]
                if not my_ords:
                    txt = "📋 <b>ကျွန်ုပ်၏ Order များ</b>\n\nသင်တင်ထားသော Order မရှိသေးပါ။"
                else:
                    lines = []
                    for o in my_ords:
                        st_lbl = {
                            "pending": "⏳ စစ်နေဆဲ",
                            "approved": "✅ အတည်ပြုပြီး",
                            "rejected": "❌ ငြင်းပယ်",
                        }.get(o.get("status"), o.get("status"))
                        lines.append(
                            f"• <code>{esc(o['order_id'])}</code> | {st_lbl}\n"
                            f"  📦 {esc(o.get('package_name'))} (x{o.get('qty', 1)}) — <b>{fmt_ks(o.get('amount'))}</b>\n"
                            f"  🔢 TxID: <code>{esc(o.get('tx_id', '-'))}</code> | 🕒 {esc(o.get('created_at', ''))}"
                        )
                    txt = "📋 <b>ကျွန်ုပ်၏ နောက်ဆုံး Order များ</b>\n━━━━━━━━━━━━━━\n" + "\n\n".join(lines)
                mk = types.InlineKeyboardMarkup()
                mk.row(make_webapp_button("🧾 ငွေလွှဲပြေစာ ပို့ရန်", bot_idx, style="success"))
                mk.row(StyledButton("⬅️ မူလမီနူးသို့", callback_data="back_home"))
                bot_obj.edit_message_text(txt, chat_id=cid, message_id=mid, parse_mode="HTML", reply_markup=mk)
                return

            # --- Admin callbacks ---
            if not _is_admin(uid):
                bot_obj.answer_callback_query(call.id, "Unauthorized", show_alert=True)
                return

            if data == "adm_home":
                bot_obj.answer_callback_query(call.id)
                admin_states.pop(uid, None)
                text, mk = build_admin_home()
                bot_obj.edit_message_text(text, chat_id=cid, message_id=mid, parse_mode="HTML", reply_markup=mk)
                return

            if data == "adm_pending":
                bot_obj.answer_callback_query(call.id)
                with db_lock:
                    pends = [dict(o) for o in db.get("orders", []) if o.get("status") == "pending"]
                mk = types.InlineKeyboardMarkup()
                if not pends:
                    txt = "⏳ <b>မစစ်ရသေးသော Slip များ</b>\n\n✅ မစစ်ရသေးသော Slip မရှိပါ။"
                else:
                    txt = f"⏳ <b>မစစ်ရသေးသော Slip များ ({len(pends)} ခု)</b>\n\nအောက်ပါ Order ကိုနှိပ်၍ စစ်ဆေး Approve/Reject ပြုလုပ်နိုင်ပါသည်:"
                    for o in pends[:20]:
                        mk.row(StyledButton(
                            f"🧾 {o['order_id']} | {o.get('user_name', 'User')[:15]} | {fmt_ks(o.get('amount'))}",
                            style="primary",
                            callback_data=f"ord_v:{o['order_id']}",
                        ))
                mk.row(StyledButton("⬅️ Admin Panel", callback_data="adm_home"))
                bot_obj.edit_message_text(txt, chat_id=cid, message_id=mid, parse_mode="HTML", reply_markup=mk)
                return

            if data == "adm_addsale":
                bot_obj.answer_callback_query(call.id)
                admin_states[uid] = {"action": "awaiting_addsale"}
                bot_obj.send_message(
                    cid,
                    "➕ <b>အပြင်ပြေစာ ထည့်ရန်</b>\n\n"
                    "ပြေစာပုံကို အောက်ပါ Caption ပုံစံဖြင့် ပေးပို့ပါ:\n"
                    "<code>ငွေပမာဏ | Package | Customerနာမည် | UserID(မထည့်လည်းရ) | TxID6လုံး(မထည့်လည်းရ)</code>\n\n"
                    "ဥပမာ:\n<code>5000 | 10 Movies | Ko Aung | 123456789 | 654321</code>\n"
                    "<i>(/cancel ဖြင့် ပယ်ဖျက်နိုင်)</i>",
                    parse_mode="HTML",
                )
                return

            if data == "adm_addexp":
                bot_obj.answer_callback_query(call.id)
                admin_states[uid] = {"action": "awaiting_addexp"}
                bot_obj.send_message(
                    cid,
                    "➖ <b>အထွက် / Refund စာရင်းထည့်ရန်</b>\n\n"
                    "<code>ငွေပမာဏ | အကြောင်းအရာ</code> ပုံစံဖြင့် ရိုက်ပို့ပါ:\n"
                    "ဥပမာ: <code>15000 | FB Boost</code>\n<i>(/cancel ဖြင့် ပယ်ဖျက်နိုင်)</i>",
                    parse_mode="HTML",
                )
                return

            if data == "adm_find":
                bot_obj.answer_callback_query(call.id)
                admin_states[uid] = {"action": "awaiting_find"}
                bot_obj.send_message(cid, "🔍 ရှာဖွေလိုသော <b>နာမည် / User ID / TxID / Order ID</b> ကို ရိုက်ပို့ပါ:", parse_mode="HTML")
                return

            if data.startswith("rpt:"):
                rkey = data.split(":", 1)[1]
                bot_obj.answer_callback_query(call.id)
                if rkey == "custom":
                    admin_states[uid] = {"action": "awaiting_report_range"}
                    bot_obj.send_message(
                        cid,
                        "📅 <b>ရက်စွဲအပိုင်းအခြား ရွေးကြည့်ရန်</b>\n\n"
                        "<code>YYYY-MM-DD YYYY-MM-DD</code> ပုံစံဖြင့် ရိုက်ပို့ပါ:\n"
                        "ဥပမာ: <code>2026-12-01 2026-12-08</code>",
                        parse_mode="HTML",
                    )
                    return
                text, mk = build_report_text_and_markup(rkey)
                if len(text) <= 3900:
                    try:
                        bot_obj.edit_message_text(text, chat_id=cid, message_id=mid, parse_mode="HTML", reply_markup=mk)
                        return
                    except ApiTelegramException as ae:
                        if "message is not modified" in str(ae).lower():
                            return
                send_long_message(bot_obj, cid, text, reply_markup=mk)
                return

            if data.startswith("csv:"):
                _, s_str, e_str = data.split(":", 2)
                bot_obj.answer_callback_query(call.id, "CSV ဖိုင်ထုတ်နေပါသည်...")
                csv_bytes, fname = generate_csv_bytes(s_str, e_str)
                buf = io.BytesIO(csv_bytes)
                buf.name = fname
                bot_obj.send_document(cid, buf, caption=f"📥 Report CSV: <code>{esc(fname)}</code>", parse_mode="HTML")
                return

            if data == "adm_switches":
                bot_obj.answer_callback_query(call.id)
                show_switches_panel(bot_obj, cid, mid)
                return

            if data == "tog_master":
                with db_lock:
                    db["bot_open"] = not db.get("bot_open", True)
                    save_db()
                bot_obj.answer_callback_query(call.id, "Updated!")
                show_switches_panel(bot_obj, cid, mid)
                return

            if data.startswith("tog_bot:"):
                b_str = data.split(":", 1)[1]
                with db_lock:
                    cur = db["bot_states"].get(b_str, True)
                    db["bot_states"][b_str] = not cur
                    save_db()
                bot_obj.answer_callback_query(call.id, f"Bot {b_str} Updated!")
                show_switches_panel(bot_obj, cid, mid)
                return

            if data == "adm_pkgs":
                bot_obj.answer_callback_query(call.id)
                show_packages_panel(bot_obj, cid, mid)
                return

            if data.startswith("tog_pkg:"):
                pk = data.split(":", 1)[1]
                with db_lock:
                    if pk in db["packages"]:
                        db["packages"][pk]["open"] = not db["packages"][pk].get("open", True)
                        save_db()
                bot_obj.answer_callback_query(call.id, "Toggled!")
                show_packages_panel(bot_obj, cid, mid)
                return

            if data.startswith("pkg_adm:"):
                pk = data.split(":", 1)[1]
                bot_obj.answer_callback_query(call.id)
                show_single_pkg_admin(bot_obj, cid, mid, pk)
                return

            if data.startswith("edit_pkg_price:"):
                pk = data.split(":", 1)[1]
                bot_obj.answer_callback_query(call.id)
                admin_states[uid] = {"action": "awaiting_pkg_price", "pkg_key": pk}
                bot_obj.send_message(cid, f"💰 <code>{esc(pk)}</code> အတွက် ဈေးနှုန်းအသစ် ရိုက်ပို့ပါ (ဥပမာ <code>5,000 Ks</code>):", parse_mode="HTML")
                return

            if data.startswith("edit_pkg_link:"):
                pk = data.split(":", 1)[1]
                bot_obj.answer_callback_query(call.id)
                admin_states[uid] = {"action": "awaiting_pkg_link", "pkg_key": pk}
                bot_obj.send_message(cid, f"🔗 <code>{esc(pk)}</code> အတွက် Join Request Channel Link အသစ် ရိုက်ပို့ပါ (ရှင်းလင်းလိုလျှင် <code>clear</code> ဟုရိုက်ပါ):", parse_mode="HTML")
                return

            if data == "edit_special_price":
                bot_obj.answer_callback_query(call.id)
                admin_states[uid] = {"action": "awaiting_special_price"}
                bot_obj.send_message(cid, "💰 1 Movie (အထူးကား) ဈေးနှုန်းအသစ် ရိုက်ပို့ပါ (ဥပမာ <code>2,500 Ks</code>):", parse_mode="HTML")
                return

            if data == "adm_new_upg":
                bot_obj.answer_callback_query(call.id)
                admin_states[uid] = {"action": "awaiting_new_upg"}
                bot_obj.send_message(
                    cid,
                    "⬆️ <b>Upgrade အသစ်ထည့်ရန်</b>\n\n"
                    "<code>FromTier | ToTier | Price</code> ပုံစံဖြင့် ဂဏန်းများ ရိုက်ပို့ပါ:\n"
                    "ဥပမာ: <code>50 | 60 | 2,000 Ks</code>\n"
                    "<i>(Bot မှ ⬆️ Upgrade (50 → 60) ဟု Emoji အလိုအလျောက် တပ်ပေးပါမည်)</i>",
                    parse_mode="HTML",
                )
                return

            if data == "adm_tiers":
                bot_obj.answer_callback_query(call.id)
                show_tiers_panel(bot_obj, cid, mid)
                return

            if data.startswith("set_tier:"):
                tkey = data.split(":", 1)[1]
                bot_obj.answer_callback_query(call.id)
                admin_states[uid] = {"action": "awaiting_tier_group", "tier_key": tkey}
                bot_obj.send_message(
                    cid,
                    f"🏅 <b>Tier {esc(tkey)}M Group ချိတ်ဆက်ရန်</b>\n\n"
                    f"• ထို Group/Channel မှ စာတစ်စောင် <b>Forward</b> ပို့ပါ\n"
                    f"<b>(သို့မဟုတ်)</b>\n"
                    f"• <code>-100xxxxxxxxxx</code> Channel/Group ID ကို တိုက်ရိုက် ရိုက်ပို့ပါ။\n\n"
                    f"<i>(Bot များကို ထို Group/Channel တွင် Admin ခန့်ထားရန် လိုအပ်ပါသည်)</i>",
                    parse_mode="HTML",
                )
                return

            if data.startswith("clr_tier:"):
                tkey = data.split(":", 1)[1]
                with db_lock:
                    if tkey in db["tier_groups"]:
                        db["tier_groups"][tkey]["chat_id"] = None
                        db["tier_groups"][tkey]["title"] = ""
                        save_db()
                bot_obj.answer_callback_query(call.id, "Cleared!")
                show_tiers_panel(bot_obj, cid, mid)
                return

            if data == "adm_pay_cfg":
                bot_obj.answer_callback_query(call.id)
                show_pay_config_panel(bot_obj, cid, mid)
                return

            if data == "add_pay":
                bot_obj.answer_callback_query(call.id)
                admin_states[uid] = {"action": "awaiting_add_pay"}
                bot_obj.send_message(
                    cid,
                    "💳 <b>ငွေလွှဲအကောင့် အသစ်ထည့်ရန်</b>\n\n"
                    "<code>အမျိုးအစား | ဖုန်းနံပါတ် | နာမည်</code> ပုံစံဖြင့် ရိုက်ပို့ပါ:\n"
                    "ဥပမာ: <code>WavePay | 09987654321 | Mg Mg</code>",
                    parse_mode="HTML",
                )
                return

            if data.startswith("del_pay:"):
                idx_p = int(data.split(":", 1)[1])
                with db_lock:
                    pays = db.get("payments", [])
                    if 0 <= idx_p < len(pays):
                        pays.pop(idx_p)
                        save_db()
                bot_obj.answer_callback_query(call.id, "Deleted!")
                show_pay_config_panel(bot_obj, cid, mid)
                return

            if data == "edit_poster":
                bot_obj.answer_callback_query(call.id)
                admin_states[uid] = {"action": "awaiting_poster_link"}
                bot_obj.send_message(cid, "🖼️ Poster Channel Link အသစ် ရိုက်ပို့ပါ:")
                return

            if data == "edit_contacts":
                bot_obj.answer_callback_query(call.id)
                admin_states[uid] = {"action": "awaiting_contacts"}
                bot_obj.send_message(cid, "📩 Admin Contact Username များကို ကော်မာခံ၍ ရိုက်ပို့ပါ:\nဥပမာ: <code>@moon_translate25, @beststoryken</code>", parse_mode="HTML")
                return

            if data == "adm_video":
                bot_obj.answer_callback_query(call.id)
                show_video_panel(bot_obj, cid, mid)
                return

            if data == "vid_upload":
                bot_obj.answer_callback_query(call.id)
                admin_states[uid] = {"action": "awaiting_video"}
                bot_obj.send_message(
                    cid,
                    "🎥 <b>အသုံးပြုနည်း Video တင်ရန်</b>\n\n"
                    "<b>15 MB အောက်</b> Video ဖိုင်ကို ပေးပို့ပါ (Caption ထည့်လိုပါက တစ်ခါတည်း ထည့်ပို့နိုင်ပါသည်)။\n"
                    "<i>(Bot ၃ ကောင်လုံးသို့ အလိုအလျောက် Sync လုပ်ပေးပါမည်)</i>",
                    parse_mode="HTML",
                )
                return

            if data == "vid_test":
                bot_obj.answer_callback_query(call.id)
                send_guide_to_chat(bot_idx, cid, call.from_user)
                return

            if data == "vid_del":
                with db_lock:
                    db["tutorial_video"] = {
                        "backup_chat_id": None,
                        "backup_msg_id": None,
                        "file_ids": {},
                        "caption": "🎥 <b>VIP Movie ဝယ်ယူနည်းနှင့် ပြေစာပို့နည်း လမ်းညွှန်</b>",
                    }
                    save_db()
                bot_obj.answer_callback_query(call.id, "Video ဖျက်ပြီးပါပြီ!")
                show_video_panel(bot_obj, cid, mid)
                return

            if data == "adm_settings":
                bot_obj.answer_callback_query(call.id)
                send_long_message(bot_obj, cid, build_settings_dump())
                return

        except Exception as e:
            logger.exception(f"Callback error ({data}): {e}")
            try:
                bot_obj.answer_callback_query(call.id, f"Error: {str(e)[:100]}", show_alert=True)
            except Exception:
                pass

    # ---------- ADMIN & CUSTOMER MESSAGE HANDLERS ----------
    @bot_obj.message_handler(content_types=["photo", "video", "document", "audio", "voice", "sticker", "text"])
    def on_any_message(msg):
        if msg.chat.type != "private":
            return
        uid = msg.from_user.id
        cid = msg.chat.id
        record_user_profile(msg.from_user)

        # 1. Admin interactive state handling
        if _is_admin(uid) and uid in admin_states:
            handled = handle_admin_state_input(bot_idx, bot_obj, msg)
            if handled:
                return

        # 2. Admin Reply-to-Customer handling
        if _is_admin(uid) and msg.reply_to_message:
            target_uid = extract_target_user_id_from_reply(msg.reply_to_message)
            if target_uid and target_uid != uid:
                forward_admin_reply_to_customer(bot_obj, msg, target_uid)
                return

        # 3. Persistent ReplyKeyboard text triggers
        txt = (msg.text or "").strip()
        if txt == "🏠 မူလမီနူး":
            send_home_menu(bot_idx, cid, user=msg.from_user)
            return
        if txt == "🧾 ပြေစာပို့ရန်":
            cmd_pay(msg)
            return

        if not is_bot_available(bot_idx) and not _is_admin(uid):
            bot_obj.send_message(cid, "⛔ <b>ယခု Bot ကို ခေတ္တပိတ်ထားပါသည်။</b>", parse_mode="HTML")
            return

        # 4. Customer sent Photo/Document directly in chat -> Clear Warning + Mini App button!
        if msg.content_type in ("photo", "document") and not _is_admin(uid):
            warn_text = (
                "⚠️ <b>သတိပေးချက်!</b>\n\n"
                "မန်ဘာအသစ်ဖြစ်စေ၊ <b>သက်တမ်းတိုး / Upgrade</b> ဖြစ်စေ ငွေလွှဲပြေစာကို ဤ Chat ထဲ တိုက်ရိုက်မပို့ပါနှင့်ခင်ဗျာ။\n\n"
                "အောက်ပါ <b>«🧾 ငွေလွှဲပြေစာ ပို့ရန်»</b> ခလုတ်ကို နှိပ်ပြီး Transaction ID နောက်ဆုံး ၆ လုံးနှင့်အတူ ပေးပို့မှသာ Admin မှ စစ်ဆေးပေးနိုင်ပါမည်။"
            )
            mk = types.InlineKeyboardMarkup()
            mk.row(make_webapp_button("🧾 ငွေလွှဲပြေစာ ပို့ရန်", bot_idx, style="success"))
            mk.row(StyledButton("🏠 မူလမီနူး", callback_data="back_home"))
            bot_obj.reply_to(msg, warn_text, parse_mode="HTML", reply_markup=mk)
            return

        # 5. Customer sent general text/media -> Forward to Admins so Admin can reply directly
        if not _is_admin(uid):
            uname = f"@{msg.from_user.username}" if msg.from_user.username else "မရှိ"
            header = (
                f"💬 <b>Customer စာအသစ် ({esc(get_bot_label(bot_idx))})</b>\n"
                f"👤 Name: <b>{esc(user_display_name(msg.from_user))}</b> ({esc(uname)})\n"
                f"🆔 User ID: <code>{uid}</code>\n"
            )
            for aid in ADMIN_IDS:
                try:
                    if msg.content_type == "text":
                        bot_obj.send_message(aid, f"{header}\n📝 စာ: {esc(msg.text)}\n\n<i>(Reply ထောက်၍ ပြန်ဖြေနိုင်သည်)</i>", parse_mode="HTML")
                    else:
                        bot_obj.send_message(aid, f"{header}<i>(အောက်ပါမီဒီယာကို Reply ထောက်၍ ပြန်ဖြေနိုင်သည် — User ID: <code>{uid}</code>)</i>", parse_mode="HTML")
                        bot_obj.copy_message(aid, cid, msg.message_id)
                except Exception as e:
                    logger.warning(f"Forward customer msg to admin {aid} failed: {e}")

            bot_obj.send_message(
                cid,
                "✅ သင့်စာကို Admin ထံ ပေးပို့ပြီးပါပြီ။ မကြာမီ ပြန်လည်ဖြေကြားပေးပါမည်။",
                reply_markup=build_persistent_reply_keyboard(bot_idx),
            )

# ============================================================
# 15. HELPER FUNCTIONS FOR ADMIN PANELS & INPUT STATES
# ============================================================
def send_guide_to_chat(bot_idx, chat_id, user=None):
    bot_obj = bots[bot_idx]
    with db_lock:
        tv = dict(db.get("tutorial_video", {}))
        contacts = " | ".join(db.get("contacts") or [])
    fid = (tv.get("file_ids") or {}).get(str(bot_idx))
    mk = types.InlineKeyboardMarkup()
    mk.row(make_webapp_button("🧾 ငွေလွှဲပြေစာ ပို့ရန်", bot_idx, style="success"))
    mk.row(StyledButton("🏠 မူလမီနူး", callback_data="back_home"))

    guide_text = (
        f"🎥 <b>ဝယ်ယူနည်း & အကူအညီ</b>\n"
        f"━━━━━━━━━━━━━━\n"
        f"1️⃣ <b>VIP ဝင်မယ်</b> (သို့) <b>သက်တမ်းတိုး / Upgrade</b> မှ Package ရွေးပါ။\n"
        f"2️⃣ ဖော်ပြထားသော KPay/WavePay သို့ ငွေလွှဲပါ။\n"
        f"3️⃣ Channel Link ရှိပါက Join Request ပို့ထားပါ။\n"
        f"4️⃣ <b>«🧾 ငွေလွှဲပြေစာ ပို့ရန်»</b> ခလုတ်မှတစ်ဆင့် ပြေစာပုံ + TxID နောက်ဆုံး ၆ လုံးကို တင်ပါ။\n\n"
        f"⚠️ Chat ထဲ ပုံတိုက်ရိုက်မပို့ပါနှင့်။\n"
        f"📩 အကူအညီလိုပါက: {esc(contacts)}"
    )

    if fid:
        try:
            bot_obj.send_video(chat_id, fid, caption=tv.get("caption") or "🎥 ဝယ်ယူနည်း လမ်းညွှန်", parse_mode="HTML")
        except Exception as e:
            logger.warning(f"Send guide video failed (Bot {bot_idx}): {e}")

    bot_obj.send_message(chat_id, guide_text, parse_mode="HTML", reply_markup=mk)

def show_switches_panel(bot_obj, cid, mid):
    with db_lock:
        m_open = db.get("bot_open", True)
        bst = dict(db.get("bot_states", {}))
    mk = types.InlineKeyboardMarkup()
    mk.row(StyledButton(
        f"Master Switch: {'🟢 ဖွင့်ထား' if m_open else '🔴 ပိတ်ထား'}",
        style="success" if m_open else "danger",
        callback_data="tog_master",
    ))
    for i in sorted(bots.keys()):
        st = bst.get(str(i), True)
        mk.row(StyledButton(
            f"{get_bot_label(i)}: {'🟢 ဖွင့်' if st else '🔴 ပိတ်'}",
            style="success" if st else "danger",
            callback_data=f"tog_bot:{i}",
        ))
    mk.row(StyledButton("⬅️ Admin Panel", callback_data="adm_home"))
    bot_obj.edit_message_text("🔌 <b>Bot အဖွင့် / အပိတ် ထိန်းချုပ်ခန်း</b>", chat_id=cid, message_id=mid, parse_mode="HTML", reply_markup=mk)

def show_packages_panel(bot_obj, cid, mid):
    regs = get_regular_packages(only_open=False)
    upgs = get_upgrade_packages(only_open=False)
    with db_lock:
        sp = db.get("special_price", "2,000 Ks")

    mk = types.InlineKeyboardMarkup()
    mk.row(StyledButton(f"⭐ Special (1 Movie အထူး): {sp}", style="primary", callback_data="edit_special_price"))
    for p in regs:
        st = "🟢" if p.get("open", True) else "🔴"
        mk.row(
            StyledButton(f"{st} {p['name']} ({p['price']})", callback_data=f"pkg_adm:{p['key']}"),
            StyledButton("ဖွင့်/ပိတ်", style="success" if p.get("open", True) else "danger", callback_data=f"tog_pkg:{p['key']}"),
        )
    for u in upgs:
        st = "🟢" if u.get("open", True) else "🔴"
        mk.row(
            StyledButton(f"{st} {u['name']} ({u['price']})", callback_data=f"pkg_adm:{u['key']}"),
            StyledButton("ဖွင့်/ပိတ်", style="success" if u.get("open", True) else "danger", callback_data=f"tog_pkg:{u['key']}"),
        )
    mk.row(StyledButton("⬆️ Upgrade အသစ်ထည့်ရန်", style="success", callback_data="adm_new_upg"))
    mk.row(StyledButton("⬅️ Admin Panel", callback_data="adm_home"))
    bot_obj.edit_message_text("📦 <b>Package & Upgrade စီမံခန်း</b>\n\nPackage နာမည်ကိုနှိပ်၍ ဈေးနှုန်း/Link ပြင်နိုင်သည်:", chat_id=cid, message_id=mid, parse_mode="HTML", reply_markup=mk)

def show_single_pkg_admin(bot_obj, cid, mid, pk):
    with db_lock:
        p = db["packages"].get(pk)
    if not p:
        return
    txt = (
        f"📦 <b>{esc(p['name'])}</b> (<code>{esc(pk)}</code>)\n"
        f"• Status: {'🟢 ဖွင့်ထား' if p.get('open', True) else '🔴 ပိတ်ထား'}\n"
        f"• Price: <b>{esc(p.get('price'))}</b>\n"
        f"• Channel Link: {esc(p.get('link') or 'မထည့်ရသေး')}"
    )
    mk = types.InlineKeyboardMarkup()
    mk.row(
        StyledButton("💰 ဈေးနှုန်းပြင်မည်", style="primary", callback_data=f"edit_pkg_price:{pk}"),
        StyledButton("🔗 Channel Link ပြင်မည်", style="primary", callback_data=f"edit_pkg_link:{pk}"),
    )
    mk.row(StyledButton("🔄 ဖွင့်/ပိတ် ပြောင်းမည်", style="success" if p.get("open", True) else "danger", callback_data=f"tog_pkg:{pk}"))
    mk.row(StyledButton("⬅️ Packages စာရင်း", callback_data="adm_pkgs"))
    bot_obj.edit_message_text(txt, chat_id=cid, message_id=mid, parse_mode="HTML", reply_markup=mk, disable_web_page_preview=True)

def show_tiers_panel(bot_obj, cid, mid):
    with db_lock:
        tiers = dict(db.get("tier_groups", {}))
    lines = []
    mk = types.InlineKeyboardMarkup()
    for tk in sorted(tiers.keys(), key=lambda x: int(x) if str(x).isdigit() else 999):
        t = tiers[tk]
        linked = f"✅ {esc(t.get('title'))} (<code>{t.get('chat_id')}</code>)" if t.get("chat_id") else "❌ မချိတ်ရသေး"
        lines.append(f"• <b>{esc(t.get('slot'))} ({tk}M - {fmt_ks(t.get('value'))})</b>: {linked}")
        row = [StyledButton(f"🔗 {t.get('slot')} ({tk}M) သတ်မှတ်", style="primary", callback_data=f"set_tier:{tk}")]
        if t.get("chat_id"):
            row.append(StyledButton("🗑️ ဖြုတ်", style="danger", callback_data=f"clr_tier:{tk}"))
        mk.row(*row)
    mk.row(StyledButton("⬅️ Admin Panel", callback_data="adm_home"))
    txt = "🏅 <b>Member ဟောင်း Tier Group သတ်မှတ်ရန်</b>\n\n" + "\n".join(lines)
    bot_obj.edit_message_text(txt, chat_id=cid, message_id=mid, parse_mode="HTML", reply_markup=mk)

def show_pay_config_panel(bot_obj, cid, mid):
    with db_lock:
        pays = list(db.get("payments", []))
        plink = db.get("poster_link", "")
        contacts = ", ".join(db.get("contacts") or [])
    lines = []
    mk = types.InlineKeyboardMarkup()
    for i, p in enumerate(pays):
        lines.append(f"{i+1}. <b>{esc(p.get('type'))}</b>: <code>{esc(p.get('number'))}</code> ({esc(p.get('name'))})")
        mk.row(StyledButton(f"🗑️ ဖျက်: {p.get('type')} ({p.get('number')})", style="danger", callback_data=f"del_pay:{i}"))
    mk.row(StyledButton("➕ ငွေလွှဲအကောင့် ထည့်မည်", style="success", callback_data="add_pay"))
    mk.row(
        StyledButton("🖼️ Poster Link ပြင်", style="primary", callback_data="edit_poster"),
        StyledButton("📩 Contact ပြင်", style="primary", callback_data="edit_contacts"),
    )
    mk.row(StyledButton("⬅️ Admin Panel", callback_data="adm_home"))
    txt = (
        f"💳 <b>ငွေလွှဲအကောင့် & Link စီမံခန်း</b>\n\n"
        f"{chr(10).join(lines) or 'မရှိသေး'}\n\n"
        f"🖼️ Poster Link: {esc(plink)}\n"
        f"📩 Contacts: {esc(contacts)}"
    )
    bot_obj.edit_message_text(txt, chat_id=cid, message_id=mid, parse_mode="HTML", reply_markup=mk, disable_web_page_preview=True)

def show_video_panel(bot_obj, cid, mid):
    with db_lock:
        tv = dict(db.get("tutorial_video", {}))
    fids = tv.get("file_ids") or {}
    synced = ", ".join([f"Bot {k}: {'✅' if fids.get(str(k)) else '❌'}" for k in sorted(bots.keys())])
    txt = (
        f"🎥 <b>အသုံးပြုနည်း Video စီမံခန်း</b>\n"
        f"━━━━━━━━━━━━━━\n"
        f"• Backup Msg ID: <code>{tv.get('backup_msg_id') or 'မရှိ'}</code>\n"
        f"• Sync Status: {synced}\n"
        f"• Caption: {esc(tv.get('caption', ''))}"
    )
    mk = types.InlineKeyboardMarkup()
    mk.row(StyledButton("📤 Video အသစ်တင်မည် (<15MB)", style="success", callback_data="vid_upload"))
    mk.row(
        StyledButton("▶️ စမ်းကြည့်မည်", style="primary", callback_data="vid_test"),
        StyledButton("🗑️ Video ဖျက်မည်", style="danger", callback_data="vid_del"),
    )
    mk.row(StyledButton("⬅️ Admin Panel", callback_data="adm_home"))
    bot_obj.edit_message_text(txt, chat_id=cid, message_id=mid, parse_mode="HTML", reply_markup=mk)

def build_settings_dump():
    with db_lock:
        snapshot = json.loads(json.dumps(db))
    pays = "\n".join([f"  - {p.get('type')}: {p.get('number')} ({p.get('name')})" for p in snapshot.get("payments", [])])
    pkgs = "\n".join([f"  - [{ 'ON' if p.get('open') else 'OFF' }] {k}: {p.get('name')} | {p.get('price')} | {p.get('link') or '-'}" for k, p in snapshot.get("packages", {}).items()])
    tiers = "\n".join([f"  - {t.get('slot')} ({k}M, {fmt_ks(t.get('value'))}): {t.get('title') or '-'} ({t.get('chat_id') or '-'})" for k, t in snapshot.get("tier_groups", {}).items()])
    return (
        f"🛠️ <b>System Settings</b>\n"
        f"━━━━━━━━━━━━━━\n"
        f"• Master Open: {snapshot.get('bot_open')}\n"
        f"• Bot States: {snapshot.get('bot_states')}\n"
        f"• BASE_URL: {esc(BASE_URL or 'Not Set')}\n"
        f"• DB_CHANNEL_ID: <code>{DB_CHANNEL_ID}</code>\n"
        f"• SLIP_ARCHIVE_CHANNEL_ID: <code>{SLIP_ARCHIVE_CHANNEL_ID}</code>\n"
        f"• Special Price: {esc(snapshot.get('special_price'))}\n"
        f"• Poster Link: {esc(snapshot.get('poster_link'))}\n"
        f"• Contacts: {esc(', '.join(snapshot.get('contacts', [])))}\n\n"
        f"💳 <b>Payments:</b>\n{esc(pays)}\n\n"
        f"🏅 <b>Tier Groups:</b>\n{esc(tiers)}\n\n"
        f"📦 <b>Packages & Upgrades:</b>\n{esc(pkgs)}"
    )

def process_add_expense_text(bot_obj, cid, admin_id, raw_text):
    parts = [p.strip() for p in raw_text.split("|", 1)]
    amt = parse_price_int(parts[0])
    reason = parts[1] if len(parts) > 1 and parts[1] else "General Expense"
    if amt <= 0:
        bot_obj.send_message(cid, "❌ ငွေပမာဏ မှန်ကန်စွာ ထည့်ပါ။ (ဥပမာ: <code>15000 | FB Boost</code>)", parse_mode="HTML")
        return False
    with db_lock:
        seq = db.get("next_expense_seq", 101)
        db["next_expense_seq"] = seq + 1
        eid = f"EXP-{seq}"
        db["expenses"].append({
            "expense_id": eid,
            "amount": amt,
            "reason": reason,
            "admin_id": admin_id,
            "created_at": fmt_mmt(),
        })
        save_db()
    bot_obj.send_message(cid, f"💸 အထွက်စာရင်း <code>{esc(eid)}</code> (<b>{fmt_ks(amt)}</b> — {esc(reason)}) ထည့်သွင်းပြီးပါပြီ။", parse_mode="HTML")
    return True

def handle_admin_state_input(bot_idx, bot_obj, msg):
    uid = msg.from_user.id
    cid = msg.chat.id
    st = admin_states.get(uid)
    if not st:
        return False

    # Allow slash commands to break out naturally except /cancel already handled
    if msg.content_type == "text" and msg.text.startswith("/"):
        admin_states.pop(uid, None)
        return False

    act = st.get("action")
    txt = (msg.text or "").strip()

    if act == "awaiting_edit_approve":
        amt = parse_price_int(txt)
        if amt <= 0:
            bot_obj.send_message(cid, "❌ ငွေပမာဏ မှန်ကန်စွာ ဂဏန်းရိုက်ပို့ပါ:")
            return True
        oid = st["order_id"]
        admin_states.pop(uid, None)
        _, res = approve_order_action(oid, uid, override_amount=amt)
        bot_obj.send_message(cid, f"✅ Order <code>{esc(oid)}</code> ကို <b>{fmt_ks(amt)}</b> ဖြင့် {esc(res)}", parse_mode="HTML")
        return True

    if act == "awaiting_find":
        admin_states.pop(uid, None)
        send_long_message(bot_obj, cid, build_find_customer_text(txt))
        return True

    if act == "awaiting_report_range":
        parts = txt.split()
        if len(parts) != 2 or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", parts[0]) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", parts[1]):
            bot_obj.send_message(cid, "❌ ပုံစံမှားနေပါသည်။ <code>2026-12-01 2026-12-08</code> ပုံစံဖြင့် ရိုက်ပို့ပါ:", parse_mode="HTML")
            return True
        admin_states.pop(uid, None)
        r_txt, r_mk = build_report_text_and_markup("custom", parts[0], parts[1])
        send_long_message(bot_obj, cid, r_txt, reply_markup=r_mk)
        return True

    if act == "awaiting_addexp":
        if process_add_expense_text(bot_obj, cid, uid, txt):
            admin_states.pop(uid, None)
        return True

    if act == "awaiting_addsale":
        if msg.content_type != "photo":
            bot_obj.send_message(cid, "❌ ပြေစာ<b>ပုံ</b> နှင့်အတူ Caption တွင် <code>ငွေပမာဏ | Package | Customerနာမည် | UserID | TxID</code> ထည့်၍ ပေးပို့ပါ:", parse_mode="HTML")
            return True
        cap = (msg.caption or "").strip()
        parts = [p.strip() for p in cap.split("|")]
        if len(parts) < 3:
            bot_obj.send_message(cid, "❌ Caption ပုံစံမပြည့်စုံပါ။\n<code>ငွေပမာဏ | Package | Customerနာမည် | UserID(မထည့်လည်းရ) | TxID6လုံး(မထည့်လည်းရ)</code>", parse_mode="HTML")
            return True
        amt = parse_price_int(parts[0])
        pkg_name = parts[1]
        cust_name = parts[2]
        cust_uid = int(parts[3]) if len(parts) > 3 and parts[3].lstrip("-").isdigit() else 0
        tx_id = parts[4].strip() if len(parts) > 4 and re.fullmatch(r"\d{6}", parts[4].strip()) else ""
        if amt <= 0:
            bot_obj.send_message(cid, "❌ ငွေပမာဏ မှားယွင်းနေပါသည်။")
            return True

        finfo = bot_obj.get_file(msg.photo[-1].file_id)
        img_bytes = bot_obj.download_file(finfo.file_path)
        img_hash = hashlib.sha256(img_bytes).hexdigest()

        with order_lock:
            with db_lock:
                if img_hash in db["used_slips"]:
                    bot_obj.send_message(cid, f"⚠️ ဤပြေစာပုံကို အသုံးပြုပြီးသားဖြစ်နေပါသည် (Order: <code>{esc(db['used_slips'][img_hash])}</code>)", parse_mode="HTML")
                    return True
                if tx_id and tx_id in db["used_tx_ids"]:
                    bot_obj.send_message(cid, f"⚠️ ဤ TxID (<code>{esc(tx_id)}</code>) ကို အသုံးပြုပြီးသားဖြစ်နေပါသည် (Order: <code>{esc(db['used_tx_ids'][tx_id])}</code>)", parse_mode="HTML")
                    return True

                seq = db.get("next_order_seq", 1001)
                db["next_order_seq"] = seq + 1
                oid = f"EXT-{seq}"
                cat = classify_package_key("", pkg_name)
                pkg_key_guess = "1" if cat == "single" else ("upg_ext" if cat == "upgrade" else "ext_full")
                order = {
                    "order_id": oid,
                    "bot_idx": bot_idx,
                    "source": "External/Admin",
                    "user_id": cust_uid,
                    "user_name": cust_name,
                    "username": "",
                    "package_key": pkg_key_guess,
                    "package_name": pkg_name,
                    "qty": 1,
                    "amount": amt,
                    "tx_id": tx_id or "EXT",
                    "note": f"Added by Admin {uid}",
                    "slip_hash": img_hash,
                    "status": "approved",
                    "created_at": fmt_mmt(),
                    "approved_at": fmt_mmt(),
                    "approved_by": uid,
                    "notify_messages": [],
                }
                db["used_slips"][img_hash] = oid
                if tx_id:
                    db["used_tx_ids"][tx_id] = oid
                db["orders"].append(order)
                save_db()

        if SLIP_ARCHIVE_CHANNEL_ID:
            try:
                pbot = get_primary_bot()
                buf = io.BytesIO(img_bytes)
                buf.name = f"{oid}.jpg"
                sent = pbot.send_photo(SLIP_ARCHIVE_CHANNEL_ID, buf, caption=build_order_admin_caption(order), parse_mode="HTML")
                with db_lock:
                    order["archive_msg_id"] = sent.message_id
                    order["archive_file_id"] = sent.photo[-1].file_id
                    save_db()
            except Exception as e:
                logger.warning(f"Archive external slip failed: {e}")

        if cust_uid:
            refresh_waiting_join_requests(cust_uid)

        admin_states.pop(uid, None)
        bot_obj.send_message(
            cid,
            f"✅ External Sale <code>{esc(oid)}</code> (<b>{fmt_ks(amt)}</b> | {esc(cust_name)}) ထည့်သွင်းပြီးပါပြီ။",
            parse_mode="HTML",
        )
        return True

    if act == "awaiting_pkg_price":
        pk = st["pkg_key"]
        with db_lock:
            if pk in db["packages"]:
                db["packages"][pk]["price"] = txt
                save_db()
        admin_states.pop(uid, None)
        bot_obj.send_message(cid, f"✅ <code>{esc(pk)}</code> ဈေးနှုန်းကို <b>{esc(txt)}</b> သို့ ပြောင်းလဲပြီးပါပြီ။", parse_mode="HTML")
        return True

    if act == "awaiting_pkg_link":
        pk = st["pkg_key"]
        val = "" if txt.lower() == "clear" else txt
        with db_lock:
            if pk in db["packages"]:
                db["packages"][pk]["link"] = val
                save_db()
        admin_states.pop(uid, None)
        bot_obj.send_message(cid, f"✅ <code>{esc(pk)}</code> Link ကို ပြင်ဆင်ပြီးပါပြီ။", parse_mode="HTML")
        return True

    if act == "awaiting_special_price":
        with db_lock:
            db["special_price"] = txt
            save_db()
        admin_states.pop(uid, None)
        bot_obj.send_message(cid, f"✅ 1 Movie (အထူးကား) ဈေးနှုန်းကို <b>{esc(txt)}</b> သို့ ပြောင်းလဲပြီးပါပြီ။", parse_mode="HTML")
        return True

    if act == "awaiting_new_upg":
        parts = [p.strip() for p in txt.split("|")]
        if len(parts) < 3 or not parts[0].isdigit() or not parts[1].isdigit():
            bot_obj.send_message(cid, "❌ ပုံစံမှားနေပါသည်။ ဥပမာ: <code>50 | 60 | 2,000 Ks</code>", parse_mode="HTML")
            return True
        f_tier, t_tier = int(parts[0]), int(parts[1])
        price_val = parse_price_int(parts[2])
        price_str = f"{fmt_num(price_val)} Ks" if price_val > 0 else parts[2]
        pk = f"upg_{f_tier}_{t_tier}"
        pname = f"⬆️ Upgrade ({f_tier} → {t_tier})"
        with db_lock:
            db["packages"][pk] = {
                "key": pk,
                "name": pname,
                "price": price_str,
                "link": "",
                "open": True,
                "is_upgrade": True,
                "from_tier": f_tier,
                "to_tier": t_tier,
            }
            save_db()
        admin_states.pop(uid, None)
        bot_obj.send_message(cid, f"✅ <b>{esc(pname)}</b> ({esc(price_str)}) ကို ထည့်သွင်းဖွင့်လှစ်ပြီးပါပြီ။", parse_mode="HTML")
        return True

    if act == "awaiting_tier_group":
        tkey = st["tier_key"]
        target_chat_id = None
        target_title = ""
        if getattr(msg, "forward_from_chat", None):
            target_chat_id = msg.forward_from_chat.id
            target_title = msg.forward_from_chat.title or str(target_chat_id)
        elif getattr(msg, "forward_origin", None):
            fo = msg.forward_origin
            ch = getattr(fo, "chat", None) or getattr(fo, "sender_chat", None)
            if ch:
                target_chat_id = ch.id
                target_title = ch.title or str(ch.id)
        elif txt.lstrip("-").isdigit():
            target_chat_id = int(txt)

        if not target_chat_id:
            bot_obj.send_message(cid, "❌ Group/Channel မှ Forward ပို့ပါ (သို့) <code>-100xxxxxxxxxx</code> ID ရိုက်ထည့်ပါ။", parse_mode="HTML")
            return True

        try:
            chat_info = bot_obj.get_chat(target_chat_id)
            target_title = chat_info.title or target_title or str(target_chat_id)
        except Exception as e:
            bot_obj.send_message(cid, f"⚠️ ထို Chat ID (<code>{target_chat_id}</code>) ကို Bot မှ မဖတ်နိုင်ပါ ({esc(e)})။ Bot ကို ထို Group/Channel တွင် Admin ခန့်ထားပါ။", parse_mode="HTML")
            return True

        with db_lock:
            db["tier_groups"][tkey]["chat_id"] = target_chat_id
            db["tier_groups"][tkey]["title"] = target_title
            save_db()
        admin_states.pop(uid, None)
        bot_obj.send_message(cid, f"✅ Tier {esc(tkey)}M ကို <b>{esc(target_title)}</b> (<code>{target_chat_id}</code>) နှင့် ချိတ်ဆက်ပြီးပါပြီ။", parse_mode="HTML")
        return True

    if act == "awaiting_add_pay":
        parts = [p.strip() for p in txt.split("|")]
        if len(parts) < 3:
            bot_obj.send_message(cid, "❌ <code>အမျိုးအစား | ဖုန်းနံပါတ် | နာမည်</code> ပုံစံဖြင့် ရိုက်ပို့ပါ:", parse_mode="HTML")
            return True
        with db_lock:
            db["payments"].append({"type": parts[0], "number": parts[1], "name": parts[2]})
            save_db()
        admin_states.pop(uid, None)
        bot_obj.send_message(cid, f"✅ <b>{esc(parts[0])}</b> ({esc(parts[1])}) ထည့်သွင်းပြီးပါပြီ။", parse_mode="HTML")
        return True

    if act == "awaiting_poster_link":
        with db_lock:
            db["poster_link"] = txt
            save_db()
        admin_states.pop(uid, None)
        bot_obj.send_message(cid, f"✅ Poster Link ကို {esc(txt)} သို့ ပြောင်းလဲပြီးပါပြီ။", parse_mode="HTML")
        return True

    if act == "awaiting_contacts":
        contacts = [c.strip() for c in txt.split(",") if c.strip()]
        with db_lock:
            db["contacts"] = contacts
            save_db()
        admin_states.pop(uid, None)
        bot_obj.send_message(cid, f"✅ Contacts ကို {esc(', '.join(contacts))} သို့ ပြောင်းလဲပြီးပါပြီ။", parse_mode="HTML")
        return True

    if act == "awaiting_video":
        if msg.content_type != "video":
            bot_obj.send_message(cid, "❌ 15 MB အောက် <b>Video ဖိုင်</b> ကိုသာ ပေးပို့ပါ။", parse_mode="HTML")
            return True
        cap = msg.caption or "🎥 <b>VIP Movie ဝယ်ယူနည်းနှင့် ပြေစာပို့နည်း လမ်းညွှန်</b>"
        bot_obj.send_message(cid, "⏳ Video ကို DB Channel တွင် Backup သိမ်းပြီး Bot ၃ ကောင်လုံးသို့ Sync လုပ်နေပါသည်...")
        try:
            sync_tutorial_video_across_bots(bot_idx, msg.video.file_id, cap)
            admin_states.pop(uid, None)
            bot_obj.send_message(cid, "✅ အသုံးပြုနည်း Video ကို Bot အားလုံးသို့ Sync လုပ်ပြီးပါပြီ။")
        except Exception as e:
            bot_obj.send_message(cid, f"❌ Video Sync မအောင်မြင်ပါ: {esc(e)}", parse_mode="HTML")
        return True

    return False

# ============================================================
# 16. TELEGRAM INITDATA HMAC-SHA256 VERIFICATION
# ============================================================
def verify_telegram_init_data(init_data_raw, preferred_bot_idx=1):
    if not init_data_raw:
        return None, None
    try:
        parsed = dict(urllib.parse.parse_qsl(init_data_raw, keep_blank_values=True))
    except Exception:
        return None, None

    received_hash = parsed.pop("hash", None)
    if not received_hash:
        return None, None

    # Optional freshness check (24 hours)
    auth_date = parsed.get("auth_date")
    if auth_date and auth_date.isdigit():
        if abs(time.time() - int(auth_date)) > 86400:
            return None, None

    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))

    check_order = [preferred_bot_idx] + [i for i in sorted(BOT_TOKENS.keys()) if i != preferred_bot_idx]
    for b_idx in check_order:
        token = BOT_TOKENS.get(b_idx)
        if not token:
            continue
        secret_key = hmac.new(b"WebAppData", token.encode("utf-8"), hashlib.sha256).digest()
        calc_hash = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()
        if hmac.compare_digest(calc_hash, received_hash):
            user_json = parsed.get("user")
            if not user_json:
                return None, None
            user_obj = json.loads(user_json)
            return user_obj, b_idx
    return None, None

# ============================================================
# 17. FLASK WEB SERVER & MINI APP API ROUTES
# ============================================================
app = Flask(__name__)

@app.route("/", methods=["GET"])
def route_index():
    return jsonify({
        "status": "ok",
        "service": "3-in-1 VIP Movie Multi-Bot",
        "mmt_time": fmt_mmt(),
        "active_bots": sorted(bots.keys()),
    })

@app.route("/health", methods=["GET"])
def route_health():
    return jsonify({"status": "healthy", "mmt": fmt_mmt(), "bots": len(bots)}), 200

@app.route("/miniapp/upload", methods=["GET"])
def route_miniapp_upload():
    html_path = os.path.join(BASE_DIR, "upload.html")
    if not os.path.exists(html_path):
        return "upload.html not found", 404
    resp = make_response(send_file(html_path))
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return resp

@app.route("/api/upload-config", methods=["GET"])
def route_upload_config():
    bot_idx = request.args.get("bot", "1")
    b_int = int(bot_idx) if bot_idx.isdigit() else 1

    with db_lock:
        payments = list(db.get("payments", []))
        special_price_str = db.get("special_price", "2,000 Ks")
        special_price_int = parse_price_int(special_price_str)
        contacts = list(db.get("contacts", []))
        bot_open = is_bot_available(b_int)

        vip_packages = []
        for p in get_regular_packages(only_open=True):
            p_int = parse_price_int(p.get("price"))
            vip_packages.append({
                "key": p["key"],
                "name": p["name"],
                "price": p["price"],
                "price_int": p_int,
                "allow_qty": p["key"] == "1",
                "require_note": p["key"] == "1",
            })
            if p["key"] == "1":
                vip_packages.append({
                    "key": "special",
                    "name": "1 Movie (အထူးကား)",
                    "price": special_price_str,
                    "price_int": special_price_int,
                    "allow_qty": True,
                    "require_note": True,
                })

        upgrade_packages = []
        for u in get_upgrade_packages(only_open=True):
            upgrade_packages.append({
                "key": u["key"],
                "name": u["name"],
                "price": u["price"],
                "price_int": parse_price_int(u.get("price")),
                "allow_qty": False,
                "require_note": False,
            })

    return jsonify({
        "ok": True,
        "bot_open": bot_open,
        "payments": payments,
        "vip_packages": vip_packages,
        "upgrade_packages": upgrade_packages,
        "contacts": contacts,
    })

@app.route("/api/upload-slip", methods=["POST"])
def route_upload_slip():
    init_data = request.form.get("initData", "")
    bot_raw = request.form.get("bot", "1")
    pref_bot_idx = int(bot_raw) if str(bot_raw).isdigit() else get_primary_bot_idx()

    tg_user, verified_bot_idx = verify_telegram_init_data(init_data, preferred_bot_idx=pref_bot_idx)
    if not tg_user:
        return jsonify({"ok": False, "error": "Telegram security verification (initData) မအောင်မြင်ပါ။ Bot ထဲမှ ခလုတ်ကို နှိပ်၍ ပြန်ဖွင့်ပေးပါ။"}), 403

    uid = int(tg_user["id"])
    bot_idx = verified_bot_idx or pref_bot_idx
    if not is_bot_available(bot_idx) and uid not in ADMIN_ID_SET:
        return jsonify({"ok": False, "error": "ယခု Bot ကို ခေတ္တပိတ်ထားပါသည်။"}), 403

    pkg_key = (request.form.get("package") or "").strip()
    tx_id = (request.form.get("tx_id") or "").strip()
    note = (request.form.get("note") or "").strip()
    qty_raw = (request.form.get("qty") or "1").strip()
    slip_file = request.files.get("slip")

    if not re.fullmatch(r"\d{6}", tx_id):
        return jsonify({"ok": False, "error": "Transaction ID နောက်ဆုံး ဂဏန်း ၆ လုံးကို မှန်ကန်စွာ ထည့်သွင်းပါ။"}), 400

    if not slip_file:
        return jsonify({"ok": False, "error": "ငွေလွှဲပြေစာပုံကို ရွေးချယ်တင်ပေးပါ။"}), 400

    img_bytes = slip_file.read()
    if not img_bytes:
        return jsonify({"ok": False, "error": "ပြေစာပုံ ဖိုင်ပျက်နေပါသည်။"}), 400
    if len(img_bytes) > 15 * 1024 * 1024:
        return jsonify({"ok": False, "error": "ပုံဖိုင်အရွယ်အစား 15 MB ထက် မကျော်ရပါ။"}), 400

    with db_lock:
        if pkg_key == "special":
            base_pkg = db["packages"].get("1")
            if not base_pkg or not base_pkg.get("open", True):
                return jsonify({"ok": False, "error": "ရွေးချယ်ထားသော Package ကို ပိတ်ထားပါသည်။"}), 400
            pkg_name = "1 Movie (အထူးကား)"
            unit_price = parse_price_int(db.get("special_price", "2,000 Ks"))
            allow_qty = True
            require_note = True
        else:
            pkg = db["packages"].get(pkg_key)
            if not pkg or not pkg.get("open", True):
                return jsonify({"ok": False, "error": "ရွေးချယ်ထားသော Package မရှိပါ (သို့) ပိတ်ထားပါသည်။"}), 400
            pkg_name = pkg["name"]
            unit_price = parse_price_int(pkg.get("price"))
            allow_qty = (pkg_key == "1")
            require_note = (pkg_key == "1")

    qty = int(qty_raw) if qty_raw.isdigit() else 1
    if allow_qty:
        if qty < 1 or qty > 20:
            return jsonify({"ok": False, "error": "ဇာတ်ကားအရေအတွက် 1 မှ 20 အတွင်းသာ ရွေးချယ်နိုင်ပါသည်။"}), 400
    else:
        qty = 1

    if require_note and not note:
        return jsonify({"ok": False, "error": "1 Movie / အထူးကား ဝယ်ယူရာတွင် ဝယ်လိုသော ဇာတ်ကားနာမည် (Note) ကို မဖြစ်မနေ ဖြည့်ပေးပါ။"}), 400

    total_amount = unit_price * qty
    img_hash = hashlib.sha256(img_bytes).hexdigest()

    first_name = tg_user.get("first_name", "")
    last_name = tg_user.get("last_name", "")
    username = tg_user.get("username", "")
    full_name = f"{first_name} {last_name}".strip() or (f"@{username}" if username else str(uid))

    with order_lock:
        with db_lock:
            if img_hash in db["used_slips"]:
                return jsonify({"ok": False, "error": "ဤပြေစာပုံကို အသုံးပြုပြီးသား ဖြစ်နေပါသည်။ ပြေစာအသစ်ဖြင့်သာ တင်ပေးပါ။"}), 409
            if tx_id in db["used_tx_ids"]:
                return jsonify({"ok": False, "error": f"ဤ Transaction ID ({tx_id}) ကို အသုံးပြုပြီးသား ဖြစ်နေပါသည်။"}), 409

            seq = db.get("next_order_seq", 1001)
            db["next_order_seq"] = seq + 1
            oid = f"ORD-{seq}"

            order = {
                "order_id": oid,
                "bot_idx": bot_idx,
                "source": get_bot_label(bot_idx),
                "user_id": uid,
                "user_name": full_name,
                "username": username,
                "package_key": pkg_key,
                "package_name": pkg_name,
                "qty": qty,
                "amount": total_amount,
                "tx_id": tx_id,
                "note": note,
                "slip_hash": img_hash,
                "status": "pending",
                "created_at": fmt_mmt(),
                "notify_messages": [],
            }
            db["used_slips"][img_hash] = oid
            db["used_tx_ids"][tx_id] = oid
            u_rec = db["users"].setdefault(str(uid), {})
            u_rec.update({"id": uid, "first_name": first_name, "last_name": last_name, "username": username, "last_seen": fmt_mmt()})
            db["orders"].append(order)
            save_db()

    # Dispatch notifications in background so Mini App returns fast
    def _notify_worker():
        try:
            dispatch_order_notifications(order, img_bytes, preferred_bot_idx=bot_idx)
            b_obj = bots.get(bot_idx, get_primary_bot())
            b_obj.send_message(
                uid,
                f"⏳ <b>ပြေစာလက်ခံရရှိပါသည်!</b>\n"
                f"━━━━━━━━━━━━━━\n"
                f"🆔 Order ID: <code>{esc(oid)}</code>\n"
                f"📦 Package: <b>{esc(pkg_name)}</b> (x{qty})\n"
                f"💰 ပမာဏ: <b>{fmt_ks(total_amount)}</b>\n"
                f"🔢 TxID: <code>{esc(tx_id)}</code>\n\n"
                f"Admin မှ စစ်ဆေးအတည်ပြုပြီးသည်နှင့် အကြောင်းကြားပေးပါမည်။",
                parse_mode="HTML",
            )
        except Exception as e:
            logger.warning(f"Post-upload notify error: {e}")

    threading.Thread(target=_notify_worker, daemon=True).start()

    return jsonify({
        "ok": True,
        "order_id": oid,
        "package_name": pkg_name,
        "qty": qty,
        "amount": total_amount,
        "tx_id": tx_id,
        "status": "pending",
    })

# ============================================================
# 18. KEEP-AWAKE & POLLING STARTUP
# ============================================================
def keep_awake_loop():
    if not BASE_URL or not BASE_URL.startswith("http"):
        logger.info("BASE_URL not set; keep-awake self-ping disabled.")
        return
    health_url = f"{BASE_URL}/health"
    logger.info(f"Keep-awake thread started -> {health_url} every {KEEP_AWAKE_SECONDS}s")
    while True:
        time.sleep(max(30, KEEP_AWAKE_SECONDS))
        try:
            requests.get(health_url, timeout=10)
        except Exception as e:
            logger.warning(f"Keep-awake ping failed: {e}")

def bot_polling_loop(b_idx, b_obj):
    logger.info(f"Starting polling for Bot {b_idx}...")
    while True:
        try:
            b_obj.infinity_polling(
                timeout=30,
                long_polling_timeout=25,
                allowed_updates=["message", "callback_query", "chat_join_request"],
                skip_pending=False,
            )
        except Exception as e:
            logger.error(f"Bot {b_idx} polling error: {e}. Restarting in 5s...")
            time.sleep(5)

def bootstrap():
    for idx, token in sorted(BOT_TOKENS.items()):
        tb = telebot.TeleBot(token, parse_mode="HTML", threaded=True)
        bots[idx] = tb
        try:
            me = tb.get_me()
            bot_infos[idx] = {"id": me.id, "username": me.username, "first_name": me.first_name}
            logger.info(f"Initialized Bot {idx}: @{me.username} ({me.id})")
        except Exception as e:
            logger.error(f"Bot {idx} get_me() failed: {e}")
            bot_infos[idx] = {"id": 0, "username": f"bot{idx}", "first_name": f"Bot {idx}"}

    load_db()
    setup_bot_commands()

    for idx, tb in sorted(bots.items()):
        register_bot_handlers(idx, tb)
        t = threading.Thread(target=bot_polling_loop, args=(idx, tb), name=f"Bot-{idx}-Poller", daemon=True)
        t.start()

    threading.Thread(target=keep_awake_loop, name="KeepAwake", daemon=True).start()

if __name__ == "__main__":
    bootstrap()
    logger.info(f"Starting Flask server on 0.0.0.0:{PORT} ...")
    app.run(host="0.0.0.0", port=PORT, threaded=True, use_reloader=False)
```

---

### ၃) `upload.html`

```html
<!DOCTYPE html>
<html lang="my">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no" />
  <title>VIP Movie — ငွေလွှဲပြေစာ ပို့ရန်</title>
  <script src="https://telegram.org/js/telegram-web-app.js"></script>
  <style>
    :root {
      --bg: #0f1117;
      --card: #181c26;
      --card-2: #202634;
      --border: #2c3446;
      --text: #f3f5fa;
      --muted: #9aa4b8;
      --primary: #3b82f6;
      --success: #16a34a;
      --success-soft: rgba(22, 163, 74, 0.16);
      --danger: #ef4444;
      --danger-soft: rgba(239, 68, 68, 0.16);
      --warn: #f59e0b;
      --warn-soft: rgba(245, 158, 11, 0.14);
    }

    * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }

    body {
      margin: 0;
      padding: 14px 14px 36px;
      background: var(--bg);
      color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Noto Sans Myanmar", sans-serif;
      font-size: 14px;
      line-height: 1.5;
    }

    .container {
      max-width: 480px;
      margin: 0 auto;
    }

    .header {
      text-align: center;
      margin-bottom: 14px;
    }
    .header h1 {
      font-size: 19px;
      margin: 0 0 4px;
      font-weight: 700;
    }
    .header p {
      margin: 0;
      color: var(--muted);
      font-size: 12.5px;
    }

    .warn-box {
      background: var(--warn-soft);
      border: 1px solid rgba(245, 158, 11, 0.45);
      border-radius: 12px;
      padding: 11px 13px;
      margin-bottom: 14px;
      font-size: 12.8px;
      color: #fde68a;
    }
    .warn-box strong { color: #fbbf24; }

    .card {
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 14px;
      margin-bottom: 14px;
    }

    .card-title {
      font-size: 13.5px;
      font-weight: 700;
      margin: 0 0 10px;
      color: #dbeafe;
      display: flex;
      align-items: center;
      gap: 6px;
    }

    .pay-item {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      background: var(--card-2);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 10px 12px;
      margin-bottom: 8px;
    }
    .pay-item:last-child { margin-bottom: 0; }
    .pay-info .pay-type {
      font-size: 12px;
      color: #93c5fd;
      font-weight: 700;
    }
    .pay-info .pay-num {
      font-size: 15.5px;
      font-weight: 700;
      letter-spacing: 0.4px;
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    }
    .pay-info .pay-name {
      font-size: 12px;
      color: var(--muted);
    }

    .copy-btn {
      background: #2563eb;
      color: #fff;
      border: none;
      border-radius: 8px;
      padding: 7px 12px;
      font-size: 12.5px;
      font-weight: 600;
      cursor: pointer;
      white-space: nowrap;
    }
    .copy-btn.copied { background: var(--success); }

    .form-group { margin-bottom: 13px; }
    .form-group:last-child { margin-bottom: 0; }

    label {
      display: block;
      font-size: 13px;
      font-weight: 600;
      margin-bottom: 6px;
      color: #e2e8f0;
    }
    .req-badge {
      color: #fca5a5;
      font-size: 11.5px;
      font-weight: 600;
    }
    .opt-badge {
      color: var(--muted);
      font-size: 11.5px;
      font-weight: 400;
    }

    select, input[type="text"], input[type="tel"], textarea {
      width: 100%;
      background: var(--card-2);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 11px 12px;
      font-size: 14px;
      outline: none;
      transition: border-color 0.15s;
    }
    select:focus, input:focus, textarea:focus {
      border-color: var(--primary);
    }

    .qty-box {
      display: none;
      background: var(--card-2);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 10px 12px;
      margin-bottom: 13px;
    }
    .qty-box.active { display: block; }

    .qty-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
    }
    .stepper {
      display: inline-flex;
      align-items: center;
      background: var(--bg);
      border: 1px solid var(--border);
      border-radius: 10px;
      overflow: hidden;
    }
    .stepper button {
      width: 40px;
      height: 36px;
      background: transparent;
      color: var(--text);
      border: none;
      font-size: 18px;
      font-weight: 700;
      cursor: pointer;
    }
    .stepper button:active { background: var(--border); }
    .stepper span {
      min-width: 36px;
      text-align: center;
      font-weight: 700;
      font-size: 15px;
    }

    .total-banner {
      background: rgba(59, 130, 246, 0.14);
      border: 1px solid rgba(59, 130, 246, 0.4);
      border-radius: 10px;
      padding: 10px 12px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      margin-bottom: 13px;
    }
    .total-banner .lbl { font-size: 13px; color: #bfdbfe; }
    .total-banner .val { font-size: 16.5px; font-weight: 800; color: #60a5fa; }

    .upload-area {
      border: 1.5px dashed #475569;
      background: var(--card-2);
      border-radius: 12px;
      padding: 16px;
      text-align: center;
      cursor: pointer;
      position: relative;
    }
    .upload-area input[type="file"] {
      position: absolute;
      inset: 0;
      opacity: 0;
      cursor: pointer;
      width: 100%;
      height: 100%;
    }
    .upload-placeholder {
      color: var(--muted);
      font-size: 13px;
    }
    .upload-placeholder strong { color: #93c5fd; display: block; margin-bottom: 3px; }
    #previewImg {
      display: none;
      max-width: 100%;
      max-height: 240px;
      border-radius: 8px;
      margin: 10px auto 0;
      border: 1px solid var(--border);
    }

    .submit-btn {
      width: 100%;
      background: var(--success);
      color: #fff;
      border: none;
      border-radius: 12px;
      padding: 14px;
      font-size: 15px;
      font-weight: 700;
      cursor: pointer;
      margin-top: 6px;
      transition: opacity 0.15s;
    }
    .submit-btn:disabled {
      opacity: 0.55;
      cursor: not-allowed;
    }

    .alert {
      display: none;
      border-radius: 10px;
      padding: 11px 13px;
      margin-bottom: 12px;
      font-size: 13px;
    }
    .alert.error {
      display: block;
      background: var(--danger-soft);
      border: 1px solid rgba(239, 68, 68, 0.5);
      color: #fecaca;
    }

    .success-card {
      display: none;
      background: var(--card);
      border: 1px solid rgba(22, 163, 74, 0.55);
      border-radius: 14px;
      padding: 20px 16px;
      text-align: center;
    }
    .success-card.active { display: block; }
    .success-icon { font-size: 42px; margin-bottom: 8px; }
    .success-card h2 { margin: 0 0 8px; font-size: 18px; color: #86efac; }
    .success-details {
      background: var(--card-2);
      border-radius: 10px;
      padding: 12px;
      text-align: left;
      margin: 12px 0 16px;
      font-size: 13.5px;
    }
    .success-details div { margin-bottom: 5px; }
    .success-details div:last-child { margin-bottom: 0; }
    .close-btn {
      width: 100%;
      background: var(--primary);
      color: #fff;
      border: none;
      border-radius: 10px;
      padding: 12px;
      font-size: 14.5px;
      font-weight: 700;
      cursor: pointer;
    }

    .toast {
      position: fixed;
      bottom: 18px;
      left: 50%;
      transform: translateX(-50%);
      background: #1e293b;
      color: #fff;
      border: 1px solid #475569;
      padding: 8px 16px;
      border-radius: 999px;
      font-size: 12.5px;
      opacity: 0;
      pointer-events: none;
      transition: opacity 0.2s;
      z-index: 999;
    }
    .toast.show { opacity: 1; }
  </style>
</head>
<body>
  <div class="container">
    <div class="header">
      <h1>🧾 ငွေလွှဲပြေစာ ပို့ရန်</h1>
      <p>VIP Movie Multi-Bot Payment Mini App</p>
    </div>

    <div class="warn-box">
      ⚠️ <strong>အရေးကြီးသတိပေးချက်:</strong> မန်ဘာအသစ်ဝင်သူဖြစ်စေ၊ <strong>သက်တမ်းတိုး / Upgrade</strong> လုပ်သူဖြစ်စေ ငွေလွှဲပြေစာကို ဤ Mini App မှသာ ပေးပို့ပါ။ ပြေစာတစ်စောင်နှင့် Transaction ID ၆ လုံးကို တစ်ကြိမ်သာ အသုံးပြုနိုင်ပါသည်။
    </div>

    <div id="errorAlert" class="alert"></div>

    <div id="formContainer">
      <!-- Payment Accounts -->
      <div class="card">
        <div class="card-title">💳 ငွေလွှဲရန် အကောင့်များ</div>
        <div id="paymentList">
          <div style="color: var(--muted); font-size: 13px;">Loading accounts...</div>
        </div>
      </div>

      <!-- Slip Form -->
      <form id="slipForm" class="card" novalidate>
        <div class="card-title">📦 ဝယ်ယူမှု အချက်အလက်</div>

        <div class="form-group">
          <label for="pkgSelect">Package ရွေးချယ်ပါ <span class="req-badge">*</span></label>
          <select id="pkgSelect" required>
            <option value="">-- Package ရွေးချယ်ပါ --</option>
          </select>
        </div>

        <!-- Quantity Stepper (Only for 1 Movie & 1 Movie Special) -->
        <div id="qtyBox" class="qty-box">
          <div class="qty-row">
            <div>
              <div style="font-weight: 600; font-size: 13px;">🎬 ဇာတ်ကား အရေအတွက်</div>
              <div style="font-size: 11.5px; color: var(--muted);">1 မှ 20 ကားအထိ ရွေးနိုင်</div>
            </div>
            <div class="stepper">
              <button type="button" id="qtyMinus">−</button>
              <span id="qtyVal">1</span>
              <button type="button" id="qtyPlus">+</button>
            </div>
          </div>
        </div>

        <div class="total-banner">
          <span class="lbl">စုစုပေါင်း ကျသင့်ငွေ</span>
          <span class="val" id="totalAmountText">0 Ks</span>
        </div>

        <div class="form-group">
          <label for="txIdInput">
            ပြေစာနံပါတ် နောက်ဆုံး ၆ လုံး (Transaction ID)
            <span class="req-badge">* (ဂဏန်း ၆ လုံး)</span>
          </label>
          <input
            type="tel"
            id="txIdInput"
            inputmode="numeric"
            maxlength="6"
            placeholder="ဥပမာ: 654321"
            autocomplete="off"
            required
          />
        </div>

        <div class="form-group">
          <label for="noteInput" id="noteLabel">
            ဝယ်လိုသော ဇာတ်ကားနာမည် / မှတ်ချက်
            <span id="noteBadge" class="opt-badge">(မထည့်လည်းရ)</span>
          </label>
          <textarea
            id="noteInput"
            rows="2"
            placeholder="1 Movie ဝယ်ယူပါက ဇာတ်ကားနာမည် ထည့်ပေးပါ"
          ></textarea>
        </div>

        <div class="form-group">
          <label>ငွေလွှဲပြေစာပုံ တင်ရန် <span class="req-badge">*</span></label>
          <div class="upload-area">
            <input type="file" id="slipFileInput" accept="image/*" required />
            <div class="upload-placeholder" id="uploadPlaceholder">
              <strong>📷 ပြေစာပုံ ရွေးချယ်ရန် နှိပ်ပါ</strong>
              <span>PNG / JPG (15 MB အောက်)</span>
            </div>
            <img id="previewImg" alt="Slip Preview" />
          </div>
        </div>

        <button type="submit" id="submitBtn" class="submit-btn">✅ ပြေစာ ပေးပို့မည်</button>
      </form>
    </div>

    <!-- Success View -->
    <div id="successCard" class="success-card">
      <div class="success-icon">🎉</div>
      <h2>ပြေစာ ပေးပို့ပြီးပါပြီ!</h2>
      <p style="margin: 0; color: var(--muted); font-size: 13px;">
        Admin မှ စစ်ဆေးအတည်ပြုပြီးသည်နှင့် Bot မှတစ်ဆင့် အကြောင်းကြားပေးပါမည်။
      </p>
      <div class="success-details" id="successDetails"></div>
      <button type="button" class="close-btn" id="closeAppBtn">👍 ပိတ်မည်</button>
    </div>
  </div>

  <div id="toast" class="toast">Copied!</div>

  <script>
    (function () {
      const tg = window.Telegram && window.Telegram.WebApp ? window.Telegram.WebApp : null;
      if (tg) {
        tg.ready();
        tg.expand();
      }

      const urlParams = new URLSearchParams(window.location.search);
      const botParam = urlParams.get("bot") || "1";
      const preselectPkg = urlParams.get("pkg") || "";

      const errorAlert = document.getElementById("errorAlert");
      const paymentList = document.getElementById("paymentList");
      const pkgSelect = document.getElementById("pkgSelect");
      const qtyBox = document.getElementById("qtyBox");
      const qtyMinus = document.getElementById("qtyMinus");
      const qtyPlus = document.getElementById("qtyPlus");
      const qtyValEl = document.getElementById("qtyVal");
      const totalAmountText = document.getElementById("totalAmountText");
      const txIdInput = document.getElementById("txIdInput");
      const noteInput = document.getElementById("noteInput");
      const noteBadge = document.getElementById("noteBadge");
      const slipFileInput = document.getElementById("slipFileInput");
      const uploadPlaceholder = document.getElementById("uploadPlaceholder");
      const previewImg = document.getElementById("previewImg");
      const slipForm = document.getElementById("slipForm");
      const submitBtn = document.getElementById("submitBtn");
      const formContainer = document.getElementById("formContainer");
      const successCard = document.getElementById("successCard");
      const successDetails = document.getElementById("successDetails");
      const closeAppBtn = document.getElementById("closeAppBtn");
      const toast = document.getElementById("toast");

      let pkgMap = {};
      let currentQty = 1;

      function showToast(msg) {
        toast.textContent = msg;
        toast.classList.add("show");
        setTimeout(() => toast.classList.remove("show"), 1800);
      }

      function showError(msg) {
        if (!msg) {
          errorAlert.className = "alert";
          errorAlert.textContent = "";
          return;
        }
        errorAlert.className = "alert error";
        errorAlert.textContent = msg;
        window.scrollTo({ top: 0, behavior: "smooth" });
      }

      function formatKs(num) {
        return Number(num || 0).toLocaleString("en-US") + " Ks";
      }

      function updatePricingUI() {
        const key = pkgSelect.value;
        const pkg = pkgMap[key];
        if (!pkg) {
          qtyBox.classList.remove("active");
          totalAmountText.textContent = "0 Ks";
          noteBadge.className = "opt-badge";
          noteBadge.textContent = "(မထည့်လည်းရ)";
          noteInput.required = false;
          return;
        }

        if (pkg.allow_qty) {
          qtyBox.classList.add("active");
        } else {
          qtyBox.classList.remove("active");
          currentQty = 1;
          qtyValEl.textContent = "1";
        }

        if (pkg.require_note) {
          noteBadge.className = "req-badge";
          noteBadge.textContent = "* (ဇာတ်ကားနာမည် မဖြစ်မနေဖြည့်ရန်)";
          noteInput.required = true;
        } else {
          noteBadge.class
Model 8:18 PM

Thought
Copy ယူရလွယ်ကူစေရန် **`requirements.txt`**, **`bot.py`**, နှင့် **`upload.html`** ဖိုင် ၃ ခုလုံးကို တစ်ဖိုင်ချင်းစီ အပြည့်အစုံ ခွဲထုတ်ပေးထားပါသည်။

---

### ၁) `requirements.txt`

```txt
pyTelegramBotAPI>=4.23.0
Flask>=3.0.0
requests>=2.31.0
gunicorn>=21.2.0
```

---

### ၂) `bot.py`

```python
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
        data.setdefault(k, v)
    for k, v in d["bot_states"].items():
        data["bot_states"].setdefault(k, v)
    for k, v in d["packages"].items():
        data["packages"].setdefault(k, v)
    for k, v in d["tier_groups"].items():
        if k not in data["tier_groups"]:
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
        olines = "\n".join([f"  {{'pending':'⏳','approved':'✅','rejected':'❌'}}".replace("{{'pending':'⏳','approved':'✅','rejected':'❌'}}", {'pending':'⏳','approved':'✅','rejected':'❌'}.get(o.get('status'), '•')) + f" <code>{esc(o['order_id'])}</code> | {esc(o.get('package_name'))} | <b>{fmt_ks(o.get('amount'))}</b> | Tx:<code>{esc(o.get('tx_id','-'))}</code>" for o in u_ords[-8:][::-1]]) or "  • မရှိသေး"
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
                txt = "📋 <b>ကျွန်ုပ်၏ Order များ</b>\n\nOrder မရှိသေးပါ။" if not ords else "📋 <b>ကျွန်ုပ်၏ Order များ</b>\n━━━━━━━━━━━━━━\n" + "\n\n".join([
                    f"• <code>{esc(o['order_id'])}</code> | {{'pending':'⏳ စစ်နေဆဲ','approved':'✅ အတည်ပြုပြီး','rejected':'❌ ငြင်းပယ်'}}".replace("{{'pending':'⏳ စစ်နေဆဲ','approved':'✅ အတည်ပြုပြီး','rejected':'❌ ငြင်းပယ်'}}", {'pending':'⏳ စစ်နေဆဲ','approved':'✅ အတည်ပြုပြီး','rejected':'❌ ငြင်းပယ်'}.get(o.get('status'), '')) +
                    f"\n  📦 {esc(o.get('package_name'))} (x{o.get('qty',1)}) — <b>{fmt_ks(o.get('amount'))}</b> | Tx:<code>{esc(o.get('tx_id','-'))}</code>" for o in ords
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
```
