import copy
import csv
import hashlib
import hmac
import html
import io
import json
import os
import re
import secrets
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode

import telebot
from flask import Flask, jsonify, request, send_file
from telebot.types import (
    BotCommand,
    BotCommandScopeChat,
    BotCommandScopeDefault,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaDocument,
    KeyboardButton,
    ReplyKeyboardMarkup,
    WebAppInfo,
)

# ====================================================
# 1. ENVIRONMENT CONFIG (MULTI-BOT 1, 2, 3)
# ====================================================
def parse_int_env(name: str):
    val = (os.environ.get(name) or "").strip()
    if not val:
        return None
    try:
        return int(val)
    except ValueError:
        return None


def parse_admin_ids():
    raw = (os.environ.get("ADMIN_IDS") or os.environ.get("ADMIN_ID") or "").strip()
    ids = set()
    for part in raw.split(","):
        part = part.strip()
        if part.lstrip("-").isdigit():
            ids.add(int(part))
    return ids


BOT_TOKENS = {}
for idx in (1, 2, 3):
    tk = (os.environ.get(f"BOT_TOKEN_{idx}") or "").strip()
    if idx == 1 and not tk:
        tk = (os.environ.get("BOT_TOKEN") or "").strip()
    if tk:
        BOT_TOKENS[f"bot{idx}"] = tk

if not BOT_TOKENS:
    raise RuntimeError("BOT_TOKEN_1 (or BOT_TOKEN) environment variable is required.")

ADMIN_IDS = parse_admin_ids()
DB_CHANNEL_ID = parse_int_env("DB_CHANNEL_ID") or parse_int_env("ARCHIVE_CHANNEL_ID")
SLIP_ARCHIVE_CHANNEL_ID = parse_int_env("SLIP_ARCHIVE_CHANNEL_ID")
BASE_URL = (os.environ.get("BASE_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
PORT = int(os.environ.get("PORT", "10000"))
KEEP_AWAKE_SECONDS = int(os.environ.get("KEEP_AWAKE_SECONDS", "240"))

MM_TZ = timezone(timedelta(hours=6, minutes=30))
BASE_DIR = Path(__file__).resolve().parent
LOCAL_DB_FILE = BASE_DIR / "kenbs_multi_db.json"
LOCAL_VIDEO_FILE = BASE_DIR / "tutorial_video.mp4"
DB_BIO_PREFIX = "DB:"

# Minimal Bottom Keyboard Buttons
BTN_HOME = "🏠 မူလမီနူး"
BTN_UPLOAD = "🧾 ပြေစာပို့ရန်"

bots = {k: telebot.TeleBot(tk, threaded=True) for k, tk in BOT_TOKENS.items()}
PRIMARY_BOT_KEY = next(iter(bots.keys()))
primary_bot = bots[PRIMARY_BOT_KEY]
bot_usernames = {k: k for k in bots}

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 15 * 1024 * 1024  # 15 MB

daily_members_log = {}
admin_states = {}  # {(bot_key, admin_id): {...}}
join_requests = {}  # {"chat_id:user_id": {...}}
admin_menu_synced = set()  # {(bot_key, admin_id)}
db_message_id = None
db_file_id = None
last_db_save_ts = 0.0

db_lock = threading.Lock()
order_lock = threading.Lock()
jr_lock = threading.Lock()

keep_awake_info = {
    "status": "⏳ စတင်နေသည်...",
    "last_ping": "-",
    "count": 0,
}


def now_mm() -> datetime:
    return datetime.now(MM_TZ)


def today_mm_str() -> str:
    return now_mm().strftime("%Y-%m-%d")


def month_mm_str() -> str:
    return now_mm().strftime("%Y-%m")


def now_mm_str() -> str:
    return now_mm().strftime("%Y-%m-%d %I:%M %p")


def parse_ks(price_text) -> int:
    if isinstance(price_text, int):
        return price_text
    digits = re.sub(r"[^\d]", "", str(price_text or ""))
    return int(digits) if digits else 0


def fmt_ks(amount: int) -> str:
    return f"{int(amount):,} Ks"


def normalize_tx_id(raw: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", str(raw or "")).upper()


def compact_text(raw: str) -> str:
    return re.sub(r"\s+", "", str(raw or "")).lower()


def clean_url(raw: str) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    m = re.search(r"https?://\S+", s)
    if m:
        return m.group(0).strip()
    if s.startswith("t.me/"):
        return "https://" + s.split()[0]
    return ""


def send_long_message(b, chat_id: int, text: str, reply_markup=None, reply_to_msg=None, disable_web_page_preview=True):
    max_len = 3850
    if len(text) <= max_len:
        if reply_to_msg:
            return b.reply_to(reply_to_msg, text, parse_mode="HTML", reply_markup=reply_markup, disable_web_page_preview=disable_web_page_preview)
        return b.send_message(chat_id, text, parse_mode="HTML", reply_markup=reply_markup, disable_web_page_preview=disable_web_page_preview)

    chunks = []
    cur = ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > max_len and cur:
            chunks.append(cur)
            cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    if cur:
        chunks.append(cur)

    last_msg = None
    for idx, ch in enumerate(chunks):
        kb = reply_markup if idx == len(chunks) - 1 else None
        if idx == 0 and reply_to_msg:
            last_msg = b.reply_to(reply_to_msg, ch, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=disable_web_page_preview)
        else:
            last_msg = b.send_message(chat_id, ch, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=disable_web_page_preview)
    return last_msg


# ====================================================
# 2. COLORED BUTTON HELPER
# ====================================================
class StyledButton(InlineKeyboardButton):
    def __init__(self, text, style=None, **kwargs):
        super().__init__(text, **kwargs)
        self._custom_style = style

    def to_dict(self):
        d = super().to_dict()
        if self._custom_style in ("primary", "success", "danger"):
            d["style"] = self._custom_style
        return d


# ====================================================
# 3. DATABASE SCHEMA, CUSTOMER CRM & NO-PIN JSON STORAGE
# ====================================================
DEFAULT_POSTER_LINK = "https://t.me/+f6ZEADkKaZQwNmRl"

DEFAULT_WELCOME_TEXT = (
    "✦ <b>VIP MOVIE CHANNEL မှ ကြိုဆိုပါတယ်</b> ✦\n\n"
    "အရည်အသွေးမြင့် ဇာတ်လမ်းကောင်းများကို အလွယ်တကူ ဝယ်ယူကြည့်ရှုနိုင်ရန် အောက်ပါမီနူးမှ ရွေးချယ်ပေးပါ 👇\n\n"
    "🔒 <i>ငွေလွှဲပြေစာများကို Admin Team မှ တစ်ခုချင်း သေချာစွာ စစ်ဆေးအတည်ပြုပြီး VIP Channel ဝင်ရောက်ခွင့် ပေးအပ်ပါမည်။</i>"
)

VIP_ONE_TIME_WARNING = (
    "⚠️ <b>အထူးသတိပြုရန်:</b> VIP Channel ဝင်ရောက်ခွင့်သည် <b>တစ်ကြိမ်သာ (One-Time Entry)</b> ဖြစ်ပါသည်။ "
    "Channel ထဲ ဝင်ရောက်ပြီးနောက် မိမိဘာသာ ထွက်ခွာခြင်း (သို့) ထုတ်ပယ်ခံရခြင်း ဖြစ်ပေါ်ပါက ပြန်လည်ဝင်ရောက်ခွင့် မရှိပါ။"
)

CREDIT_USE_WARNING = (
    "⚠️ <b>အထူးသတိပြုရန်:</b> 1-Movie Credit ကို မိမိအမှန်တကယ် ကြည့်ရှုလိုသော ဇာတ်ကား Channel တွင်သာ Request ပေးပို့ပါ။ "
    "ဝင်ရောက်ပြီးနောက် ဇာတ်ကား Channel မှ ထွက်ခွာသွားပြီး ပြန်လည်ဝင်ရောက်လိုပါက <b>Credit ၁ ခု ထပ်မံနုတ်ယူသွားမည်</b> ဖြစ်ပါသည်။"
)

DEFAULT_CREDIT_PACKAGES = {
    "cr_1": {"label": "1 Credit (1 ကား)", "credits": 1, "price": "1,000 Ks", "open": True},
    "cr_3": {"label": "3 Credits (3 ကား)", "credits": 3, "price": "2,000 Ks", "open": True},
    "cr_5": {"label": "5 Credits (5 ကား)", "credits": 5, "price": "3,000 Ks", "open": True},
}


def default_grant_tiers(pkg_key: str) -> list:
    sk = str(pkg_key)
    known = [10, 20, 30, 40, 50]
    if sk.isdigit():
        num = int(sk)
        res = [str(x) for x in known if x <= num]
        return res if res else ([sk] if num >= 10 else [])
    m = re.match(r"^up_(\d+)_(\d+)$", sk)
    if m:
        f_n, t_n = int(m.group(1)), int(m.group(2))
        res = [str(x) for x in known if f_n < x <= t_n]
        return res if res else [str(t_n)]
    return []


def default_from_tier(pkg_key: str) -> str:
    m = re.match(r"^up_(\d+)_(\d+)$", str(pkg_key))
    return m.group(1) if m else ""


READY_MADE_UPGRADES = {
    "up_10_20": {"label": "⬆️ Upgrade (10 → 20)", "price": "2,000 Ks", "links": [], "open": True, "is_upgrade": True, "grant_tiers": ["20"]},
    "up_10_30": {"label": "⬆️ Upgrade (10 → 30)", "price": "4,000 Ks", "links": [], "open": True, "is_upgrade": True, "grant_tiers": ["20", "30"]},
    "up_10_40": {"label": "⬆️ Upgrade (10 → 40)", "price": "6,000 Ks", "links": [], "open": False, "is_upgrade": True, "grant_tiers": ["20", "30", "40"]},
    "up_10_50": {"label": "⬆️ Upgrade (10 → 50)", "price": "8,000 Ks", "links": [], "open": False, "is_upgrade": True, "grant_tiers": ["20", "30", "40", "50"]},
    "up_20_30": {"label": "⬆️ Upgrade (20 → 30)", "price": "2,000 Ks", "links": [], "open": True, "is_upgrade": True, "grant_tiers": ["30"]},
    "up_20_40": {"label": "⬆️ Upgrade (20 → 40)", "price": "4,000 Ks", "links": [], "open": False, "is_upgrade": True, "grant_tiers": ["30", "40"]},
    "up_20_50": {"label": "⬆️ Upgrade (20 → 50)", "price": "6,000 Ks", "links": [], "open": False, "is_upgrade": True, "grant_tiers": ["30", "40", "50"]},
    "up_30_40": {"label": "⬆️ Upgrade (30 → 40)", "price": "2,000 Ks", "links": [], "open": False, "is_upgrade": True, "grant_tiers": ["40"]},
    "up_30_50": {"label": "⬆️ Upgrade (30 → 50)", "price": "4,000 Ks", "links": [], "open": False, "is_upgrade": True, "grant_tiers": ["40", "50"]},
    "up_40_50": {"label": "⬆️ Upgrade (40 → 50)", "price": "2,000 Ks", "links": [], "open": False, "is_upgrade": True, "grant_tiers": ["50"]},
}

DEFAULT_TIER_GROUPS = {
    "10": {"chat_id": None, "title": "", "value": 5000, "label": "10M", "slot": "P.1 (10 Movies)"},
    "20": {"chat_id": None, "title": "", "value": 6000, "label": "20M", "slot": "P.2 (20 Movies)"},
    "30": {"chat_id": None, "title": "", "value": 8000, "label": "30M", "slot": "P.3 (30 Movies)"},
    "40": {"chat_id": None, "title": "", "value": 10000, "label": "40M", "slot": "P.4 (40 Movies)"},
    "50": {"chat_id": None, "title": "", "value": 12000, "label": "50M", "slot": "P.5 (50 Movies)"},
}

DEFAULT_ADMIN_ACCOUNTS = [
    {"username": "@moon_translate25", "role": "ငွေလွှဲစစ်ရန် / အကူအညီ"},
    {"username": "@beststoryken", "role": "VIP မေးမြန်းရန်"},
]

DEFAULT_DB = {
    "bot_open": True,
    "bot_states": {k: True for k in BOT_TOKENS},
    "auto_decline": True,
    "welcome_text": "",
    "ready_upgrades_v2": True,
    "poster_link": DEFAULT_POSTER_LINK,
    "movie_hub_link": "",
    "movie_hub_chat_id": None,
    "movie_hub_title": "",
    "admin_accounts": copy.deepcopy(DEFAULT_ADMIN_ACCOUNTS),
    "payments": [
        {"type": "KPay", "number": "09764199664", "name": "Min Zayar Oo"}
    ],
    "credit_packages": copy.deepcopy(DEFAULT_CREDIT_PACKAGES),
    "packages": {
        "10": {"label": "10 Movies", "price": "5,000 Ks", "links": [], "open": True, "is_upgrade": False, "grant_tiers": ["10"]},
        "20": {"label": "20 Movies", "price": "6,000 Ks", "links": [], "open": True, "is_upgrade": False, "grant_tiers": ["10", "20"]},
        "30": {"label": "30 Movies", "price": "8,000 Ks", "links": [], "open": True, "is_upgrade": False, "grant_tiers": ["10", "20", "30"]},
        **copy.deepcopy(READY_MADE_UPGRADES),
    },
    "tier_groups": copy.deepcopy(DEFAULT_TIER_GROUPS),
    "users": {},               # {"uid": {user_id, name, username, past_names, past_usernames, first_seen, last_seen, first_bot, last_bot, seen_count, activity_log}}
    "user_credits": {},        # {"uid": int}
    "user_whitelist": {},      # {"uid": ["10", "20"]} — One-Time Entry
    "user_joined_movies": {},  # {"uid": ["-100..."]}
    "tutorial_video": {"file_ids": {}, "updated_at": ""},
    "orders": [],
    "expenses": [],
    "used_slips": {},
    "used_tx_ids": {},
}

db_data = copy.deepcopy(DEFAULT_DB)


def is_bot_open(bot_key: str) -> bool:
    if not db_data.get("bot_open", True):
        return False
    return bool(db_data.get("bot_states", {}).get(bot_key, True))


def has_tutorial_video() -> bool:
    tv = db_data.get("tutorial_video") or {}
    return bool(tv.get("file_ids")) or LOCAL_VIDEO_FILE.exists()


def normalize_packages(pkgs: dict) -> dict:
    fixed_pkgs = {}
    for k, v in pkgs.items():
        if not isinstance(v, dict):
            continue
        sk = str(k)
        if sk == "1":
            continue
        item = dict(v)
        item.setdefault("label", f"{sk} Movies")
        item.setdefault("price", "မသတ်မှတ်ရသေးပါ")
        item.setdefault("open", True)
        item.setdefault("is_upgrade", sk.startswith("up_"))
        if "grant_tiers" not in item or not isinstance(item["grant_tiers"], list):
            item["grant_tiers"] = default_grant_tiers(sk)
        else:
            item["grant_tiers"] = [str(x) for x in item["grant_tiers"] if str(x)]
        if "links" not in item:
            old_link = clean_url(item.pop("link", ""))
            item["links"] = [{"name": "", "url": old_link}] if old_link else []
        else:
            fixed_links = []
            for lk in item["links"]:
                if isinstance(lk, str):
                    u = clean_url(lk)
                    if u:
                        fixed_links.append({"name": "", "url": u})
                elif isinstance(lk, dict) and lk.get("url"):
                    u = clean_url(lk["url"])
                    if u:
                        fixed_links.append({"name": str(lk.get("name", "")).strip(), "url": u})
            item["links"] = fixed_links
        fixed_pkgs[sk] = item
    return fixed_pkgs


def normalize_credit_packages(raw_cp) -> dict:
    base = copy.deepcopy(DEFAULT_CREDIT_PACKAGES)
    if not isinstance(raw_cp, dict):
        return base
    out = {}
    for k, v in raw_cp.items():
        if not isinstance(v, dict):
            continue
        sk = str(k)
        cr = int(v.get("credits") or 1)
        out[sk] = {
            "label": str(v.get("label") or f"{cr} Credit{'s' if cr > 1 else ''} ({cr} ကား)"),
            "credits": max(1, cr),
            "price": str(v.get("price") or "1,000 Ks"),
            "open": bool(v.get("open", True)),
        }
    return out or base


def normalize_tier_groups(raw_tiers) -> dict:
    tiers = copy.deepcopy(DEFAULT_TIER_GROUPS)
    if not isinstance(raw_tiers, dict):
        return tiers
    for k, v in raw_tiers.items():
        sk = str(k)
        if not isinstance(v, dict):
            continue
        base_item = tiers.get(sk, {
            "chat_id": None,
            "title": "",
            "value": 0,
            "label": f"{sk}M",
            "slot": f"{sk} Movies",
        })
        cid = v.get("chat_id")
        if isinstance(cid, str) and cid.lstrip("-").isdigit():
            cid = int(cid)
        elif not isinstance(cid, int):
            cid = None
        base_item["chat_id"] = cid
        base_item["title"] = str(v.get("title") or "").strip()
        if v.get("value"):
            base_item["value"] = parse_ks(v.get("value"))
        if v.get("label"):
            base_item["label"] = str(v.get("label")).strip()
        if v.get("slot"):
            base_item["slot"] = str(v.get("slot")).strip()
        tiers[sk] = base_item
    return tiers


def normalize_admin_accounts(loaded: dict) -> list:
    raw = loaded.get("admin_accounts")
    if isinstance(raw, list):
        fixed = []
        for item in raw:
            if isinstance(item, dict) and item.get("username"):
                un = str(item["username"]).strip()
                if not un.startswith("@") and not un.startswith("http"):
                    un = "@" + un
                fixed.append({"username": un, "role": str(item.get("role") or "").strip()})
            elif isinstance(item, str) and item.strip():
                un = item.strip()
                if not un.startswith("@") and not un.startswith("http"):
                    un = "@" + un
                fixed.append({"username": un, "role": ""})
        return fixed
    old_contacts = loaded.get("contacts")
    if isinstance(old_contacts, list) and old_contacts:
        out = []
        for c in old_contacts:
            cs = str(c).strip()
            if cs:
                out.append({"username": cs, "role": ""})
        return out
    return copy.deepcopy(DEFAULT_ADMIN_ACCOUNTS)


def normalize_users(raw_users) -> dict:
    if not isinstance(raw_users, dict):
        return {}
    out = {}
    for k, v in raw_users.items():
        sk = str(k).strip()
        if not sk.isdigit() or not isinstance(v, dict):
            continue
        out[sk] = {
            "user_id": int(sk),
            "name": str(v.get("name") or "Customer").strip(),
            "username": str(v.get("username") or "").lstrip("@").strip(),
            "past_names": [str(x).strip() for x in (v.get("past_names") or []) if str(x).strip()][-5:],
            "past_usernames": [str(x).lstrip("@").strip() for x in (v.get("past_usernames") or []) if str(x).strip()][-5:],
            "first_seen": str(v.get("first_seen") or ""),
            "last_seen": str(v.get("last_seen") or ""),
            "first_bot": str(v.get("first_bot") or ""),
            "last_bot": str(v.get("last_bot") or ""),
            "seen_count": max(1, int(v.get("seen_count") or 1)),
            "activity_log": [
                {
                    "time": str(a.get("time") or ""),
                    "type": str(a.get("type") or ""),
                    "title": str(a.get("title") or ""),
                    "detail": str(a.get("detail") or ""),
                }
                for a in (v.get("activity_log") or [])
                if isinstance(a, dict)
            ][-25:],
        }
    return out


def normalize_db(loaded: dict) -> dict:
    base = copy.deepcopy(DEFAULT_DB)
    if not isinstance(loaded, dict):
        return base
    if "bot_open" in loaded:
        base["bot_open"] = bool(loaded["bot_open"])
    if "auto_decline" in loaded:
        base["auto_decline"] = bool(loaded["auto_decline"])
    if isinstance(loaded.get("welcome_text"), str):
        base["welcome_text"] = loaded["welcome_text"].strip()
    if isinstance(loaded.get("bot_states"), dict):
        for bk in BOT_TOKENS:
            base["bot_states"][bk] = bool(loaded["bot_states"].get(bk, True))
    if isinstance(loaded.get("poster_link"), str) and clean_url(loaded["poster_link"]):
        base["poster_link"] = clean_url(loaded["poster_link"])
    if isinstance(loaded.get("movie_hub_link"), str):
        base["movie_hub_link"] = clean_url(loaded["movie_hub_link"])
    hub_cid = loaded.get("movie_hub_chat_id")
    if isinstance(hub_cid, str) and hub_cid.lstrip("-").isdigit():
        base["movie_hub_chat_id"] = int(hub_cid)
    elif isinstance(hub_cid, int):
        base["movie_hub_chat_id"] = hub_cid
    if isinstance(loaded.get("movie_hub_title"), str):
        base["movie_hub_title"] = loaded["movie_hub_title"].strip()

    base["admin_accounts"] = normalize_admin_accounts(loaded)
    if isinstance(loaded.get("payments"), list):
        base["payments"] = loaded["payments"]
    base["credit_packages"] = normalize_credit_packages(loaded.get("credit_packages"))
    if isinstance(loaded.get("packages"), dict) and loaded["packages"]:
        base["packages"] = normalize_packages(loaded["packages"])
        if not loaded.get("ready_upgrades_v2"):
            for uk, uv in READY_MADE_UPGRADES.items():
                if uk not in base["packages"]:
                    base["packages"][uk] = copy.deepcopy(uv)
    base["ready_upgrades_v2"] = True
    base["tier_groups"] = normalize_tier_groups(loaded.get("tier_groups"))
    base["users"] = normalize_users(loaded.get("users"))
    if isinstance(loaded.get("user_credits"), dict):
        base["user_credits"] = {str(k): max(0, int(v)) for k, v in loaded["user_credits"].items() if str(k).isdigit()}
    if isinstance(loaded.get("user_whitelist"), dict):
        base["user_whitelist"] = {
            str(k): sorted(set(str(t) for t in v if str(t)), key=lambda x: int(x) if x.isdigit() else 999)
            for k, v in loaded["user_whitelist"].items()
            if isinstance(v, list)
        }
    if isinstance(loaded.get("user_joined_movies"), dict):
        base["user_joined_movies"] = {
            str(k): list(dict.fromkeys(str(c) for c in v))[-100:]
            for k, v in loaded["user_joined_movies"].items()
            if isinstance(v, list)
        }
    if isinstance(loaded.get("tutorial_video"), dict):
        tv = loaded["tutorial_video"]
        base["tutorial_video"] = {
            "file_ids": dict(tv.get("file_ids") or {}),
            "updated_at": str(tv.get("updated_at") or ""),
        }
    if isinstance(loaded.get("orders"), list):
        base["orders"] = loaded["orders"]
    if isinstance(loaded.get("expenses"), list):
        base["expenses"] = loaded["expenses"]
    if isinstance(loaded.get("used_slips"), dict):
        base["used_slips"] = loaded["used_slips"]
    if isinstance(loaded.get("used_tx_ids"), dict):
        base["used_tx_ids"] = loaded["used_tx_ids"]
    return base


def backfill_users_from_orders() -> bool:
    """ရှိပြီးသား Order ဟောင်းများမှ Customer Profile များ အလိုအလျောက် ပြန်ဖြည့်ပေးသည်။"""
    changed = False
    users = db_data.setdefault("users", {})
    for o in db_data.get("orders", []):
        uid = int(o.get("user_id") or 0)
        if not uid:
            continue
        uid_s = str(uid)
        uname = str(o.get("username") or "").lstrip("@").strip()
        name = str(o.get("user_name") or "Customer").strip()
        created = str(o.get("created_at_str") or o.get("date") or "")
        bname = str(o.get("bot_username") or o.get("bot_key") or "")

        if uid_s not in users:
            users[uid_s] = {
                "user_id": uid,
                "name": name,
                "username": uname,
                "past_names": [],
                "past_usernames": [],
                "first_seen": created,
                "last_seen": created,
                "first_bot": bname,
                "last_bot": bname,
                "seen_count": 1,
                "activity_log": [],
            }
            changed = True
        else:
            u = users[uid_s]
            if name and name != "Customer" and name != u.get("name"):
                if u.get("name") and u["name"] != "Customer" and u["name"] not in u["past_names"]:
                    u["past_names"] = (u["past_names"] + [u["name"]])[-5:]
                u["name"] = name
                changed = True
            if uname and uname.lower() != (u.get("username") or "").lower():
                if u.get("username") and u["username"] not in u["past_usernames"]:
                    u["past_usernames"] = (u["past_usernames"] + [u["username"]])[-5:]
                u["username"] = uname
                changed = True
            if created and not u.get("first_seen"):
                u["first_seen"] = created
                changed = True
    return changed


def track_user_raw(user_id: int, full_name: str, username: str, bot_key: str, force_save: bool = False):
    """Customer ဝင်ရောက်မှုတိုင်းကို CRM Profile ထဲ မှတ်တမ်းတင်သည်။"""
    if not user_id:
        return
    uid = int(user_id)
    uid_s = str(uid)
    clean_name = (full_name or "").strip() or "Customer"
    clean_un = (username or "").lstrip("@").strip()
    bname = bot_usernames.get(bot_key, bot_key)
    now_s = now_mm_str()

    need_channel_sync = False
    with order_lock:
        users = db_data.setdefault("users", {})
        if uid_s not in users:
            users[uid_s] = {
                "user_id": uid,
                "name": clean_name,
                "username": clean_un,
                "past_names": [],
                "past_usernames": [],
                "first_seen": now_s,
                "last_seen": now_s,
                "first_bot": bname,
                "last_bot": bname,
                "seen_count": 1,
                "activity_log": [],
            }
            if len(users) > 8000:
                for old_k in list(users.keys())[:-8000]:
                    del users[old_k]
            need_channel_sync = True
        else:
            u = users[uid_s]
            if clean_name and clean_name != "Customer" and clean_name != u.get("name"):
                old_n = u.get("name") or ""
                if old_n and old_n != "Customer" and old_n not in u["past_names"]:
                    u["past_names"] = (u["past_names"] + [old_n])[-5:]
                u["name"] = clean_name
                need_channel_sync = True
            if clean_un and clean_un.lower() != (u.get("username") or "").lower():
                old_un = u.get("username") or ""
                if old_un and old_un not in u["past_usernames"]:
                    u["past_usernames"] = (u["past_usernames"] + [old_un])[-5:]
                u["username"] = clean_un
                need_channel_sync = True
            u["last_seen"] = now_s
            u["last_bot"] = bname
            u["seen_count"] = int(u.get("seen_count") or 0) + 1
            if not u.get("first_seen"):
                u["first_seen"] = now_s
            if not u.get("first_bot"):
                u["first_bot"] = bname

    if force_save or need_channel_sync or (time.time() - last_db_save_ts > 600):
        save_db()
    else:
        write_local_db()


def track_user(user_obj, bot_key: str, force_save: bool = False):
    if not user_obj or not getattr(user_obj, "id", None):
        return
    if is_admin(user_obj.id):
        return
    fname = f"{getattr(user_obj, 'first_name', '') or ''} {getattr(user_obj, 'last_name', '') or ''}".strip() or "Customer"
    uname = getattr(user_obj, "username", "") or ""
    track_user_raw(user_obj.id, fname, uname, bot_key, force_save=force_save)


def log_user_activity(user_id: int, act_type: str, title: str, detail: str):
    if not user_id:
        return
    uid_s = str(int(user_id))
    with order_lock:
        u = db_data.setdefault("users", {}).get(uid_s)
        if not u:
            u = {
                "user_id": int(user_id),
                "name": "Customer",
                "username": "",
                "past_names": [],
                "past_usernames": [],
                "first_seen": now_mm_str(),
                "last_seen": now_mm_str(),
                "first_bot": "",
                "last_bot": "",
                "seen_count": 1,
                "activity_log": [],
            }
            db_data["users"][uid_s] = u
        u.setdefault("activity_log", []).append({
            "time": now_mm_str(),
            "type": act_type,
            "title": str(title or "")[:60],
            "detail": str(detail or "")[:80],
        })
        if len(u["activity_log"]) > 25:
            u["activity_log"] = u["activity_log"][-25:]


def find_uid_by_username(raw_un: str) -> int:
    target = str(raw_un or "").lstrip("@").strip().lower()
    if not target:
        return 0
    for uid_s, u in db_data.get("users", {}).items():
        if (u.get("username") or "").lower() == target:
            return int(uid_s)
        if any(p.lower() == target for p in (u.get("past_usernames") or [])):
            return int(uid_s)
    for o in reversed(db_data.get("orders", [])):
        if (o.get("username") or "").lstrip("@").lower() == target and o.get("user_id"):
            return int(o["user_id"])
    return 0


def write_local_db():
    try:
        LOCAL_DB_FILE.write_text(json.dumps(db_data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as e:
        print(f"Local DB write error: {e}", flush=True)


def parse_bio_meta(description: str):
    if not description:
        return None, None
    idx = description.find(DB_BIO_PREFIX)
    if idx == -1:
        return None, None
    raw = description[idx + len(DB_BIO_PREFIX):].strip()
    try:
        meta = json.loads(raw)
        return meta.get("m"), meta.get("f")
    except Exception:
        return None, None


def load_db():
    global db_data, db_message_id, db_file_id

    if LOCAL_DB_FILE.exists():
        try:
            loaded = json.loads(LOCAL_DB_FILE.read_text(encoding="utf-8"))
            db_data = normalize_db(loaded)
        except Exception as e:
            print(f"Local DB read error: {e}", flush=True)

    if not DB_CHANNEL_ID:
        backfill_users_from_orders()
        write_local_db()
        return

    try:
        chat = primary_bot.get_chat(DB_CHANNEL_ID)
        bio_msg_id, bio_file_id = parse_bio_meta(chat.description or "")

        if bio_file_id:
            file_info = primary_bot.get_file(bio_file_id)
            raw_bytes = primary_bot.download_file(file_info.file_path)
            loaded = json.loads(raw_bytes.decode("utf-8"))
            db_data = normalize_db(loaded)
            db_message_id = bio_msg_id
            db_file_id = bio_file_id
            if backfill_users_from_orders():
                save_db()
            else:
                write_local_db()
            print(
                f"Loaded JSON DB from Channel Bio (orders={len(db_data['orders'])}, users={len(db_data['users'])})",
                flush=True,
            )
            return
    except Exception as e:
        print(f"DB Load error: {e}", flush=True)

    backfill_users_from_orders()
    save_db()


def save_db() -> bool:
    global db_message_id, db_file_id, last_db_save_ts

    with db_lock:
        write_local_db()
        if not DB_CHANNEL_ID:
            return False

        payload = json.dumps(db_data, ensure_ascii=False, indent=2).encode("utf-8")
        caption = (
            f"🗄️ <b>Multi-Bot VIP JSON Database</b>\n"
            f"⚠️ <i>ဤဖိုင်ကို မဖျက်ပါနှင့် (Pin ထိုးရန်မလို)</i>\n"
            f"🤖 Bots: {len(bots)} | Master: {'🟢 Open' if db_data['bot_open'] else '🔴 Closed'}\n"
            f"👥 Customers: {len(db_data.get('users', {}))} | 🧾 Orders: {len(db_data['orders'])}\n"
            f"🕒 Updated: {now_mm_str()}"
        )

        new_file_id = None

        if db_message_id:
            try:
                bio = io.BytesIO(payload)
                bio.name = "kenbs_multi_db.json"
                bio.seek(0)
                res = primary_bot.edit_message_media(
                    media=InputMediaDocument(bio, caption=caption, parse_mode="HTML"),
                    chat_id=DB_CHANNEL_ID,
                    message_id=db_message_id,
                )
                if hasattr(res, "document") and res.document:
                    new_file_id = res.document.file_id
            except Exception as e:
                if "message is not modified" in str(e).lower():
                    last_db_save_ts = time.time()
                    return True
                print(f"Edit DB file failed, sending new file: {e}", flush=True)
                db_message_id = None

        if not db_message_id or not new_file_id:
            try:
                bio = io.BytesIO(payload)
                bio.name = "kenbs_multi_db.json"
                bio.seek(0)
                sent = primary_bot.send_document(
                    DB_CHANNEL_ID,
                    bio,
                    caption=caption,
                    parse_mode="HTML",
                    disable_notification=True,
                )
                db_message_id = sent.message_id
                new_file_id = sent.document.file_id
            except Exception as e:
                print(f"Send DB file error: {e}", flush=True)
                return False

        db_file_id = new_file_id
        last_db_save_ts = time.time()
        bio_text = f'{DB_BIO_PREFIX}{json.dumps({"m": db_message_id, "f": db_file_id}, separators=(",", ":"))}'
        try:
            primary_bot.set_chat_description(DB_CHANNEL_ID, bio_text)
        except Exception as e:
            if "not modified" not in str(e).lower():
                print(f"DB Bio update error: {e}", flush=True)
                return False
        return True


def find_order(order_id: str):
    target = order_id.strip().upper()
    for o in reversed(db_data.get("orders", [])):
        if str(o.get("order_id", "")).upper() == target:
            return o
    return None


def find_expense(exp_id: str):
    target = exp_id.strip().upper()
    for e in reversed(db_data.get("expenses", [])):
        if str(e.get("exp_id", "")).upper() == target:
            return e
    return None


def get_pending_orders():
    return [o for o in reversed(db_data.get("orders", [])) if o.get("status") == "pending"]


# ====================================================
# 4. MENU SCOPES (CUSTOMER VS ADMIN)
# ====================================================
CUSTOMER_COMMANDS = [
    BotCommand("start", "🏠 မူလမီနူး"),
    BotCommand("vip", "👑 ကျွန်ုပ်၏ VIP ဝင်ခွင့်များ"),
    BotCommand("pay", "🧾 ငွေလွှဲပြေစာ ပို့ရန်"),
    BotCommand("poster", "🖼️ ဇာတ်လမ်း Posters ပုံများ"),
    BotCommand("contact", "📞 ဆက်သွယ်ရန် Admin Account များ"),
]

ADMIN_COMMANDS = [
    BotCommand("admin", "🛠️ Admin ထိန်းချုပ်ခန်း"),
    BotCommand("report", "📊 အဝင်/အထွက် စာရင်းချုပ်"),
    BotCommand("find", "🔍 Customer ရှာဖွေရန်"),
    BotCommand("pending", "⏳ မစစ်ရသေးသော Slip များ"),
    BotCommand("export", "📥 Excel/CSV ဖိုင်ထုတ်ရန်"),
    BotCommand("settings", "⚙️ Bot Settings များစစ်ရန်"),
    BotCommand("start", "🏠 Customer မီနူးကြည့်ရန်"),
]


def ensure_admin_menu(bot_key: str, b: telebot.TeleBot, admin_id: int):
    pair = (bot_key, int(admin_id))
    if pair in admin_menu_synced:
        return
    try:
        b.set_my_commands(ADMIN_COMMANDS, scope=BotCommandScopeChat(chat_id=int(admin_id)))
        admin_menu_synced.add(pair)
    except Exception as e:
        print(f"[{bot_key}] Admin menu sync error ({admin_id}): {e}", flush=True)


# ====================================================
# 5. HELPERS, CREDITS, ONE-TIME WHITELIST & CUSTOMER UI
# ====================================================
def is_admin(user_id: int) -> bool:
    return int(user_id) in ADMIN_IDS


def notify_admins(bot_obj, text: str, reply_markup=None, parse_mode="HTML"):
    for aid in ADMIN_IDS:
        try:
            bot_obj.send_message(aid, text, parse_mode=parse_mode, reply_markup=reply_markup, disable_web_page_preview=True)
        except Exception as e:
            print(f"Admin notify error ({aid}): {e}", flush=True)


def get_user_display(user) -> str:
    full_name = f"{user.first_name or ''} {user.last_name or ''}".strip()
    safe_name = html.escape(full_name) if full_name else "Customer"
    if user.username:
        return f"{safe_name} (@{html.escape(user.username)})"
    return safe_name


def get_user_credits(user_id: int) -> int:
    return max(0, int(db_data.get("user_credits", {}).get(str(user_id), 0)))


def change_user_credits(user_id: int, delta: int) -> int:
    uid_s = str(user_id)
    cur = get_user_credits(user_id)
    new_val = max(0, cur + int(delta))
    db_data.setdefault("user_credits", {})[uid_s] = new_val
    return new_val


def get_user_whitelist(user_id: int) -> list:
    return list(db_data.get("user_whitelist", {}).get(str(user_id), []))


def grant_user_whitelist(user_id: int, tier_keys: list) -> list:
    uid_s = str(user_id)
    cur = set(db_data.setdefault("user_whitelist", {}).get(uid_s, []))
    for tk in tier_keys:
        if str(tk):
            cur.add(str(tk))
    ordered = sorted(cur, key=lambda x: int(x) if x.isdigit() else 999)
    db_data["user_whitelist"][uid_s] = ordered
    return ordered


def revoke_user_whitelist_tiers(user_id: int, tier_keys: list) -> list:
    uid_s = str(user_id)
    cur = set(db_data.setdefault("user_whitelist", {}).get(uid_s, []))
    for tk in tier_keys:
        cur.discard(str(tk))
    ordered = sorted(cur, key=lambda x: int(x) if x.isdigit() else 999)
    if ordered:
        db_data["user_whitelist"][uid_s] = ordered
    else:
        db_data["user_whitelist"].pop(uid_s, None)
    return ordered


def toggle_user_whitelist(user_id: int, tier_key: str) -> list:
    uid_s = str(user_id)
    cur = set(db_data.setdefault("user_whitelist", {}).get(uid_s, []))
    sk = str(tier_key)
    if sk in cur:
        cur.remove(sk)
    else:
        cur.add(sk)
    ordered = sorted(cur, key=lambda x: int(x) if x.isdigit() else 999)
    if ordered:
        db_data["user_whitelist"][uid_s] = ordered
    else:
        db_data["user_whitelist"].pop(uid_s, None)
    return ordered


def get_sorted_credit_keys():
    return sorted(
        db_data.get("credit_packages", {}).keys(),
        key=lambda k: (int(db_data["credit_packages"][k].get("credits", 1)), k),
    )


def get_sorted_pkg_keys():
    def sort_key(k):
        pkg = db_data["packages"].get(k, {})
        sk = str(k)
        is_up = bool(pkg.get("is_upgrade") or sk.startswith("up_"))
        if not is_up and sk.isdigit():
            return (0, int(sk), 0, sk)
        if not is_up:
            return (1, 0, 0, sk)
        m = re.match(r"^up_(\d+)_(\d+)$", sk)
        if m:
            return (2, int(m.group(1)), int(m.group(2)), sk)
        return (3, 0, 0, sk)

    return sorted(db_data["packages"].keys(), key=sort_key)


def get_sorted_tier_keys():
    return sorted(
        db_data.setdefault("tier_groups", copy.deepcopy(DEFAULT_TIER_GROUPS)).keys(),
        key=lambda k: int(k) if str(k).isdigit() else 999,
    )


def get_tier_value(tier_key: str) -> int:
    pkg = db_data.get("packages", {}).get(str(tier_key))
    if pkg:
        val = parse_ks(pkg.get("price", 0))
        if val > 0:
            return val
    tg = db_data.get("tier_groups", {}).get(str(tier_key), {})
    return parse_ks(tg.get("value", 0))


def get_standard_pkg_keys():
    return [k for k in get_sorted_pkg_keys() if not (db_data["packages"][k].get("is_upgrade") or str(k).startswith("up_"))]


def get_upgrade_pkg_keys(only_open: bool = False):
    keys = [k for k in get_sorted_pkg_keys() if (db_data["packages"][k].get("is_upgrade") or str(k).startswith("up_"))]
    if only_open:
        return [k for k in keys if db_data["packages"][k].get("open", True)]
    return keys


def collect_links_for_tiers(tier_keys: list) -> list:
    seen = set()
    result = []
    for tk in tier_keys:
        pkg = db_data.get("packages", {}).get(str(tk))
        if not pkg:
            continue
        for item in pkg.get("links", []):
            url = clean_url(item.get("url") or "")
            if url and url not in seen:
                seen.add(url)
                nm = item.get("name") or pkg.get("label") or f"{tk} Movies"
                result.append({"name": nm, "url": url})
    return result


def collect_links_for_package(pkg_key: str) -> list:
    pkg = db_data.get("packages", {}).get(str(pkg_key))
    if not pkg:
        return []
    direct = pkg.get("links") or []
    valid_direct = []
    seen = set()
    for item in direct:
        u = clean_url(item.get("url") or "")
        if u and u not in seen:
            seen.add(u)
            valid_direct.append({"name": item.get("name") or pkg.get("label") or "VIP Channel", "url": u})
    if valid_direct:
        return valid_direct
    return collect_links_for_tiers(pkg.get("grant_tiers") or default_grant_tiers(pkg_key))


def format_payments_block() -> str:
    payments = db_data.get("payments", [])
    if not payments:
        return "💳 <b>ငွေလွှဲရန်:</b> Admin Account များထံ ဆက်သွယ်မေးမြန်းပါ။"
    lines = ["💳 <b>ငွေလွှဲရန် အကောင့်များ</b> <i>(နံပါတ်ကို နှိပ်၍ Copy ကူးနိုင်သည်)</i>"]
    for p in payments:
        p_type = html.escape(p.get("type", "Payment"))
        p_num = html.escape(p.get("number", ""))
        p_name = html.escape(p.get("name", ""))
        lines.append(f"▫️ <b>{p_type}</b> — <code>{p_num}</code> ({p_name})")
    return "\n".join(lines)


def format_admin_accounts_inline(bot_key: str) -> str:
    accs = db_data.get("admin_accounts", [])
    if not accs:
        return f"@{bot_usernames.get(bot_key, 'VIP_Support')}"
    return " / ".join(html.escape(a["username"]) for a in accs if a.get("username"))


def make_upload_url(bot_key: str, user_id: int, user_name: str, pkg_key: str = "") -> str:
    params = {"bot": bot_key, "uid": str(user_id), "name": user_name or "Customer"}
    if pkg_key:
        params["pkg"] = str(pkg_key)
    return f"{BASE_URL}/miniapp/upload?{urlencode(params)}"


def make_poster_button(label="🖼️ 3. ဇာတ်လမ်း Posters ပုံများ", style="primary"):
    link = clean_url(db_data.get("poster_link") or DEFAULT_POSTER_LINK)
    if link:
        return StyledButton(label, url=link, style=style)
    return None


def make_movie_hub_button(label="🎬 1-Movie ဇာတ်ကားများ ရွေးချယ်ရန်", style="success"):
    hub = clean_url(db_data.get("movie_hub_link") or "")
    if hub:
        return StyledButton(label, url=hub, style=style)
    return make_poster_button(label, style=style)


def make_upload_button(bot_key: str, user_id: int, user_name: str, pkg_key: str = "", label: str = "🧾 ငွေလွှဲပြေစာ ပို့ရန်"):
    if BASE_URL.startswith("https://"):
        return StyledButton(
            label,
            web_app=WebAppInfo(url=make_upload_url(bot_key, user_id, user_name, pkg_key)),
            style="success",
        )
    return None


def get_customer_reply_kb(bot_key: str, user_id: int, user_name: str) -> ReplyKeyboardMarkup:
    kb = ReplyKeyboardMarkup(resize_keyboard=True, is_persistent=True)
    if BASE_URL.startswith("https://") and is_bot_open(bot_key):
        upload_key = KeyboardButton(
            text=BTN_UPLOAD,
            web_app=WebAppInfo(url=make_upload_url(bot_key, user_id, user_name)),
        )
    else:
        upload_key = KeyboardButton(text=BTN_UPLOAD)
    kb.row(KeyboardButton(text=BTN_HOME), upload_key)
    return kb


def build_welcome_message(bot_key: str, user) -> str:
    custom = (db_data.get("welcome_text") or "").strip()
    body = html.escape(custom) if custom else DEFAULT_WELCOME_TEXT
    cr = get_user_credits(user.id)
    wl = get_user_whitelist(user.id)

    status_bits = []
    if wl:
        status_bits.append(f"👑 မဝင်ရသေးသော VIP ဝင်ခွင့်: <b>{', '.join(f'{t}M' for t in wl)}</b>")
    if cr > 0:
        status_bits.append(f"🎟️ 1-Movie Credit: <b>{cr} Credits</b>")
    status_block = f"\n\n<blockquote>" + "\n".join(status_bits) + "</blockquote>" if status_bits else ""

    closed_banner = ""
    if not is_bot_open(bot_key):
        closed_banner = (
            "⚠️ <b>VIP Member လက်ခံခြင်း ခေတ္တယာယီပိတ်ထားပါသည်</b>\n"
            "<i>(ဇာတ်လမ်း Posters များနှင့် Admin Account များကို ဆက်လက်ကြည့်ရှုနိုင်ပါသည်)</i>\n\n"
        )
    return f"{closed_banner}{body}{status_block}"


def get_welcome_buttons(bot_key: str, user_id: int, user_name: str) -> InlineKeyboardMarkup:
    markup = InlineKeyboardMarkup(row_width=2)
    is_open = is_bot_open(bot_key) or is_admin(user_id)

    if is_open:
        markup.add(StyledButton("🎬 1. VIP MEMBER ဝင်ရန်", callback_data="menu_vip", style="primary"))
        markup.add(StyledButton("🔄 2. MEMBER ဟောင်းများ သက်တမ်းတိုးရန်", callback_data="menu_upgrades", style="primary"))
    else:
        markup.add(StyledButton("🔴 1. VIP MEMBER ဝင်ရန် (ယာယီပိတ်)", callback_data="bot_closed_notice", style="danger"))
        markup.add(StyledButton("🔴 2. သက်တမ်းတိုးရန် (ယာယီပိတ်)", callback_data="bot_closed_notice", style="danger"))

    poster_btn = make_poster_button("🖼️ 3. ဇာတ်လမ်း Posters ပုံများ", style="success" if not is_open else "primary")
    if poster_btn:
        markup.add(poster_btn)
    markup.add(StyledButton("📞 4. ဆက်သွယ်ရန် Admin Account များ", callback_data="menu_contacts", style="primary"))

    markup.add(StyledButton("👑 ကျွန်ုပ်၏ VIP ဝင်ခွင့်များ နှင့် Order မှတ်တမ်း", callback_data="my_orders", style="success"))
    if has_tutorial_video():
        markup.add(StyledButton("🎥 အသုံးပြုနည်း Video ကြည့်ရန်", callback_data="show_guide_video", style="primary"))
    return markup


def build_vip_menu_message(user_id: int) -> str:
    cr = get_user_credits(user_id)
    cr_note = f"\n🎟️ <b>သင့်လက်ကျန် 1-Movie Credit:</b> <b>{cr} Credits</b>" if cr > 0 else ""
    lines = ["✦ <b>VIP MEMBER ဝင်ရန်</b> ✦\n\n<blockquote>"]
    lines.append("🎟️ <b>1 Movie (Credit စနစ်)</b> — 1,000 / 2,000 / 3,000 Ks")
    for k in get_standard_pkg_keys():
        pkg = db_data["packages"][k]
        st = "" if pkg.get("open", True) else " <i>(ယာယီပိတ်)</i>"
        lines.append(f"👑 <b>{html.escape(pkg['label'])}</b> — <b>{html.escape(pkg['price'])}</b>{st}")
    lines.append("</blockquote>" + cr_note)
    lines.append(f"\n{VIP_ONE_TIME_WARNING}")
    lines.append("\n👇 မိမိဝယ်ယူလိုသော Package ကို နှိပ်ရွေးပေးပါ-")
    return "\n".join(lines)


def get_vip_menu_buttons(user_id: int) -> InlineKeyboardMarkup:
    markup = InlineKeyboardMarkup(row_width=1)
    if any(v.get("open", True) for v in db_data.get("credit_packages", {}).values()):
        markup.add(StyledButton("🎟️ 1 Movie Credit ဝယ်ရန် (1,000 / 2,000 / 3,000)", callback_data="menu_credits", style="success"))

    for k in get_standard_pkg_keys():
        pkg = db_data["packages"][k]
        if pkg.get("open", True):
            markup.add(StyledButton(f"👑 {pkg['label']} — {pkg['price']}", callback_data=f"pkg_{k}", style="primary"))
        else:
            markup.add(StyledButton(f"🔴 {pkg['label']} — {pkg['price']} (ယာယီပိတ်)", callback_data=f"pkg_{k}", style="danger"))

    markup.add(StyledButton("🔙 မူလမီနူးသို့", callback_data="menu_main", style="danger"))
    return markup


def build_credits_menu_message(user_id: int) -> str:
    cr = get_user_credits(user_id)
    lines = [
        "✦ <b>1-Movie Credit ဝယ်ယူရန်</b> ✦\n",
        "<blockquote>",
        "Credit ၁ ခုလျှင် ကြိုက်နှစ်သက်ရာ ဇာတ်ကား ၁ ကား ဝင်ရောက်ကြည့်ရှုနိုင်ပါသည်။\n",
    ]
    for ck in get_sorted_credit_keys():
        cp = db_data["credit_packages"][ck]
        if cp.get("open", True):
            lines.append(f"▫️ <b>{html.escape(cp['price'])}</b> → <b>{cp['credits']} Credit{'s' if cp['credits'] > 1 else ''}</b> ({cp['credits']} ကား)")
    lines.append(f"\n🎟️ လက်ရှိလက်ကျန် Credit: <b>{cr} Credits</b>")
    lines.append("</blockquote>\n")
    lines.append(CREDIT_USE_WARNING)
    lines.append("\n👇 ဝယ်ယူလိုသော Credit အတွဲကို ရွေးချယ်ပေးပါ-")
    return "\n".join(lines)


def get_credits_menu_buttons() -> InlineKeyboardMarkup:
    markup = InlineKeyboardMarkup(row_width=1)
    for ck in get_sorted_credit_keys():
        cp = db_data["credit_packages"][ck]
        if cp.get("open", True):
            markup.add(StyledButton(f"🎟️ {cp['label']} — {cp['price']}", callback_data=f"cr_{ck}", style="primary"))
    markup.add(StyledButton("🔙 VIP မီနူးသို့", callback_data="menu_vip", style="danger"))
    return markup


def build_upgrade_list_message() -> str:
    open_ups = get_upgrade_pkg_keys(only_open=True)
    lines = [
        f"▫️ {html.escape(db_data['packages'][k]['label'])} — <b>{html.escape(db_data['packages'][k]['price'])}</b>"
        for k in open_ups
    ]
    list_block = "\n".join(lines) if lines else "လက်ရှိတွင် ဖွင့်ထားသော သက်တမ်းတိုး Package မရှိသေးပါ။"
    return (
        f"✦ <b>MEMBER ဟောင်းများ သက်တမ်းတိုး / Upgrade ရန်</b> ✦\n\n"
        f"<blockquote>{list_block}</blockquote>\n\n"
        f"{VIP_ONE_TIME_WARNING}\n\n"
        f"🔒 <i>Member ဟောင်း မှန်ကန်မှုကို Admin မှ စစ်ဆေးအတည်ပြုပေးပါမည်။</i>\n"
        f"👇 သက်တမ်းတိုးလိုသော အဆင့်ကို ရွေးချယ်ပေးပါ-"
    )


def get_upgrade_menu_buttons() -> InlineKeyboardMarkup:
    markup = InlineKeyboardMarkup(row_width=1)
    for k in get_upgrade_pkg_keys(only_open=True):
        pkg = db_data["packages"][k]
        markup.add(StyledButton(f"{pkg['label']} — {pkg['price']}", callback_data=f"pkg_{k}", style="primary"))
    markup.add(StyledButton("🔙 မူလမီနူးသို့", callback_data="menu_main", style="danger"))
    return markup


def build_contacts_screen(bot_key: str):
    accs = db_data.get("admin_accounts", [])
    markup = InlineKeyboardMarkup(row_width=1)
    lines = ["✦ <b>ဆက်သွယ်ရန် Admin Account များ</b> ✦\n"]
    if not accs:
        lines.append("<blockquote>Admin Account မထည့်ရသေးပါ။</blockquote>")
    else:
        lines.append("<blockquote>အောက်ပါ Admin Account များကို နှိပ်၍ တိုက်ရိုက်စာပို့ ဆက်သွယ်မေးမြန်းနိုင်ပါသည် ခင်ဗျာ 🙏</blockquote>")
        for a in accs:
            un = a.get("username", "").strip()
            role = a.get("role", "").strip()
            btn_lbl = f"💬 {un} — {role}" if role else f"💬 {un}"
            url = un if un.startswith("http") else f"https://t.me/{un.lstrip('@')}"
            markup.add(StyledButton(btn_lbl, url=url, style="primary"))
    markup.add(StyledButton("🔙 မူလမီနူးသို့", callback_data="menu_main", style="danger"))
    return "\n".join(lines), markup


def build_my_vip_access(bot_key: str, user_id: int, user_name: str):
    cr = get_user_credits(user_id)
    wl = get_user_whitelist(user_id)
    wl_txt = ", ".join(f"{t}M" for t in wl) if wl else "မရှိသေးပါ (သို့) ဝင်ရောက်ပြီးစီး"
    vip_links = collect_links_for_tiers(wl) if wl else []

    my_orders = [
        o for o in reversed(db_data.get("orders", []))
        if int(o.get("user_id") or 0) == int(user_id) and o.get("status") != "deleted"
    ][:6]

    lines = [
        "✦ <b>ကျွန်ုပ်၏ VIP ဝင်ခွင့်များ</b> ✦\n",
        "<blockquote>",
        f"👑 <b>မဝင်ရသေးသော VIP ဝင်ခွင့်:</b> <b>{html.escape(wl_txt)}</b>",
        f"🎟️ <b>လက်ကျန် 1-Movie Credit:</b> <b>{cr} Credits</b>",
        "</blockquote>",
    ]

    if vip_links or cr > 0:
        lines.append("\n👇 Admin အတည်ပြုပြီးသား ဝင်ရောက်ခွင့်များကို အောက်ပါခလုတ်များမှ ဝင်ရောက်နိုင်ပါသည်။")
        if vip_links:
            lines.append(f"\n{VIP_ONE_TIME_WARNING}")
        if cr > 0:
            lines.append(f"\n{CREDIT_USE_WARNING}")
    else:
        lines.append("\n<i>လက်ရှိတွင် မဝင်ရသေးသော VIP ဝင်ခွင့် မရှိပါ။ VIP Package ဝယ်ယူအတည်ပြုပြီးသည်နှင့် ဤနေရာတွင် ပေါ်လာပါမည်။</i>")

    if my_orders:
        status_map = {
            "pending": "⏳ Admin စစ်ဆေးနေဆဲ",
            "approved": "✅ အတည်ပြုပြီး",
            "rejected": "❌ ပြန်လည်ပေးပို့ရန်",
        }
        lines.append("\n🧾 <b>Order မှတ်တမ်း (နောက်ဆုံး ၆ ခု)</b>")
        for i, o in enumerate(my_orders, 1):
            st = status_map.get(o.get("status"), o.get("status", "-"))
            tx = f" | Tx: <code>{html.escape(o['tx_id'])}</code>" if o.get("tx_id") else ""
            lines.append(
                f"{i}. <code>{html.escape(o.get('order_id', '-'))}</code> — <b>{html.escape(o.get('package_label', ''))}</b> ({fmt_ks(o.get('amount', 0))})\n"
                f"   └ {st}{tx}"
            )

    kb = InlineKeyboardMarkup(row_width=1)
    for item in vip_links:
        kb.add(StyledButton(f"🔗 {item['name']} ဝင်ရောက်ရန်", url=item["url"], style="success"))

    if cr > 0:
        hub_btn = make_movie_hub_button(f"🎬 1-Movie ဇာတ်ကားများ ရွေးချယ်ရန် ({cr} Cr)", style="success")
        if hub_btn:
            kb.add(hub_btn)

    if is_bot_open(bot_key):
        up_btn = make_upload_button(bot_key, user_id, user_name, label="🧾 ငွေလွှဲပြေစာ အသစ်ပို့ရန်")
        if up_btn:
            kb.add(up_btn)
    kb.add(StyledButton("🔙 မူလမီနူးသို့", callback_data="menu_main", style="danger"))
    return "\n".join(lines), kb


def build_guide_message(bot_key: str) -> str:
    return (
        f"✦ <b>VIP Member ဝင်ယူပုံ အဆင့်ဆင့်</b> ✦\n\n"
        f"1️⃣ <b>VIP MEMBER ဝင်ရန်</b> (သို့) <b>သက်တမ်းတိုးရန်</b> မှ နှစ်သက်ရာ Package ကို ရွေးချယ်ပါ။\n"
        f"2️⃣ ငွေလွှဲပြီး <b>«🧾 ငွေလွှဲပြေစာ ပို့ရန်»</b> မှတစ်ဆင့် မူရင်းပြေစာပုံနှင့် Transaction ID ကို ပေးပို့ပါ။\n"
        f"3️⃣ Admin Team မှ စစ်ဆေးအတည်ပြုပြီးသည်နှင့် VIP Channel ဝင်ရောက်ခွင့် Link များကို ပေးပို့ပေးပါမည်။\n\n"
        f"{VIP_ONE_TIME_WARNING}\n\n"
        f"📞 <b>ဆက်သွယ်ရန်:</b> {format_admin_accounts_inline(bot_key)}"
    )


def get_order_action_buttons(order: dict) -> InlineKeyboardMarkup:
    oid = order["order_id"]
    amt = int(order.get("amount", 0))
    is_credit = bool(order.get("is_credit"))
    if is_credit:
        cr_cnt = int(order.get("credits_amount") or 1)
        acc_label = f"✅ Approve ({fmt_ks(amt)} → +{cr_cnt} Credits)"
    else:
        grants = order.get("grant_tiers") or []
        g_txt = "+".join(f"{t}M" for t in grants) if grants else "VIP"
        acc_label = f"✅ Approve ({fmt_ks(amt)} → {g_txt} + Link)"

    markup = InlineKeyboardMarkup(row_width=1)
    markup.add(
        StyledButton(acc_label, callback_data=f"ord:acc:{oid}", style="success"),
        StyledButton("✏️ ငွေပြင်ပြီး Approve လုပ်မည်", callback_data=f"ord:edit:{oid}", style="primary"),
        StyledButton("⚠️ Slip ပြန်ပို့ခိုင်းမည် (Reject)", callback_data=f"ord:rej:{oid}", style="danger"),
    )
    return markup


def get_edit_amount_buttons(order_id: str) -> InlineKeyboardMarkup:
    presets = {1000, 2000, 3000, 4000, 5000, 6000, 8000}
    for pkg in db_data["packages"].values():
        val = parse_ks(pkg.get("price", 0))
        if val > 0:
            presets.add(val)
    sorted_amts = sorted(presets)
    markup = InlineKeyboardMarkup(row_width=2)
    row_btns = [StyledButton(f"💰 {fmt_ks(a)}", callback_data=f"ord:setamt:{order_id}:{a}", style="success") for a in sorted_amts]
    for i in range(0, len(row_btns), 2):
        markup.add(*row_btns[i:i + 2])
    markup.add(StyledButton("✍️ ငွေပမာဏ ကိုယ်တိုင်ရိုက်ထည့်မည်", callback_data=f"ord:custom:{order_id}", style="primary"))
    markup.add(StyledButton("🔙 နောက်ပြန်သွားမည်", callback_data=f"ord:back:{order_id}", style="danger"))
    return markup


def extract_target_user_id(reply_msg):
    if getattr(reply_msg, "forward_from", None):
        return reply_msg.forward_from.id
    forigin = getattr(reply_msg, "forward_origin", None)
    if forigin and getattr(forigin, "sender_user", None):
        return forigin.sender_user.id
    text_to_search = reply_msg.text or reply_msg.caption or ""
    for pattern in (r"User ID:\s*(\d+)", r"🆔\s*(\d+)"):
        match = re.search(pattern, text_to_search)
        if match:
            return int(match.group(1))
    return None


def extract_forwarded_sender_name(msg) -> str:
    if getattr(msg, "forward_sender_name", None):
        return str(msg.forward_sender_name).strip()
    forigin = getattr(msg, "forward_origin", None)
    if forigin and getattr(forigin, "sender_user_name", None):
        return str(forigin.sender_user_name).strip()
    return ""


def extract_forwarded_chat(message):
    fchat = getattr(message, "forward_from_chat", None)
    if fchat:
        return fchat.id, (getattr(fchat, "title", "") or "")
    forigin = getattr(message, "forward_origin", None)
    if forigin:
        ch = getattr(forigin, "chat", None)
        if ch:
            return ch.id, (getattr(ch, "title", "") or "")
    return None, ""


# ====================================================
# 6. TIER MEMBERSHIP SNAPSHOT & ONE-TIME JOIN HELPERS
# ====================================================
def check_user_in_chat(chat_id: int, user_id: int) -> bool:
    for b_inst in bots.values():
        try:
            member = b_inst.get_chat_member(chat_id, user_id)
            st = getattr(member, "status", "")
            if st in ("creator", "administrator", "member"):
                return True
            if st == "restricted" and getattr(member, "is_member", True):
                return True
            return False
        except Exception:
            continue
    return False


def find_tier_by_chat_id(chat_id):
    if not chat_id:
        return None
    for tk in get_sorted_tier_keys():
        tg = db_data.get("tier_groups", {}).get(tk) or {}
        if tg.get("chat_id") and int(tg["chat_id"]) == int(chat_id):
            return {
                "key": str(tk),
                "label": tg.get("label") or f"{tk}M",
                "slot": tg.get("slot") or f"{tk} Movies",
                "value": get_tier_value(tk),
            }
    return None


def is_movie_hub_chat(chat_id) -> bool:
    hub_cid = db_data.get("movie_hub_chat_id")
    if not hub_cid or not chat_id:
        return False
    return int(hub_cid) == int(chat_id)


def get_user_tier_membership(user_id: int):
    matched = []
    if not user_id:
        return matched, None
    tiers = db_data.get("tier_groups", {})
    for tk in get_sorted_tier_keys():
        tg = tiers.get(tk) or {}
        cid = tg.get("chat_id")
        if not cid:
            continue
        if check_user_in_chat(cid, user_id):
            matched.append({
                "key": str(tk),
                "label": tg.get("label") or f"{tk}M",
                "title": tg.get("title") or tg.get("slot") or f"{tk} Movies",
                "value": get_tier_value(tk),
            })
    highest = matched[-1] if matched else None
    return matched, highest


def is_user_authorized_for_tier(user_id: int, target_tier_key: str) -> bool:
    return str(target_tier_key) in get_user_whitelist(user_id)


def try_approve_join_request(preferred_bot, chat_id: int, user_id: int) -> bool:
    tried = set()
    for b_inst in [preferred_bot] + list(bots.values()):
        if id(b_inst) in tried:
            continue
        tried.add(id(b_inst))
        try:
            b_inst.approve_chat_join_request(chat_id, user_id)
            return True
        except Exception as e:
            if "USER_ALREADY_PARTICIPANT" in str(e):
                return True
            continue
    return False


def try_decline_join_request(preferred_bot, chat_id: int, user_id: int) -> bool:
    tried = set()
    for b_inst in [preferred_bot] + list(bots.values()):
        if id(b_inst) in tried:
            continue
        tried.add(id(b_inst))
        try:
            b_inst.decline_chat_join_request(chat_id, user_id)
            return True
        except Exception:
            continue
    return False


def sync_join_request_messages(jr_entry: dict, status_line: str):
    for m in jr_entry.get("tracked_msgs", []):
        b = bots.get(m.get("bot_key"))
        if not b:
            continue
        try:
            b.edit_message_text(
                f"{m['text']}\n\n{status_line}",
                chat_id=m["chat_id"],
                message_id=m["message_id"],
                parse_mode="HTML",
                reply_markup=None,
            )
        except Exception as e:
            if "message is not modified" not in str(e).lower():
                print(f"Sync JR msg error: {e}", flush=True)


def cleanup_old_join_requests():
    now_ts = time.time()
    stale = [k for k, v in join_requests.items() if now_ts - v.get("ts", 0) > 86400]
    for k in stale:
        join_requests.pop(k, None)


# ====================================================
# 7. ORDER APPROVE (TAP-TO-COPY DELETE + WARNINGS) & REJECT
# ====================================================
def unlock_order_locks(order: dict):
    oid = order.get("order_id")
    slip_hash = order.get("slip_hash")
    if slip_hash and slip_hash in db_data.get("used_slips", {}):
        if db_data["used_slips"][slip_hash].get("order_id") == oid:
            del db_data["used_slips"][slip_hash]
    tx_norm = normalize_tx_id(order.get("tx_id") or "")
    if tx_norm and tx_norm in db_data.get("used_tx_ids", {}):
        if db_data["used_tx_ids"][tx_norm].get("order_id") == oid:
            del db_data["used_tx_ids"][tx_norm]


def sync_order_messages(order: dict, status_line: str):
    base_cap = order.get("base_caption") or ""
    new_cap = f"{base_cap}\n\n{status_line}"
    for m in order.get("tracked_msgs", []):
        b = bots.get(m.get("bot_key")) or primary_bot
        cid = m.get("chat_id")
        mid = m.get("message_id")
        if not cid or not mid:
            continue
        try:
            if m.get("is_text"):
                b.edit_message_text(new_cap, chat_id=cid, message_id=mid, parse_mode="HTML", reply_markup=None)
            else:
                b.edit_message_caption(caption=new_cap, chat_id=cid, message_id=mid, parse_mode="HTML", reply_markup=None)
        except Exception as e:
            if "message is not modified" not in str(e).lower():
                print(f"Sync order msg error ({cid}/{mid}): {e}", flush=True)


def send_whitelist_links_to_customer(cust_bot, user_id: int, pkg_label: str, order_id: str, final_amount: int, links: list):
    kb = InlineKeyboardMarkup(row_width=1)
    for item in links:
        url = clean_url(item.get("url") or "")
        if url:
            kb.add(StyledButton(f"🔗 {item.get('name') or 'VIP Channel'} ဝင်ရောက်ရန်", url=url, style="success"))
    kb.add(StyledButton("👑 ကျွန်ုပ်၏ VIP ဝင်ခွင့်များ ကြည့်ရန်", callback_data="my_orders", style="primary"))

    link_note = (
        "ဝယ်ယူအားပေးမှုအတွက် အထူးကျေးဇူးတင်ရှိပါသည် 🙏\n"
        "အောက်ပါ VIP Channel Link များမှတစ်ဆင့် Request ပေးပို့၍ ဝင်ရောက်ကြည့်ရှုနိုင်ပါပြီ။\n\n"
        f"{VIP_ONE_TIME_WARNING}"
        if len(kb.keyboard) > 1
        else "📢 Admin Team မှ VIP Channel Link ကို ဆက်လက်ပေးပို့ပေးပါမည် ခင်ဗျာ 🙏"
    )
    cust_bot.send_message(
        user_id,
        f"✨ <b>VIP Member အတည်ပြုပြီးစီးပါပြီ</b>\n\n"
        f"<blockquote>"
        f"🧾 <b>Order ID:</b> <code>{order_id}</code>\n"
        f"👑 <b>Package:</b> {html.escape(pkg_label)}\n"
        f"💰 <b>အတည်ပြုငွေ:</b> <b>{fmt_ks(final_amount)}</b>"
        f"</blockquote>\n\n"
        f"{link_note}",
        parse_mode="HTML",
        reply_markup=kb,
        disable_web_page_preview=True,
    )


def finalize_order_approve(order: dict, final_amount: int, admin_user, call=None, caller_bot=None):
    is_credit = bool(order.get("is_credit"))
    credits_to_add = int(order.get("credits_amount") or 0)
    grants = list(order.get("grant_tiers") or [])
    new_credit_bal = 0

    with order_lock:
        if order.get("status") != "pending":
            if call and caller_bot:
                caller_bot.answer_callback_query(
                    call.id,
                    f"⚠️ ဤ Order ကို {order.get('status')} လုပ်ပြီးသားဖြစ်ပါသည်။",
                    show_alert=True,
                )
            return False

        order["amount"] = int(final_amount)
        order["status"] = "approved"
        order["approved_date"] = today_mm_str()
        order["handled_by"] = admin_user.id
        order["handled_at"] = now_mm_str()

        uid = int(order.get("user_id") or 0)
        if uid:
            if is_credit and credits_to_add > 0:
                new_credit_bal = change_user_credits(uid, credits_to_add)
            elif grants:
                grant_user_whitelist(uid, grants)
        save_db()

    admin_name = f"{admin_user.first_name or ''} {admin_user.last_name or ''}".strip() or "Admin"
    extra_tag = f" [+{credits_to_add} Credits]" if is_credit else (f" [1-Time Whitelist: {','.join(grants)}M]" if grants else "")
    status_line = (
        f"✅ <b>APPROVED ({fmt_ks(final_amount)})</b>{extra_tag} by {html.escape(admin_name)} ({order['handled_at']})\n"
        f"🗑️ မှားနှိပ်မိပါက ဖျက်ရန် (နှိပ် Copy): <code>/delorder {order['order_id']}</code>"
    )
    sync_order_messages(order, status_line)

    cust_bot = bots.get(order.get("bot_key")) or primary_bot
    uid = int(order.get("user_id") or 0)
    if uid:
        try:
            if is_credit:
                kb = InlineKeyboardMarkup(row_width=1)
                hub_btn = make_movie_hub_button("🎬 1-Movie ဇာတ်ကားများ ရွေးချယ်ရန်", style="success")
                if hub_btn:
                    kb.add(hub_btn)
                kb.add(StyledButton("👑 ကျွန်ုပ်၏ VIP ဝင်ခွင့်များ ကြည့်ရန်", callback_data="my_orders", style="primary"))
                cust_bot.send_message(
                    uid,
                    f"✨ <b>1-Movie Credit ထည့်သွင်းအတည်ပြုပြီးပါပြီ</b>\n\n"
                    f"<blockquote>"
                    f"🧾 <b>Order ID:</b> <code>{order['order_id']}</code>\n"
                    f"💰 <b>အတည်ပြုငွေ:</b> <b>{fmt_ks(final_amount)}</b>\n"
                    f"🎟️ <b>ထည့်သွင်းပြီး Credit:</b> <b>+{credits_to_add} Credits</b>\n"
                    f"🎟️ <b>စုစုပေါင်း လက်ကျန်:</b> <b>{new_credit_bal} Credits</b>"
                    f"</blockquote>\n\n"
                    f"ဝယ်ယူအားပေးမှုအတွက် အထူးကျေးဇူးတင်ရှိပါသည် 🙏\n"
                    f"အောက်ပါ 1-Movie Channel မှတစ်ဆင့် ကြိုက်နှစ်သက်ရာ ဇာတ်ကားကို ရွေးချယ် Request ပေးပို့နိုင်ပါပြီ။\n\n"
                    f"{CREDIT_USE_WARNING}",
                    parse_mode="HTML",
                    reply_markup=kb,
                )
            else:
                links = collect_links_for_package(order.get("package_key") or "")
                send_whitelist_links_to_customer(cust_bot, uid, order.get("package_label", "VIP"), order["order_id"], final_amount, links)
        except Exception as e:
            print(f"Approve DM error: {e}", flush=True)

    if call and caller_bot:
        toast = f"✅ +{credits_to_add} Credits + Main Channel Link ပို့ပြီးပါပြီ!" if is_credit else f"✅ {fmt_ks(final_amount)} ဖြင့် Approve + Link ပို့ပြီးပါပြီ!"
        caller_bot.answer_callback_query(call.id, toast, show_alert=True)
    return True


def finalize_order_reject(order: dict, admin_user, call=None, caller_bot=None):
    with order_lock:
        if order.get("status") != "pending":
            if call and caller_bot:
                caller_bot.answer_callback_query(
                    call.id,
                    f"⚠️ ဤ Order ကို {order.get('status')} လုပ်ပြီးသားဖြစ်ပါသည်။",
                    show_alert=True,
                )
            return False

        order["status"] = "rejected"
        order["handled_by"] = admin_user.id
        order["handled_at"] = now_mm_str()
        unlock_order_locks(order)
        save_db()

    admin_name = f"{admin_user.first_name or ''} {admin_user.last_name or ''}".strip() or "Admin"
    status_line = f"❌ <b>REJECTED</b> by {html.escape(admin_name)} ({order['handled_at']}) <i>[Slip & TxID Lock ပြန်ဖွင့်ပြီး]</i>"
    sync_order_messages(order, status_line)

    cust_bot = bots.get(order.get("bot_key")) or primary_bot
    if order.get("user_id"):
        try:
            cust_bot.send_message(
                order["user_id"],
                "⚠️ <b>Admin Team မှ အကြောင်းကြားစာ</b>\n\n"
                "လူကြီးမင်း ပေးပို့ထားသော ငွေလွှဲပြေစာကို စစ်ဆေးရာတွင် အချက်အလက် မပြည့်စုံခြင်း (သို့မဟုတ်) "
                "Package / ပြေစာနံပါတ် ကိုက်ညီမှု မရှိခြင်းကြောင့် အတည်ပြုနိုင်ခြင်း မရှိသေးပါ။\n\n"
                "📌 <b>«🧾 ငွေလွှဲပြေစာ ပို့ရန်»</b> မှတစ်ဆင့် မူရင်းပြေစာပုံအပြည့်အစုံဖြင့် ပြန်လည်ပေးပို့ပေးပါရန် မေတ္တာရပ်ခံအပ်ပါသည် 🙏",
                parse_mode="HTML",
            )
        except Exception as e:
            print(f"Reject DM error: {e}", flush=True)

    if call and caller_bot:
        caller_bot.answer_callback_query(call.id, "⚠️ Reject လုပ်ပြီး Slip/TxID Lock ပြန်ဖွင့်ပေးလိုက်ပါပြီ!", show_alert=True)
    return True


# ====================================================
# 8. TUTORIAL VIDEO MULTI-BOT HELPER
# ====================================================
def get_tutorial_video_bytes():
    if LOCAL_VIDEO_FILE.exists():
        try:
            return LOCAL_VIDEO_FILE.read_bytes()
        except Exception:
            pass
    file_ids = (db_data.get("tutorial_video") or {}).get("file_ids") or {}
    for bk, fid in file_ids.items():
        b_src = bots.get(bk)
        if not b_src or not fid:
            continue
        try:
            finfo = b_src.get_file(fid)
            raw = b_src.download_file(finfo.file_path)
            try:
                LOCAL_VIDEO_FILE.write_bytes(raw)
            except Exception:
                pass
            return raw
        except Exception as e:
            print(f"Download tutorial video via {bk} failed: {e}", flush=True)
    return None


def send_tutorial_video(bot_key: str, b: telebot.TeleBot, chat_id: int, caption: str, reply_markup=None) -> bool:
    tv = db_data.setdefault("tutorial_video", {"file_ids": {}, "updated_at": ""})
    file_ids = tv.setdefault("file_ids", {})
    cached_fid = file_ids.get(bot_key)
    if cached_fid:
        try:
            b.send_video(chat_id, cached_fid, caption=caption, parse_mode="HTML", reply_markup=reply_markup)
            return True
        except Exception as e:
            print(f"[{bot_key}] Cached tutorial video failed: {e}", flush=True)

    raw_bytes = get_tutorial_video_bytes()
    if not raw_bytes:
        return False
    try:
        bio = io.BytesIO(raw_bytes)
        bio.name = "vip_guide.mp4"
        sent = b.send_video(chat_id, bio, caption=caption, parse_mode="HTML", reply_markup=reply_markup)
        if sent and sent.video:
            file_ids[bot_key] = sent.video.file_id
            save_db()
        return True
    except Exception as e:
        print(f"[{bot_key}] Send tutorial video bytes failed: {e}", flush=True)
        return False


# ====================================================
# 9. CASHFLOW (INCOME / EXPENSE) DATE-RANGE REPORT & CSV
# ====================================================
def resolve_date_range(mode: str, custom_start: str = "", custom_end: str = ""):
    today = now_mm().date()
    if mode == "today":
        s = today.strftime("%Y-%m-%d")
        return s, s, f"ယနေ့ ({s})"
    if mode == "yesterday":
        y = (today - timedelta(days=1)).strftime("%Y-%m-%d")
        return y, y, f"မနေ့က ({y})"
    if mode == "7d":
        s = (today - timedelta(days=6)).strftime("%Y-%m-%d")
        e = today.strftime("%Y-%m-%d")
        return s, e, f"၇ ရက်စာ ({s} မှ {e})"
    if mode == "month":
        s = today.replace(day=1).strftime("%Y-%m-%d")
        e = today.strftime("%Y-%m-%d")
        return s, e, f"ယခုလ ({today.strftime('%Y-%m')})"
    if mode == "prev_month":
        first_this = today.replace(day=1)
        last_prev = first_this - timedelta(days=1)
        first_prev = last_prev.replace(day=1)
        return first_prev.strftime("%Y-%m-%d"), last_prev.strftime("%Y-%m-%d"), f"ပြီးခဲ့တဲ့လ ({last_prev.strftime('%Y-%m')})"
    if mode == "all":
        return "all", "all", "စုစုပေါင်း (All Time)"
    s = custom_start.strip()
    e = (custom_end or custom_start).strip()
    if s > e:
        s, e = e, s
    return s, e, f"{s} မှ {e}"


def date_in_range(d_str: str, start_s: str, end_s: str) -> bool:
    if start_s == "all" or end_s == "all":
        return True
    if not d_str or len(d_str) < 10:
        return False
    return start_s <= d_str[:10] <= end_s


def build_cashflow_report_text(start_s: str, end_s: str, label: str) -> str:
    inc_sum = inc_cnt = 0
    exp_sum = exp_cnt = 0
    bot_breakdown = {}
    pkg_breakdown = {}
    exp_items = []

    for o in db_data.get("orders", []):
        if o.get("status") != "approved":
            continue
        o_date = o.get("approved_date") or o.get("date") or ""
        if not date_in_range(o_date, start_s, end_s):
            continue
        amt = int(o.get("amount", 0))
        inc_sum += amt
        inc_cnt += 1

        b_name = o.get("bot_username") or o.get("bot_key") or "Bot"
        bs = bot_breakdown.setdefault(b_name, {"cnt": 0, "sum": 0})
        bs["cnt"] += 1
        bs["sum"] += amt

        lbl = o.get("package_label") or "Other"
        ps = pkg_breakdown.setdefault(lbl, {"cnt": 0, "sum": 0})
        ps["cnt"] += 1
        ps["sum"] += amt

    for ex in db_data.get("expenses", []):
        if ex.get("status") == "deleted":
            continue
        e_date = ex.get("date") or ""
        if not date_in_range(e_date, start_s, end_s):
            continue
        amt = int(ex.get("amount", 0))
        exp_sum += amt
        exp_cnt += 1
        exp_items.append(ex)

    net_profit = inc_sum - exp_sum
    bot_lines = [
        f"• {'' if bn in ('Manual/Direct', 'External/Direct') else '@'}{html.escape(bn)}: {st['cnt']} ဦး – <b>{fmt_ks(st['sum'])}</b>"
        for bn, st in sorted(bot_breakdown.items(), key=lambda x: x[1]["sum"], reverse=True)
    ]
    bot_block = "\n".join(bot_lines) if bot_lines else "• အဝင်စာရင်း မရှိသေးပါ"

    pkg_lines = [
        f"• {html.escape(lbl)}: {st['cnt']} ဦး – <b>{fmt_ks(st['sum'])}</b>"
        for lbl, st in sorted(pkg_breakdown.items(), key=lambda x: x[1]["sum"], reverse=True)
    ][:12]
    pkg_block = "\n".join(pkg_lines) if pkg_lines else "• မရှိသေးပါ"

    exp_lines = [
        f"• {html.escape(ex.get('date', ''))}: {html.escape(ex.get('reason', '-'))} – <b>{fmt_ks(ex.get('amount', 0))}</b> (<code>{html.escape(ex.get('exp_id', ''))}</code>)"
        for ex in reversed(exp_items[-10:])
    ]
    exp_block = "\n".join(exp_lines) if exp_lines else "• အထွက် / Refund စာရင်း မရှိပါ"

    return (
        f"📊 <b>VIP အဝင်/အထွက် စာရင်းချုပ်</b>\n"
        f"📅 <b>ကာလ:</b> {html.escape(label)}\n\n"
        f"<blockquote>"
        f"🟢 <b>စုစုပေါင်းအဝင် (Sales):</b> {inc_cnt} ဦး – <b>{fmt_ks(inc_sum)}</b>\n"
        f"🔴 <b>စုစုပေါင်းအထွက် (Expense/Refund):</b> {exp_cnt} ကြိမ် – <b>{fmt_ks(exp_sum)}</b>\n"
        f"💰 <b>အသားတင်လက်ကျန် (Net):</b> <b>{fmt_ks(net_profit)}</b>"
        f"</blockquote>\n\n"
        f"🤖 <b>Source / Bot အလိုက် အဝင်:</b>\n{bot_block}\n\n"
        f"📦 <b>Package အလိုက် အဝင်:</b>\n{pkg_block}\n\n"
        f"📤 <b>အထွက် / Refund မှတ်တမ်းများ (နောက်ဆုံး ၁၀ ခု):</b>\n{exp_block}"
    )


def build_report_kb(start_s: str, end_s: str) -> InlineKeyboardMarkup:
    kb = InlineKeyboardMarkup(row_width=3)
    kb.row(
        StyledButton("ယနေ့", callback_data="adm:rep:today", style="primary"),
        StyledButton("မနေ့က", callback_data="adm:rep:yesterday", style="primary"),
        StyledButton("၇ ရက်စာ", callback_data="adm:rep:7d", style="primary"),
    )
    kb.row(
        StyledButton("ယခုလ", callback_data="adm:rep:month", style="primary"),
        StyledButton("ပြီးခဲ့တဲ့လ", callback_data="adm:rep:prev_month", style="primary"),
        StyledButton("စုစုပေါင်း", callback_data="adm:rep:all", style="primary"),
    )
    kb.add(StyledButton("📅 ရက်စွဲအပိုင်းအခြား ရွေးကြည့်မည်", callback_data="adm:rep_custom", style="primary"))
    kb.add(StyledButton("➖ အထွက် / Refund စာရင်းထည့်မည်", callback_data="adm:add_expense", style="danger"))
    kb.add(StyledButton("📥 ဤရက်စွဲ Excel/CSV ဖိုင်ထုတ်မည်", callback_data=f"adm:export_range:{start_s}:{end_s}", style="success"))
    kb.add(StyledButton("🔙 Admin Menu", callback_data="adm:main", style="danger"))
    return kb


def build_csv_export(start_s: str = "", end_s: str = ""):
    if not start_s:
        start_s, end_s, _ = resolve_date_range("month")
    elif start_s == "all":
        end_s = "all"
    elif not end_s:
        end_s = start_s

    sale_rows = []
    inc_sum = 0
    for o in db_data.get("orders", []):
        if o.get("status") != "approved":
            continue
        o_date = o.get("approved_date") or o.get("date") or ""
        if not date_in_range(o_date, start_s, end_s):
            continue
        amt = int(o.get("amount", 0))
        inc_sum += amt
        sale_rows.append([
            "INCOME", o_date, o.get("created_at_str", ""), o.get("order_id", ""),
            o.get("bot_username") or o.get("bot_key") or "",
            o.get("user_name", ""), f"@{o['username']}" if o.get("username") else "",
            str(o.get("user_id", "")), o.get("package_label", ""), o.get("tx_id", ""), amt, o.get("note", ""),
        ])

    exp_rows = []
    exp_sum = 0
    for ex in db_data.get("expenses", []):
        if ex.get("status") == "deleted":
            continue
        e_date = ex.get("date") or ""
        if not date_in_range(e_date, start_s, end_s):
            continue
        amt = int(ex.get("amount", 0))
        exp_sum += amt
        exp_rows.append([
            "EXPENSE", e_date, ex.get("created_at_str", ""), ex.get("exp_id", ""),
            "Expense/Refund", "", "", "", ex.get("reason", ""), "", -amt, "",
        ])

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Type", "Date", "Time", "ID", "Source/Bot", "Customer Name", "Username", "User ID", "Package / Reason", "TxID", "Amount (Ks)", "Note"])
    writer.writerows(sale_rows)
    if exp_rows:
        writer.writerow([])
        writer.writerows(exp_rows)
    writer.writerow([])
    writer.writerow(["TOTAL INCOME", "", f"{len(sale_rows)} Orders", "", "", "", "", "", "", "", inc_sum, ""])
    writer.writerow(["TOTAL EXPENSE", "", f"{len(exp_rows)} Items", "", "", "", "", "", "", "", -exp_sum, ""])
    writer.writerow(["NET PROFIT", "", "", "", "", "", "", "", "", "", inc_sum - exp_sum, ""])

    tag = "all" if start_s == "all" else f"{start_s}_to_{end_s}"
    return buf.getvalue().encode("utf-8-sig"), f"vip_cashflow_{tag}.csv", len(sale_rows), inc_sum, exp_sum


# ====================================================
# 10. WEB SERVER (MINI APP + INITDATA HMAC + SNAPSHOT)
# ====================================================
def verify_telegram_webapp_init_data(init_data: str, bot_token: str):
    if not init_data or not bot_token:
        return None, None
    try:
        parsed = dict(parse_qsl(init_data, keep_blank_values=True))
        recv_hash = parsed.pop("hash", "")
        if not recv_hash:
            return False, None
        data_check = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
        secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
        calc_hash = hmac.new(secret_key, data_check.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calc_hash, recv_hash):
            return False, None
        user_json = parsed.get("user")
        return True, (json.loads(user_json) if user_json else None)
    except Exception:
        return False, None


@app.route("/", methods=["GET", "HEAD"])
@app.route("/health", methods=["GET", "HEAD"])
def health():
    names = ", ".join(f"@{u}" for u in bot_usernames.values())
    return f"Multi-Bot VIP ({names}) is alive! ({now_mm_str()})", 200


@app.route("/miniapp/upload")
def miniapp_upload():
    html_path = BASE_DIR / "upload.html"
    if html_path.exists():
        return send_file(html_path)
    return "upload.html ဖိုင် မတွေ့ပါ။", 404


@app.route("/api/upload-config")
def api_upload_config():
    bot_key = (request.args.get("bot") or PRIMARY_BOT_KEY).strip()
    if bot_key not in bots:
        bot_key = PRIMARY_BOT_KEY

    items = []
    for k in get_standard_pkg_keys():
        pkg = db_data["packages"][k]
        items.append({
            "key": str(k),
            "category": "vip",
            "label": pkg.get("label", f"{k} Movies"),
            "price": pkg.get("price", ""),
            "unit_price": parse_ks(pkg.get("price", 0)),
            "open": bool(pkg.get("open", True)),
        })

    for ck in get_sorted_credit_keys():
        cp = db_data["credit_packages"][ck]
        if cp.get("open", True):
            items.append({
                "key": str(ck),
                "category": "credit",
                "label": cp.get("label", f"{cp['credits']} Credit"),
                "price": cp.get("price", ""),
                "unit_price": parse_ks(cp.get("price", 0)),
                "open": True,
            })

    for uk in get_upgrade_pkg_keys(only_open=True):
        pkg = db_data["packages"][uk]
        items.append({
            "key": str(uk),
            "category": "up",
            "label": pkg.get("label", uk),
            "price": pkg.get("price", ""),
            "unit_price": parse_ks(pkg.get("price", 0)),
            "open": True,
        })

    return jsonify({
        "bot_open": is_bot_open(bot_key),
        "bot_username": bot_usernames.get(bot_key, ""),
        "payments": db_data.get("payments", []),
        "items": items,
    })


@app.route("/api/upload-slip", methods=["POST"])
def api_upload_slip():
    bot_key = (request.form.get("bot_key") or PRIMARY_BOT_KEY).strip()
    if bot_key not in bots:
        bot_key = PRIMARY_BOT_KEY

    if not is_bot_open(bot_key):
        return jsonify({"ok": False, "error": "VIP Member လက်ခံခြင်း ခေတ္တယာယီပိတ်ထားပါသည်။"}), 503

    init_data = (request.form.get("init_data") or "").strip()
    verified_user = None
    if init_data:
        ok_sig, v_user = verify_telegram_webapp_init_data(init_data, BOT_TOKENS.get(bot_key, ""))
        if ok_sig is False:
            return jsonify({"ok": False, "error": "Telegram အတည်ပြုချက် မမှန်ကန်ပါ။ မူလစာမျက်နှာမှ ပြန်လည်ဖွင့်ပေးပါ။"}), 403
        verified_user = v_user

    slip_file = request.files.get("slip")
    if not slip_file:
        return jsonify({"ok": False, "error": "ငွေလွှဲပြေစာပုံ ရွေးချယ်ပေးပါ။"}), 400
    image_bytes = slip_file.read()
    if not image_bytes:
        return jsonify({"ok": False, "error": "ပုံဖိုင် ဖတ်မရပါ။ ပြန်ရွေးပေးပါ။"}), 400

    if verified_user and verified_user.get("id"):
        user_id = int(verified_user["id"])
        user_name = f"{verified_user.get('first_name', '')} {verified_user.get('last_name', '')}".strip() or "Customer"
        username = (verified_user.get("username") or "").strip()
    else:
        raw_uid = (request.form.get("user_id") or "").strip()
        if not raw_uid.isdigit():
            return jsonify({"ok": False, "error": "Telegram User ID မရရှိပါ။ မူလစာမျက်နှာမှ ပြန်လည်ဖွင့်ပေးပါ။"}), 400
        user_id = int(raw_uid)
        user_name = (request.form.get("user_name") or "Customer").strip()
        username = (request.form.get("username") or "").strip()

    track_user_raw(user_id, user_name, username, bot_key, force_save=False)

    tx_norm = normalize_tx_id(request.form.get("tx_id") or "")
    if len(re.sub(r"[^0-9]", "", tx_norm)) < 4:
        return jsonify({"ok": False, "error": "ငွေလွှဲပြေစာနံပါတ် နောက်ဆုံး ၆ လုံး (Transaction ID) မှန်ကန်စွာ ထည့်ပေးပါ။"}), 400

    pkg_key = (request.form.get("package") or "").strip()
    note = (request.form.get("note") or "").strip()

    is_credit = False
    is_upgrade = False
    credits_amount = 0
    grant_tiers = []

    if pkg_key in db_data.get("credit_packages", {}):
        cp = db_data["credit_packages"][pkg_key]
        if not cp.get("open", True):
            return jsonify({"ok": False, "error": "ဤ Credit Package ကို ယာယီပိတ်ထားပါသည်။"}), 400
        is_credit = True
        credits_amount = int(cp.get("credits") or 1)
        pkg_label = f"1 Movie – {cp.get('label', f'{credits_amount} Credits')}"
        amount_ks = parse_ks(cp.get("price", 0))
    elif pkg_key in db_data.get("packages", {}):
        pkg = db_data["packages"][pkg_key]
        if not pkg.get("open", True):
            return jsonify({"ok": False, "error": "ရွေးချယ်ထားသော Package ကို ယာယီပိတ်ထားပါသည်။"}), 400
        is_upgrade = bool(pkg.get("is_upgrade") or pkg_key.startswith("up_"))
        pkg_label = pkg.get("label", f"{pkg_key} Movies")
        amount_ks = parse_ks(pkg.get("price", 0))
        grant_tiers = list(pkg.get("grant_tiers") or default_grant_tiers(pkg_key))
    else:
        return jsonify({"ok": False, "error": "ရွေးချယ်ထားသော Package မတွေ့ပါ။"}), 400

    matched_tiers, _ = get_user_tier_membership(user_id)
    snapshot_tier_keys = [t["key"] for t in matched_tiers]
    snapshot_labels = [t["label"] for t in matched_tiers]
    cur_wl = get_user_whitelist(user_id)

    if is_credit:
        snap_line = f"🎟️ <b>လက်ရှိ Credit:</b> {get_user_credits(user_id)} Credits"
    elif is_upgrade:
        req_from = default_from_tier(pkg_key)
        if req_from and (req_from in snapshot_tier_keys or req_from in cur_wl):
            snap_line = f"🏅 <b>Snapshot စစ်ဆေးချက်:</b> ✅ <code>{req_from}M</code> Member ဟောင်း မှန်ကန်သည်"
        elif snapshot_labels:
            snap_line = f"🏅 <b>Snapshot စစ်ဆေးချက်:</b> ⚠️ ရှိပြီးသား: {', '.join(snapshot_labels)} <i>(လိုအပ်: {req_from}M)</i>"
        else:
            snap_line = f"🏅 <b>Snapshot စစ်ဆေးချက်:</b> ⚠️ Group ဟောင်းထဲ မတွေ့ပါ <i>(သေချာစစ်ပါ)</i>"
    else:
        snap_txt = ", ".join(snapshot_labels) if snapshot_labels else "မန်ဘာအသစ် (Group မရှိသေး)"
        snap_line = f"🏅 <b>Snapshot (ပြေစာတင်ချိန်):</b> {html.escape(snap_txt)}"

    slip_hash = hashlib.sha256(image_bytes).hexdigest()
    now_str = now_mm_str()

    with order_lock:
        used_slips = db_data.setdefault("used_slips", {})
        used_tx_ids = db_data.setdefault("used_tx_ids", {})

        prev_slip = used_slips.get(slip_hash)
        if prev_slip:
            return jsonify({"ok": False, "error": f"ဤငွေလွှဲပြေစာပုံကို ယခင်က အသုံးပြုပြီးသား ဖြစ်နေပါသည် ({prev_slip.get('time', '')})။"}), 409

        prev_tx = used_tx_ids.get(tx_norm)
        if prev_tx:
            return jsonify({"ok": False, "error": f"ပြေစာနံပါတ် ({tx_norm}) ကို ယခင်က အသုံးပြုပြီးသား ဖြစ်နေပါသည် ({prev_tx.get('time', '')})။"}), 409

        order_id = f"ORD-{now_mm().strftime('%m%d')}-{secrets.token_hex(2).upper()}"
        lock_meta = {
            "order_id": order_id,
            "bot_key": bot_key,
            "user": user_name,
            "user_id": user_id,
            "package": pkg_label,
            "time": now_str,
        }
        used_slips[slip_hash] = lock_meta
        used_tx_ids[tx_norm] = lock_meta
        if len(used_slips) > 5000:
            for old_k in list(used_slips.keys())[:-5000]:
                del used_slips[old_k]
        if len(used_tx_ids) > 5000:
            for old_k in list(used_tx_ids.keys())[:-5000]:
                del used_tx_ids[old_k]

    active_bot = bots[bot_key]
    active_bot_name = bot_usernames.get(bot_key, bot_key)
    uname_part = f" (@{html.escape(username)})" if username else ""
    safe_note = html.escape(note) if note else "-"

    base_caption = (
        f"🧾 <b>Payment Slip – </b><code>{order_id}</code>\n"
        f"🤖 <b>Bot:</b> @{html.escape(active_bot_name)}\n\n"
        f"<blockquote>"
        f"👤 <b>Customer:</b> {html.escape(user_name)}{uname_part}\n"
        f"🆔 <b>User ID:</b> <code>{user_id}</code>\n"
        f"🎬 <b>Package:</b> {html.escape(pkg_label)}\n"
        f"💰 <b>တကယ်လွှဲငွေ:</b> <b>{fmt_ks(amount_ks)}</b>\n"
        f"🔢 <b>TxID:</b> <code>{html.escape(tx_norm)}</code>\n"
        f"{snap_line}\n"
        f"📝 <b>မှတ်ချက်:</b> {safe_note}\n"
        f"🕒 <b>အချိန်:</b> {now_str}"
        f"</blockquote>"
    )

    order_record = {
        "order_id": order_id,
        "bot_key": bot_key,
        "bot_username": active_bot_name,
        "user_id": user_id,
        "user_name": user_name,
        "username": username,
        "package_key": pkg_key,
        "package_label": pkg_label,
        "is_credit": is_credit,
        "is_upgrade": is_upgrade,
        "credits_amount": credits_amount,
        "grant_tiers": grant_tiers,
        "snapshot_tiers": snapshot_tier_keys,
        "amount": amount_ks,
        "tx_id": tx_norm,
        "note": note,
        "slip_hash": slip_hash,
        "photo_file_ids": {},
        "status": "pending",
        "date": today_mm_str(),
        "approved_date": "",
        "created_at_str": now_str,
        "base_caption": base_caption,
        "tracked_msgs": [],
    }

    action_kb = get_order_action_buttons(order_record)

    if SLIP_ARCHIVE_CHANNEL_ID:
        try:
            bio = io.BytesIO(image_bytes)
            bio.name = f"{order_id}.jpg"
            sent_ch = primary_bot.send_photo(
                SLIP_ARCHIVE_CHANNEL_ID,
                bio,
                caption=base_caption,
                parse_mode="HTML",
                reply_markup=action_kb,
            )
            if sent_ch and sent_ch.photo:
                order_record["photo_file_ids"][PRIMARY_BOT_KEY] = sent_ch.photo[-1].file_id
            order_record["tracked_msgs"].append({
                "bot_key": PRIMARY_BOT_KEY,
                "chat_id": SLIP_ARCHIVE_CHANNEL_ID,
                "message_id": sent_ch.message_id,
                "is_text": False,
            })
        except Exception as e:
            print(f"Slip Channel send error: {e}", flush=True)

    cached_fid = None
    for aid in ADMIN_IDS:
        try:
            if cached_fid:
                sent_dm = active_bot.send_photo(aid, cached_fid, caption=base_caption, parse_mode="HTML", reply_markup=action_kb)
            else:
                bio = io.BytesIO(image_bytes)
                bio.name = f"{order_id}.jpg"
                sent_dm = active_bot.send_photo(aid, bio, caption=base_caption, parse_mode="HTML", reply_markup=action_kb)
                if sent_dm and sent_dm.photo:
                    cached_fid = sent_dm.photo[-1].file_id
                    order_record["photo_file_ids"][bot_key] = cached_fid
            order_record["tracked_msgs"].append({
                "bot_key": bot_key,
                "chat_id": aid,
                "message_id": sent_dm.message_id,
                "is_text": False,
            })
        except Exception as e:
            print(f"Admin DM slip send error ({aid}): {e}", flush=True)

    with order_lock:
        db_data.setdefault("orders", []).append(order_record)
        if len(db_data["orders"]) > 5000:
            db_data["orders"] = db_data["orders"][-5000:]
    save_db()

    try:
        active_bot.send_message(
            user_id,
            f"📩 <b>ငွေလွှဲပြေစာ လက်ခံရရှိပါပြီ</b>\n\n"
            f"<blockquote>"
            f"🧾 <b>Order ID:</b> <code>{order_id}</code>\n"
            f"🎬 <b>Package:</b> {html.escape(pkg_label)} ({fmt_ks(amount_ks)})\n"
            f"🔢 <b>TxID:</b> <code>{html.escape(tx_norm)}</code>"
            f"</blockquote>\n\n"
            f"လူကြီးမင်း၏ ငွေလွှဲပြေစာနှင့် Transaction နံပါတ်ကို Admin Team မှ သေချာစွာ စစ်ဆေးအတည်ပြုပေးနေပါသည်။ "
            f"စစ်ဆေးပြီးစီးသည်နှင့် VIP ဝင်ရောက်ခွင့်ကို ပေးပို့ပေးပါမည် ခင်ဗျာ 🙏\n\n"
            f"🔒 <i>(မှတ်ချက် — ပြေစာအတု သို့မဟုတ် အသုံးပြုပြီးသား ပြေစာများအား လုံးဝလက်ခံမည်မဟုတ်ပါ။)</i>",
            parse_mode="HTML",
        )
    except Exception as e:
        print(f"Customer confirm DM error: {e}", flush=True)

    return jsonify({"ok": True, "order_id": order_id})


def run_web():
    app.run(host="0.0.0.0", port=PORT, threaded=True, use_reloader=False)


def keep_awake_loop():
    time.sleep(20)
    if not BASE_URL.startswith("https://"):
        keep_awake_info["status"] = "⚠️ BASE_URL မထည့်ရသေးပါ"
        return
    ping_url = f"{BASE_URL}/health"
    while True:
        try:
            req = urllib.request.Request(ping_url, headers={"User-Agent": "KenBS-MultiBot/1.0"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                keep_awake_info["count"] += 1
                keep_awake_info["last_ping"] = now_mm_str()
                keep_awake_info["status"] = f"🟢 OK (HTTP {resp.status})"
            time.sleep(KEEP_AWAKE_SECONDS)
        except Exception as e:
            keep_awake_info["status"] = "⚠️ Retry နေသည်"
            print(f"Keep-Awake error: {e}", flush=True)
            time.sleep(30)


# ====================================================
# 11. ADMIN PANEL, CRM PROFILE CARD & SMART SEARCH
# ====================================================
def build_admin_dashboard_text(bot_key: str) -> str:
    pend_cnt = len(get_pending_orders())
    cust_cnt = len(db_data.get("users", {}))
    bot_st = "🟢 ဖွင့်" if db_data.get("bot_open", True) else "🔴 ပိတ်"
    ad_st = "🟢 ဖွင့်" if db_data.get("auto_decline", True) else "🔴 ပိတ်"
    return (
        f"🛠️ <b>Admin ထိန်းချုပ်ခန်း (@{html.escape(bot_usernames.get(bot_key, bot_key))})</b>\n\n"
        f"<blockquote>"
        f"🤖 Active Bots: <b>{len(bots)}</b> | 👥 မှတ်တမ်းဝင် Customer: <b>{cust_cnt} ဦး</b>\n"
        f"⏳ မစစ်ရသေးသော Slip: <b>{pend_cnt} ခု</b> | 🔌 Bot: <b>{bot_st}</b> | 🛡️ Auto-Decline: <b>{ad_st}</b>\n"
        f"📌 Commands: /report, /find, /pending, /export, /addsale, /addexpense, /delorder, /settings"
        f"</blockquote>"
    )


def build_admin_main_kb() -> InlineKeyboardMarkup:
    bot_on = db_data.get("bot_open", True)
    ad_on = db_data.get("auto_decline", True)
    pend_cnt = len(get_pending_orders())

    markup = InlineKeyboardMarkup(row_width=2)
    markup.add(StyledButton(f"⏳ မစစ်ရသေးသော Slip များ ({pend_cnt})", callback_data="adm:pending", style="danger" if pend_cnt > 0 else "primary"))
    markup.add(StyledButton("🎟️ Credit နှင့် Whitelist စီမံရန် (DM ဝယ်သူများ)", callback_data="adm:user_access_prompt", style="success"))
    markup.add(StyledButton("💰 အဝင်/အထွက် Date-Range စာရင်းနှင့် Export", callback_data="adm:rep:month", style="success"))
    markup.row(
        StyledButton("➕ အပြင်ပြေစာ", callback_data="adm:add_ext_slip", style="success"),
        StyledButton("🔍 Customer ရှာ", callback_data="adm:find_prompt", style="primary"),
    )
    markup.row(
        StyledButton(f"🤖 Bot: {'🟢 ဖွင့်' if bot_on else '🔴 ပိတ်'}", callback_data="adm:toggle_bot", style="success" if bot_on else "danger"),
        StyledButton(f"🛡️ Auto-Decline: {'🟢' if ad_on else '🔴'}", callback_data="adm:toggle_auto_decline", style="success" if ad_on else "danger"),
    )
    markup.add(StyledButton("🎛️ Bot တစ်ကောင်ချင်း အဖွင့် / အပိတ်", callback_data="adm:menu_bot_toggles", style="primary"))
    markup.add(StyledButton("📦 VIP Package & 1-Movie Credit ပြင်ရန်", callback_data="adm:menu_vip_admin", style="primary"))
    markup.add(StyledButton("🔄 သက်တမ်းတိုး Upgrade ပြင်ရန်", callback_data="adm:menu_up_admin", style="primary"))
    markup.add(StyledButton("🏅 Tier Group ID များ ချိတ်ဆက်ရန် (P.1 / P.2 / P.3)", callback_data="adm:menu_tiers", style="primary"))
    markup.row(
        StyledButton("💳 ငွေလွှဲအကောင့်", callback_data="adm:menu_pays", style="primary"),
        StyledButton("📞 Admin Accounts", callback_data="adm:menu_admins", style="primary"),
    )
    markup.row(
        StyledButton("📝 Welcome စာသား", callback_data="adm:menu_welcome", style="primary"),
        StyledButton("🖼️ Poster Link", callback_data="adm:edit_poster_link", style="primary"),
    )
    markup.row(
        StyledButton("🎥 Guide Video", callback_data="adm:menu_video", style="primary"),
        StyledButton("📊 Settings", callback_data="adm:status", style="primary"),
    )
    return markup


def build_cancel_kb() -> InlineKeyboardMarkup:
    markup = InlineKeyboardMarkup(row_width=1)
    markup.add(StyledButton("❌ ပယ်ဖျက်မည်", callback_data="adm:cancel", style="danger"))
    return markup


def build_user_access_card(target_uid: int):
    u_rec = db_data.get("users", {}).get(str(target_uid)) or {}
    u_name = html.escape(u_rec.get("name") or "Customer")
    u_un = f" (@{html.escape(u_rec['username'])})" if u_rec.get("username") else ""

    cr = get_user_credits(target_uid)
    wl = get_user_whitelist(target_uid)
    wl_txt = ", ".join(f"{t}M" for t in wl) if wl else "မရှိသေးပါ"
    matched, _ = get_user_tier_membership(target_uid)
    in_grp_txt = ", ".join(t["label"] for t in matched) if matched else "မရှိသေးပါ"

    text = (
        f"🎟️ <b>Customer ဝင်ခွင့်နှင့် Credit စီမံခန်း</b>\n\n"
        f"<blockquote>"
        f"👤 <b>Customer:</b> {u_name}{u_un}\n"
        f"🆔 <b>User ID:</b> <code>{target_uid}</code>\n"
        f"🎟️ <b>လက်ကျန် 1-Movie Credit:</b> <b>{cr} Credits</b>\n"
        f"✅ <b>မဝင်ရသေးသော Whitelist (1-Time):</b> {html.escape(wl_txt)}\n"
        f"🏅 <b>လက်ရှိဝင်ပြီး Group များ:</b> {html.escape(in_grp_txt)}"
        f"</blockquote>"
    )

    kb = InlineKeyboardMarkup(row_width=4)
    kb.row(
        StyledButton("+1 Cr", callback_data=f"adm:ucr:{target_uid}:1", style="success"),
        StyledButton("+3 Cr", callback_data=f"adm:ucr:{target_uid}:3", style="success"),
        StyledButton("+5 Cr", callback_data=f"adm:ucr:{target_uid}:5", style="success"),
        StyledButton("-1 Cr", callback_data=f"adm:ucr:{target_uid}:-1", style="danger"),
    )
    tier_btns = []
    for tk in get_sorted_tier_keys():
        is_on = str(tk) in wl
        icon = "✅" if is_on else "➕"
        tier_btns.append(StyledButton(f"{icon} {tk}M", callback_data=f"adm:uwl:{target_uid}:{tk}", style="success" if is_on else "primary"))
    for i in range(0, len(tier_btns), 3):
        kb.row(*tier_btns[i:i + 3])

    kb.add(StyledButton("🔗 ခွင့်ပြုပြီး Link များ Customer ဆီ ပို့ပေးမည်", callback_data=f"adm:usendlinks:{target_uid}", style="primary"))
    kb.add(StyledButton("🔍 Customer Profile အပြည့်အစုံ ကြည့်မည်", callback_data=f"adm:uprof:{target_uid}", style="primary"))
    kb.add(StyledButton("🗑️ Whitelist အားလုံး ဖျက်မည်", callback_data=f"adm:uwlclear:{target_uid}", style="danger"))
    kb.add(StyledButton("🔙 Admin Menu", callback_data="adm:main", style="primary"))
    return text, kb


def build_customer_profile_card(target_uid: int):
    """Customer တစ်ဦးချင်းစီ၏ စာစဝင်ရက်၊ ငွေလွှဲမှတ်တမ်း၊ VIP Group နှင့် Credit အသုံးပြုမှတ်တမ်း အပြည့်အစုံ"""
    uid = int(target_uid)
    uid_s = str(uid)
    u_rec = db_data.get("users", {}).get(uid_s) or {}

    u_orders = [
        o for o in reversed(db_data.get("orders", []))
        if int(o.get("user_id") or 0) == uid
    ]
    approved_orders = [o for o in u_orders if o.get("status") == "approved"]
    total_spent = sum(int(o.get("amount", 0)) for o in approved_orders)

    pkg_counts = {}
    for o in approved_orders:
        pl = o.get("package_label") or "VIP"
        pkg_counts[pl] = pkg_counts.get(pl, 0) + 1
    pkg_summary = (
        ", ".join(f"{lbl}" + (f" ×{cnt}" if cnt > 1 else "") for lbl, cnt in pkg_counts.items())
        if pkg_counts else "မဝယ်ယူရသေးပါ"
    )

    name = u_rec.get("name") or (u_orders[0].get("user_name") if u_orders else "Customer")
    uname = u_rec.get("username") or (u_orders[0].get("username") if u_orders else "")
    uname_part = f" (@{html.escape(uname)})" if uname else ""

    past_bits = []
    if u_rec.get("past_names"):
        past_bits.append("အမည်ဟောင်း: " + ", ".join(html.escape(x) for x in u_rec["past_names"][-3:]))
    if u_rec.get("past_usernames"):
        past_bits.append("Username ဟောင်း: " + ", ".join(f"@{html.escape(x)}" for x in u_rec["past_usernames"][-3:]))
    past_line = f"\n🏷️ <i>{' | '.join(past_bits)}</i>" if past_bits else ""

    first_seen = u_rec.get("first_seen") or (u_orders[-1].get("created_at_str") if u_orders else "မှတ်တမ်းမရှိသေး")
    first_bot = f" (@{html.escape(u_rec['first_bot'])})" if u_rec.get("first_bot") else ""
    last_seen = u_rec.get("last_seen") or (u_orders[0].get("created_at_str") if u_orders else "-")
    seen_cnt = u_rec.get("seen_count") or (len(u_orders) if u_orders else 0)
    seen_suffix = f" (အကြိမ်ရေ: {seen_cnt})" if seen_cnt else ""

    matched_tiers, _ = get_user_tier_membership(uid)
    tier_str = ", ".join(t["label"] for t in matched_tiers) if matched_tiers else "မရှိသေးပါ"
    wl = get_user_whitelist(uid)
    wl_str = ", ".join(f"{t}M" for t in wl) if wl else "မရှိပါ"
    cr = get_user_credits(uid)

    lines = [
        "🔍 <b>Customer Profile (CRM)</b>\n",
        "<blockquote>",
        f"👤 <b>နာမည်:</b> {html.escape(name)}{uname_part}{past_line}",
        f"🆔 <b>User ID:</b> <code>{uid}</code>",
        f"📅 <b>စာစဝင်ရက်:</b> <code>{html.escape(first_seen)}</code>{first_bot}",
        f"🕒 <b>နောက်ဆုံးဝင်ရက်:</b> <code>{html.escape(last_seen)}</code>{seen_suffix}",
        "",
        f"🏅 <b>လက်ရှိ VIP Groups (Live):</b> <b>{html.escape(tier_str)}</b>",
        f"✅ <b>မဝင်ရသေး Whitelist (1-Time):</b> {html.escape(wl_str)}",
        f"🎟️ <b>လက်ကျန် 1-Movie Credit:</b> <b>{cr} Credits</b>",
        f"💰 <b>စုစုပေါင်းလွှဲငွေ (Approved):</b> <b>{fmt_ks(total_spent)}</b> ({len(approved_orders)} ကြိမ်)",
        f"📦 <b>ဝယ်ယူဖူးသမျှ:</b> {html.escape(pkg_summary)}",
        "</blockquote>",
    ]

    if not u_orders:
        lines.append("\n🧾 <b>ငွေလွှဲမှတ်တမ်း:</b> ပြေစာတင်ထားခြင်း မရှိသေးပါ။")
    else:
        st_icon = {"approved": "✅", "pending": "⏳", "rejected": "❌", "deleted": "🗑️"}
        lines.append(f"\n🧾 <b>ငွေလွှဲမှတ်တမ်း ({len(u_orders)} ခု — နောက်ဆုံး ၁၀ ခုပြသည်):</b>")
        for i, o in enumerate(u_orders[:10], 1):
            ic = st_icon.get(o.get("status"), "•")
            dt = o.get("created_at_str") or o.get("date") or "-"
            tx = f" | Tx: <code>{html.escape(o['tx_id'])}</code>" if o.get("tx_id") else ""
            lines.append(
                f"{i}. {ic} <code>{html.escape(dt)}</code> — <b>{html.escape(o.get('package_label', ''))}</b> | "
                f"<b>{fmt_ks(o.get('amount', 0))}</b>{tx} (<code>{html.escape(o.get('order_id', '-'))}</code>)"
            )

    act_log = list(reversed(u_rec.get("activity_log") or []))
    if act_log:
        lines.append(f"\n🎬 <b>Channel / Credit အသုံးပြုမှတ်တမ်း (နောက်ဆုံး {min(10, len(act_log))} ခု):</b>")
        for a in act_log[:10]:
            lines.append(
                f"• <code>{html.escape(a.get('time', '-'))}</code> — {html.escape(a.get('detail', ''))} "
                f"<b>{html.escape(a.get('title', ''))}</b>"
            )

    lines.append("\n💡 <i>(ဤစာကို Reply ထောက်ပြီး ထို Customer ဆီ စာ/ပုံ တိုက်ရိုက်ပို့နိုင်သည်)</i>")

    kb = InlineKeyboardMarkup(row_width=1)
    kb.add(
        StyledButton("🎟️ Credit / Whitelist တန်းစီမံရန်", callback_data=f"adm:open_uaccess:{uid}", style="success"),
        StyledButton("🔄 Live Group အခြေအနေ ပြန်စစ်မည်", callback_data=f"adm:uprof_refresh:{uid}", style="primary"),
        StyledButton("🔙 Admin Menu", callback_data="adm:main", style="danger"),
    )
    return "\n".join(lines), kb


def build_customer_search_response(query: str):
    """Smart Search: User ID, @username, Name (Space မရွေး), Order ID, TxID ဖြင့် ရှာဖွေသည်။"""
    raw_q = (query or "").strip()
    if not raw_q:
        return "⚠️ ရှာဖွေလိုသော Customer နာမည်၊ @username၊ User ID၊ Order ID (သို့) TxID ကို ရိုက်ထည့်ပါ။", None

    q_low = raw_q.lower()
    q_no_at = q_low.lstrip("@")
    q_compact = compact_text(q_no_at)
    q_tx = normalize_tx_id(raw_q).lower()

    # 1) Direct numeric User ID -> Open Profile immediately
    if raw_q.isdigit() and len(raw_q) >= 5:
        return build_customer_profile_card(int(raw_q))

    matched_uids = []
    seen_uids = set()
    orphan_orders = []

    def add_uid(u_id):
        if u_id and int(u_id) not in seen_uids:
            seen_uids.add(int(u_id))
            matched_uids.append(int(u_id))

    # 2) Search in CRM `users` directory (current + past names/usernames)
    for uid_s, u in reversed(list(db_data.get("users", {}).items())):
        hay_list = [
            uid_s,
            u.get("name") or "",
            u.get("username") or "",
            *(u.get("past_names") or []),
            *(u.get("past_usernames") or []),
        ]
        hit = False
        for item in hay_list:
            s_low = str(item).lower()
            if not s_low:
                continue
            if q_low in s_low or q_no_at in s_low or (q_compact and q_compact in compact_text(item)):
                hit = True
                break
        if hit:
            add_uid(int(uid_s))

    # 3) Search in `orders` (Order ID, TxID, Name, Username, User ID)
    for o in reversed(db_data.get("orders", [])):
        fields = [
            str(o.get("user_name") or ""),
            str(o.get("username") or ""),
            str(o.get("user_id") or ""),
            str(o.get("order_id") or ""),
            str(o.get("tx_id") or ""),
        ]
        hit = False
        for f in fields:
            fl = f.lower()
            if not fl:
                continue
            if q_low in fl or q_no_at in fl or (q_compact and q_compact in compact_text(f)):
                hit = True
                break
        if not hit and q_tx and q_tx in normalize_tx_id(o.get("tx_id") or "").lower():
            hit = True

        if hit:
            uid_val = int(o.get("user_id") or 0)
            if uid_val:
                add_uid(uid_val)
            else:
                orphan_orders.append(o)

    # 4) Exact single customer match -> Show full Profile Card
    if len(matched_uids) == 1 and not orphan_orders:
        return build_customer_profile_card(matched_uids[0])

    # 5) Multiple customers matched -> Show clickable picker buttons
    if matched_uids:
        lines = [
            f"🔍 <b>ရှာဖွေမှုရလဒ်:</b> <code>{html.escape(raw_q)}</code>",
            f"👥 တွေ့ရှိသူ <b>{len(matched_uids)} ဦး</b> — အသေးစိတ်ကြည့်လိုသူကို နှိပ်ရွေးပါ👇",
        ]
        kb = InlineKeyboardMarkup(row_width=1)
        for uid in matched_uids[:15]:
            u_rec = db_data.get("users", {}).get(str(uid)) or {}
            u_ords = [o for o in db_data.get("orders", []) if int(o.get("user_id") or 0) == uid and o.get("status") == "approved"]
            u_sum = sum(int(o.get("amount", 0)) for o in u_ords)
            nm = u_rec.get("name") or (u_ords[-1].get("user_name") if u_ords else f"ID {uid}")
            un = f" @{u_rec['username']}" if u_rec.get("username") else ""
            cr = get_user_credits(uid)
            cr_tag = f" | {cr}Cr" if cr > 0 else ""
            btn_lbl = f"👤 {nm[:18]}{un[:14]} — {fmt_ks(u_sum)}{cr_tag}"
            kb.add(StyledButton(btn_lbl, callback_data=f"adm:uprof:{uid}", style="primary"))

        if orphan_orders:
            lines.append(f"\n🧾 <b>User ID မပါသော ပြင်ပ Order ({len(orphan_orders)} ခု):</b>")
            for o in orphan_orders[:6]:
                lines.append(
                    f"• <code>{html.escape(o.get('order_id', '-'))}</code> | {html.escape(o.get('user_name', '-'))} | "
                    f"{html.escape(o.get('package_label', ''))} – <b>{fmt_ks(o.get('amount', 0))}</b> ({html.escape(o.get('date', ''))})"
                )

        kb.add(StyledButton("🔙 Admin Menu", callback_data="adm:main", style="danger"))
        return "\n".join(lines), kb

    # 6) Only external/manual orders without User ID matched
    if orphan_orders:
        st_icon = {"approved": "✅", "pending": "⏳", "rejected": "❌", "deleted": "🗑️"}
        total_o = sum(int(o.get("amount", 0)) for o in orphan_orders if o.get("status") == "approved")
        lines = [
            f"🔍 <b>ရှာဖွေမှုရလဒ် (ပြင်ပ Order):</b> <code>{html.escape(raw_q)}</code>\n",
            f"💰 <b>Approved စုစုပေါင်း:</b> <b>{fmt_ks(total_o)}</b> ({len(orphan_orders)} ခု)\n",
        ]
        for i, o in enumerate(orphan_orders[:12], 1):
            ic = st_icon.get(o.get("status"), "•")
            un_p = f" (@{html.escape(o['username'])})" if o.get("username") else ""
            lines.append(
                f"{i}. {ic} <code>{html.escape(o.get('created_at_str') or o.get('date', '-'))}</code> — "
                f"{html.escape(o.get('user_name', '-'))}{un_p} | {html.escape(o.get('package_label', ''))} – "
                f"<b>{fmt_ks(o.get('amount', 0))}</b> (<code>{html.escape(o.get('order_id', '-'))}</code>)"
            )
        kb = InlineKeyboardMarkup(row_width=1)
        kb.add(StyledButton("🔙 Admin Menu", callback_data="adm:main", style="danger"))
        return "\n".join(lines), kb

    # 7) Not found
    kb = InlineKeyboardMarkup(row_width=1)
    kb.add(
        StyledButton("🔍 နောက်တစ်ကြိမ် ထပ်ရှာမည်", callback_data="adm:find_prompt", style="primary"),
        StyledButton("🔙 Admin Menu", callback_data="adm:main", style="danger"),
    )
    return (
        f"🔍 <b>ရှာဖွေမှုရလဒ်:</b> <code>{html.escape(raw_q)}</code>\n\n"
        f"❌ Bot မှတ်တမ်းထဲတွင် ကိုက်ညီသော Customer မတွေ့ပါ။\n\n"
        f"<blockquote>💡 <i>Bot မတင်ခင် ဝင်ထားသော Member ဟောင်းဖြစ်ပါက သူ၏ <b>User ID ဂဏန်း</b> ဖြင့် ရှာခြင်း (သို့) "
        f"သူပို့ထားသော စာကို <b>Forward</b> ပို့ရှာခြင်းဖြင့် 10M/20M/30M Group ရှိ/မရှိ Live စစ်ဆေးနိုင်ပါသည်။</i></blockquote>"
    ), kb


def build_settings_summary_text(bot_key: str) -> str:
    db_status = "✅ Channel Bio JSON (No Pin)" if (DB_CHANNEL_ID and db_file_id) else "⚠️ Local File"
    arch_status = "✅ ချိတ်ဆက်ပြီး" if SLIP_ARCHIVE_CHANNEL_ID else "⚠️ မထည့်ရသေးပါ"
    master_status = "🟢 ဖွင့်" if db_data.get("bot_open", True) else "🔴 ပိတ်"
    ad_status = "🟢 ဖွင့်" if db_data.get("auto_decline", True) else "🔴 ပိတ်"
    ka_line = f"{keep_awake_info['status']} (Last: {keep_awake_info['last_ping']})"
    vid_status = f"✅ ထည့်ပြီး ({(db_data.get('tutorial_video') or {}).get('updated_at') or '-'})" if has_tutorial_video() else "⚠️ မထည့်ရသေးပါ"

    hub_link = (db_data.get("movie_hub_link") or "").strip() or "မထည့်ရသေးပါ"
    hub_cid = db_data.get("movie_hub_chat_id")
    hub_id_txt = f"{html.escape(db_data.get('movie_hub_title') or str(hub_cid))} (<code>{hub_cid}</code>)" if hub_cid else "မချိတ်ရသေးပါ"

    bot_lines = [f"  • {'🟢' if is_bot_open(bk) else '🔴'} @{html.escape(bot_usernames.get(bk, bk))} ({bk})" for bk in bots]
    cr_lines = [
        f"  • {'🟢' if db_data['credit_packages'][ck].get('open', True) else '🔴'} {html.escape(db_data['credit_packages'][ck]['label'])} – {html.escape(db_data['credit_packages'][ck]['price'])}"
        for ck in get_sorted_credit_keys()
    ]
    tier_lines = []
    for tk in get_sorted_tier_keys():
        tg = db_data["tier_groups"][tk]
        cid = tg.get("chat_id")
        if cid:
            tier_lines.append(f"  • ✅ <b>{html.escape(tg['slot'])}</b>: {html.escape(tg.get('title') or str(cid))} (<code>{cid}</code>)")
        else:
            tier_lines.append(f"  • ⚪ <b>{html.escape(tg['slot'])}</b>: မချိတ်ရသေးပါ")

    pay_lines = [
        f"  {i}. <b>{html.escape(p['type'])}</b> – <code>{html.escape(p['number'])}</code> ({html.escape(p['name'])})"
        for i, p in enumerate(db_data.get("payments", []), 1)
    ]
    admin_lines = [
        f"  • {html.escape(a['username'])}" + (f" – {html.escape(a['role'])}" if a.get("role") else "")
        for a in db_data.get("admin_accounts", [])
    ]
    pkg_lines = []
    for k in get_sorted_pkg_keys():
        pkg = db_data["packages"][k]
        icon = "🟢" if pkg.get("open", True) else "🔴"
        grants = ",".join(f"{t}M" for t in pkg.get("grant_tiers", []))
        links = pkg.get("links", [])
        pkg_lines.append(f"{icon} <b>{html.escape(pkg['label'])}</b>: {html.escape(pkg['price'])} | Grants: [{grants}] | Links: {len(links)}")

    return (
        f"⚙️ <b>Multi-Bot VIP Settings</b>\n\n"
        f"🔌 <b>Master:</b> {master_status} | 🛡️ <b>Auto-Decline:</b> {ad_status}\n"
        f"🔐 <b>Entry Policy:</b> VIP One-Time | 1-Movie Re-entry (-1 Cr)\n"
        f"🤖 <b>Active Bots ({len(bots)}):</b>\n" + "\n".join(bot_lines) + "\n"
        f"💓 <b>Keep-Awake:</b> {html.escape(ka_line)}\n"
        f"🗄️ <b>Database:</b> {db_status} | 📸 <b>Slip Ch:</b> {arch_status}\n"
        f"🎥 <b>Guide Video:</b> {html.escape(vid_status)}\n"
        f"👥 <b>CRM Customers:</b> {len(db_data.get('users', {}))} | 🧾 <b>Orders:</b> {len(db_data.get('orders', []))} | <b>Expenses:</b> {len(db_data.get('expenses', []))}\n"
        f"🖼️ <b>3. Poster Link:</b> {html.escape(db_data.get('poster_link') or DEFAULT_POSTER_LINK)}\n"
        f"🎬 <b>1-Movie Main Hub Link:</b> {html.escape(hub_link)}\n"
        f"🆔 <b>1-Movie Main Hub ID:</b> {hub_id_txt}\n\n"
        f"🎟️ <b>1-Movie Credits:</b>\n" + "\n".join(cr_lines) + "\n\n"
        f"🏅 <b>Tier Groups:</b>\n" + "\n".join(tier_lines) + "\n\n"
        f"💳 <b>Payments:</b>\n" + ("\n".join(pay_lines) if pay_lines else "  မရှိ") + "\n\n"
        f"📞 <b>Admin Accounts:</b>\n" + ("\n".join(admin_lines) if admin_lines else "  မရှိ") + "\n\n"
        f"📦 <b>Packages & Upgrades:</b>\n" + "\n".join(pkg_lines)
    )

# --- END OF PART 1 ---
# ====================================================
# 12. REGISTER HANDLERS FOR EACH BOT (PART 2 / 2)
# ====================================================
def parse_date_range_input(raw_text: str):
    dates = re.findall(r"\d{4}-\d{2}-\d{2}", raw_text or "")
    if not dates:
        return None, None
    try:
        d1 = datetime.strptime(dates[0], "%Y-%m-%d").strftime("%Y-%m-%d")
        d2 = datetime.strptime(dates[1], "%Y-%m-%d").strftime("%Y-%m-%d") if len(dates) >= 2 else d1
        if d1 > d2:
            d1, d2 = d2, d1
        return d1, d2
    except ValueError:
        return None, None


def parse_optional_uid_or_username(raw_val: str):
    val = (raw_val or "").strip()
    if not val:
        return 0, ""
    if val.isdigit():
        return int(val), ""
    if val.startswith("@"):
        un = val.lstrip("@").strip()
        return find_uid_by_username(un), un
    return 0, ""


def register_handlers(bot_key: str, b: telebot.TeleBot):

    def process_set_tier_group_msg(message, state) -> bool:
        uid = message.chat.id
        tk = state["tier_key"]
        tg = db_data.setdefault("tier_groups", copy.deepcopy(DEFAULT_TIER_GROUPS)).get(tk)
        if not tg:
            admin_states.pop((bot_key, uid), None)
            return True

        chat_id, chat_title = extract_forwarded_chat(message)
        if not chat_id:
            raw_txt = (message.text or "").strip()
            if raw_txt.lstrip("-").isdigit():
                chat_id = int(raw_txt)
                try:
                    cinfo = primary_bot.get_chat(chat_id)
                    chat_title = cinfo.title or str(chat_id)
                except Exception:
                    chat_title = str(chat_id)

        if not chat_id:
            b.reply_to(
                message,
                "⚠️ <b>Channel ID မတွေ့ပါ!</b>\n\n"
                "ထို VIP Channel/Group ထဲမှ စာ (သို့) ပုံတစ်ခုကို <b>Forward</b> ပို့ပေးပါ "
                "(သို့မဟုတ်) <code>-100xxxxxxxxxx</code> ID ဂဏန်းကို တိုက်ရိုက်ရိုက်ပို့ပေးပါ။",
                parse_mode="HTML",
                reply_markup=build_cancel_kb(),
            )
            return True

        tg["chat_id"] = int(chat_id)
        tg["title"] = chat_title or str(chat_id)
        admin_states.pop((bot_key, uid), None)
        save_db()

        val = get_tier_value(tk)
        b.reply_to(
            message,
            f"✅ <b>{html.escape(tg['slot'])}</b> ကို ချိတ်ဆက်ပြီးပါပြီ!\n\n"
            f"📢 Channel: <b>{html.escape(tg['title'])}</b>\n"
            f"🆔 ID: <code>{tg['chat_id']}</code>\n"
            f"💰 တန်ဖိုး: <b>{fmt_ks(val)}</b>\n\n"
            f"<i>(ဤ Channel ထဲ Bot Admin ရှိနေပါက One-Time Entry / Auto-Decline နှင့် Snapshot စစ်ဆေးမှု အလိုအလျောက် အလုပ်လုပ်ပါမည်)</i>",
            parse_mode="HTML",
            reply_markup=build_admin_main_kb(),
        )
        return True

    def process_set_movie_hub_id_msg(message) -> bool:
        uid = message.chat.id
        chat_id, chat_title = extract_forwarded_chat(message)
        if not chat_id:
            raw_txt = (message.text or "").strip()
            if raw_txt.lstrip("-").isdigit():
                chat_id = int(raw_txt)
                try:
                    cinfo = primary_bot.get_chat(chat_id)
                    chat_title = cinfo.title or str(chat_id)
                except Exception:
                    chat_title = str(chat_id)

        if not chat_id:
            b.reply_to(
                message,
                "⚠️ <b>1-Movie Main Channel ID မတွေ့ပါ!</b>\n\n"
                "1-Movie Link များ စုထားသော Main Channel ထဲမှ စာ (သို့) ပုံတစ်ခုကို <b>Forward</b> ပို့ပေးပါ "
                "(သို့မဟုတ်) <code>-100xxxxxxxxxx</code> ID ဂဏန်းကို တိုက်ရိုက်ရိုက်ပို့ပေးပါ။",
                parse_mode="HTML",
                reply_markup=build_cancel_kb(),
            )
            return True

        db_data["movie_hub_chat_id"] = int(chat_id)
        db_data["movie_hub_title"] = chat_title or str(chat_id)
        admin_states.pop((bot_key, uid), None)
        save_db()

        b.reply_to(
            message,
            f"✅ <b>1-Movie Main Channel ID ချိတ်ဆက်ပြီးပါပြီ!</b>\n\n"
            f"📢 Channel: <b>{html.escape(db_data['movie_hub_title'])}</b>\n"
            f"🆔 ID: <code>{db_data['movie_hub_chat_id']}</code>\n\n"
            f"<i>(Credit ≥ 1 ရှိသူများ Request ပို့ပါက Credit မနုတ်ဘဲ ဝင်ခွင့်ပေးပြီး၊ 0 Credit ဖြစ်ပါက Auto-Decline လုပ်ပေးပါမည်)</i>",
            parse_mode="HTML",
            reply_markup=build_admin_main_kb(),
        )
        return True

    def process_find_customer_msg(message) -> bool:
        """Forward ပို့ရှာခြင်း (သို့) စာသားဖြင့် Smart Search ရှာဖွေပေးသည်။"""
        uid = message.chat.id
        admin_states.pop((bot_key, uid), None)

        # Forwarded message ဖြစ်နေပါက စာကိုယ်အစား ပို့သူ၏ User ID / နာမည်ဖြင့် ဦးစားပေးရှာမည်
        is_fwd = bool(
            getattr(message, "forward_from", None)
            or getattr(message, "forward_sender_name", None)
            or getattr(message, "forward_origin", None)
        )
        if is_fwd:
            f_uid = extract_target_user_id(message)
            if f_uid:
                txt, kb = build_customer_profile_card(f_uid)
                send_long_message(b, uid, txt, reply_markup=kb, reply_to_msg=message)
                return True
            f_name = extract_forwarded_sender_name(message)
            if f_name:
                txt, kb = build_customer_search_response(f_name)
                send_long_message(b, uid, txt, reply_markup=kb, reply_to_msg=message)
                return True
            b.reply_to(
                message,
                "⚠️ ဤ Customer သည် Telegram Forward Privacy ပိတ်ထားပါသဖြင့် Forward မှ User ID မဖတ်နိုင်ပါ။\n"
                "သူ၏ <b>နာမည် / @username / User ID</b> ကို ရိုက်၍ ရှာပေးပါ။",
                parse_mode="HTML",
                reply_markup=build_admin_main_kb(),
            )
            return True

        raw_q = (message.text or message.caption or "").strip()
        txt, kb = build_customer_search_response(raw_q)
        send_long_message(b, uid, txt, reply_markup=kb, reply_to_msg=message)
        return True

    def send_home_menu(chat_id: int, user, attach_reply_kb: bool = False):
        full_name = f"{user.first_name or ''} {user.last_name or ''}".strip() or "Customer"
        if attach_reply_kb and not is_admin(chat_id):
            b.send_message(
                chat_id,
                build_welcome_message(bot_key, user),
                parse_mode="HTML",
                reply_markup=get_customer_reply_kb(bot_key, user.id, full_name),
                disable_web_page_preview=True,
            )
            b.send_message(
                chat_id,
                "👇 <b>အောက်ပါမီနူးမှ ရွေးချယ်ပေးပါ</b>",
                parse_mode="HTML",
                reply_markup=get_welcome_buttons(bot_key, user.id, full_name),
            )
            return

        b.send_message(
            chat_id,
            build_welcome_message(bot_key, user),
            parse_mode="HTML",
            reply_markup=get_welcome_buttons(bot_key, user.id, full_name),
            disable_web_page_preview=True,
        )

    def send_pay_screen(chat_id: int, user):
        full_name = f"{user.first_name or ''} {user.last_name or ''}".strip() or "Customer"
        if not is_bot_open(bot_key) and not is_admin(chat_id):
            b.send_message(
                chat_id,
                build_welcome_message(bot_key, user),
                parse_mode="HTML",
                reply_markup=get_welcome_buttons(bot_key, user.id, full_name),
            )
            return
        kb = InlineKeyboardMarkup(row_width=1)
        upload_btn = make_upload_button(bot_key, user.id, full_name)
        if upload_btn:
            kb.add(upload_btn)
        kb.add(StyledButton("🔙 မူလမီနူးသို့", callback_data="menu_main", style="danger"))
        b.send_message(
            chat_id,
            f"✦ <b>ငွေလွှဲအကောင့်နှင့် ပြေစာပေးပို့ရန်</b> ✦\n\n"
            f"<blockquote>{format_payments_block()}</blockquote>\n\n"
            f"🔒 <b>သတိပြုရန်:</b> မန်ဘာအသစ်ဝင်သူဖြစ်စေ၊ <b>သက်တမ်းတိုး / Upgrade</b> လုပ်သူဖြစ်စေ "
            f"ငွေလွှဲပြီးပါက Chat ထဲ ပုံတိုက်ရိုက်မပို့ဘဲ အောက်ပါ <b>«🧾 ငွေလွှဲပြေစာ ပို့ရန်»</b> ခလုတ်မှတစ်ဆင့်သာ ပေးပို့ပေးပါရန် မေတ္တာရပ်ခံအပ်ပါသည် 🙏",
            parse_mode="HTML",
            reply_markup=kb,
        )

    def send_poster_screen(chat_id: int):
        poster_btn = make_poster_button("🖼️ ဇာတ်လမ်း Posters ပုံများ ကြည့်ရန်", style="primary")
        kb = InlineKeyboardMarkup(row_width=1)
        if poster_btn:
            kb.add(poster_btn)
        kb.add(StyledButton("🔙 မူလမီနူးသို့", callback_data="menu_main", style="danger"))
        b.send_message(
            chat_id,
            "✦ <b>ဇာတ်လမ်း Posters ပုံများ</b> ✦\n\n"
            "<blockquote>အောက်ပါခလုတ်ကို နှိပ်၍ ရရှိနိုင်သော ဇာတ်လမ်း Poster များကို ဝင်ရောက်ကြည့်ရှုနိုင်ပါသည် 🎬</blockquote>",
            parse_mode="HTML",
            reply_markup=kb,
        )

    def send_guide_screen(chat_id: int, user):
        full_name = f"{user.first_name or ''} {user.last_name or ''}".strip() or "Customer"
        kb = InlineKeyboardMarkup(row_width=1)
        if is_bot_open(bot_key):
            upload_btn = make_upload_button(bot_key, user.id, full_name)
            if upload_btn:
                kb.add(upload_btn)
        poster_btn = make_poster_button("🖼️ ဇာတ်လမ်း Posters ပုံများ", style="primary")
        if poster_btn:
            kb.add(poster_btn)
        kb.add(StyledButton("🔙 မူလမီနူးသို့", callback_data="menu_main", style="danger"))

        if has_tutorial_video():
            if send_tutorial_video(bot_key, b, chat_id, build_guide_message(bot_key), reply_markup=kb):
                return

        b.send_message(
            chat_id,
            build_guide_message(bot_key),
            parse_mode="HTML",
            reply_markup=kb,
            disable_web_page_preview=True,
        )

    def add_expense_record(amount: int, reason: str, admin_uid: int, custom_date: str = ""):
        exp_date = custom_date or today_mm_str()
        exp_id = f"EXP-{now_mm().strftime('%m%d')}-{secrets.token_hex(2).upper()}"
        rec = {
            "exp_id": exp_id,
            "date": exp_date,
            "amount": int(amount),
            "reason": reason,
            "status": "active",
            "handled_by": admin_uid,
            "created_at_str": now_mm_str(),
        }
        with order_lock:
            db_data.setdefault("expenses", []).append(rec)
            if len(db_data["expenses"]) > 3000:
                db_data["expenses"] = db_data["expenses"][-3000:]
        save_db()
        return rec

    # ====================================================
    # CHAT JOIN REQUEST HANDLER (CRM ACTIVITY LOG + ONE-TIME VIP + 1-MOVIE -1 CR)
    # ====================================================
    @b.chat_join_request_handler()
    def handle_join_request(req):
        user = req.from_user
        chat = req.chat
        track_user(user, bot_key, force_save=False)
        display_name = get_user_display(user)
        raw_title = chat.title or "VIP Channel"
        channel_title = html.escape(raw_title)
        full_name = f"{user.first_name or ''} {user.last_name or ''}".strip() or "Customer"
        daily_members_log.setdefault(today_mm_str(), set()).add(display_name)

        jr_key = f"{chat.id}:{user.id}"
        now_ts = time.time()
        target_tier = find_tier_by_chat_id(chat.id)
        is_hub = is_movie_hub_chat(chat.id)
        auto_decline_on = bool(db_data.get("auto_decline", True))

        with jr_lock:
            cleanup_old_join_requests()
            existing = join_requests.get(jr_key)
            if existing and (now_ts - existing.get("ts", 0)) < 60:
                if existing.get("status") in ("processing", "auto_approved", "auto_declined", "approved", "declined"):
                    return

            if target_tier:
                authorized = is_user_authorized_for_tier(user.id, target_tier["key"])
                if authorized or auto_decline_on:
                    join_requests[jr_key] = {
                        "chat_id": chat.id, "user_id": user.id,
                        "channel_title": raw_title,
                        "status": "processing", "ts": now_ts, "tracked_msgs": [],
                    }
                    mode = "tier_accept" if authorized else "tier_decline"
                else:
                    mode = "manual"
            elif is_hub:
                cur_cr = get_user_credits(user.id)
                if cur_cr > 0 or auto_decline_on:
                    join_requests[jr_key] = {
                        "chat_id": chat.id, "user_id": user.id,
                        "channel_title": raw_title,
                        "status": "processing", "ts": now_ts, "tracked_msgs": [],
                    }
                    mode = "hub_accept" if cur_cr > 0 else "hub_decline"
                else:
                    mode = "manual"
            else:
                cur_cr = get_user_credits(user.id)
                if cur_cr > 0:
                    join_requests[jr_key] = {
                        "chat_id": chat.id, "user_id": user.id,
                        "channel_title": raw_title,
                        "status": "processing", "ts": now_ts, "tracked_msgs": [],
                    }
                    mode = "movie_credit_accept"
                elif auto_decline_on:
                    join_requests[jr_key] = {
                        "chat_id": chat.id, "user_id": user.id,
                        "channel_title": raw_title,
                        "status": "processing", "ts": now_ts, "tracked_msgs": [],
                    }
                    mode = "movie_decline"
                else:
                    mode = "manual"

            if mode == "manual":
                if not existing or existing.get("status") != "pending" or (now_ts - existing.get("ts", 0)) > 600:
                    join_requests[jr_key] = {
                        "chat_id": chat.id, "user_id": user.id,
                        "channel_title": raw_title,
                        "status": "pending", "dm_sent": False, "dm_bot_key": None,
                        "ts": now_ts, "tracked_msgs": [],
                    }
                jr_entry = join_requests[jr_key]

        # --- Execute Modes ---
        if mode == "tier_accept":
            ok = try_approve_join_request(b, chat.id, user.id)
            with jr_lock:
                join_requests[jr_key]["status"] = "auto_approved" if ok else "failed"
            if ok:
                with order_lock:
                    revoke_user_whitelist_tiers(user.id, [target_tier["key"]])
                log_user_activity(user.id, "vip_join", target_tier["slot"], "⚡ (VIP 1-Time)")
                save_db()
                try:
                    b.send_message(
                        user.id,
                        f"✨ <b>VIP ဝင်ရောက်ခွင့် အတည်ပြုပြီးပါပြီ</b>\n\n"
                        f"<b>{channel_title}</b> ({html.escape(target_tier['slot'])}) Channel ထဲသို့ ဝင်ရောက်ကြည့်ရှုနိုင်ပါပြီ ခင်ဗျာ 🙏\n\n"
                        f"{VIP_ONE_TIME_WARNING}",
                        parse_mode="HTML",
                    )
                except Exception:
                    pass
                notify_admins(
                    b,
                    f"⚡ <b>One-Time VIP Entry ပြီးစီး (Whitelist ဖြုတ်ပြီး)</b>\n"
                    f"📢 {channel_title} ({html.escape(target_tier['slot'])})\n"
                    f"👤 {display_name} (<code>{user.id}</code>)",
                )
            return

        if mode == "tier_decline":
            ok = try_decline_join_request(b, chat.id, user.id)
            with jr_lock:
                join_requests[jr_key]["status"] = "auto_declined" if ok else "failed"
            try:
                b.send_message(
                    user.id,
                    f"🔒 <b>VIP ဝင်ရောက်ခွင့် မရှိသေးပါ</b>\n\n"
                    f"<blockquote>လူကြီးမင်း၏ အကောင့်သည် <b>{channel_title}</b> Channel အတွက် ငွေလွှဲအတည်ပြုထားခြင်း မရှိသေးပါ (သို့မဟုတ်) တစ်ကြိမ်ဝင်ရောက်ခွင့် အသုံးပြုပြီးဖြစ်နေပါသဖြင့် Request ကို ခေတ္တပယ်ဖျက်ထားပါသည်။\n\n"
                    f"အောက်ပါမီနူးမှ Package ဝယ်ယူအတည်ပြုပြီးမှ ဝင်ရောက်ပေးပါ (သို့မဟုတ်) Admin Account များထံ ဆက်သွယ်မေးမြန်းနိုင်ပါသည် 🙏</blockquote>",
                    parse_mode="HTML",
                    reply_markup=get_welcome_buttons(bot_key, user.id, full_name),
                )
            except Exception:
                pass
            return

        if mode == "hub_accept":
            ok = try_approve_join_request(b, chat.id, user.id)
            with jr_lock:
                join_requests[jr_key]["status"] = "auto_approved" if ok else "failed"
            if ok:
                rem_cr = get_user_credits(user.id)
                log_user_activity(user.id, "hub_join", raw_title, "🎬 (Main Hub)")
                save_db()
                try:
                    b.send_message(
                        user.id,
                        f"✨ <b>1-Movie Channel ဝင်ရောက်ခွင့် အတည်ပြုပြီးပါပြီ</b>\n\n"
                        f"<b>{channel_title}</b> ထဲသို့ ဝင်ရောက်ကြည့်ရှုနိုင်ပါပြီ ခင်ဗျာ 🙏\n"
                        f"🎟️ လက်ကျန် Credit: <b>{rem_cr} Credits</b> <i>(Main Channel ဝင်ရောက်မှုအတွက် Credit နုတ်ယူခြင်း မရှိပါ)</i>\n\n"
                        f"{CREDIT_USE_WARNING}",
                        parse_mode="HTML",
                    )
                except Exception:
                    pass
                notify_admins(
                    b,
                    f"🎬 <b>Auto-Accept (1-Movie Main Hub – Credit မနုတ်)</b>\n"
                    f"📢 {channel_title}\n"
                    f"👤 {display_name} (<code>{user.id}</code>) | လက်ကျန်: <b>{rem_cr} Cr</b>",
                )
            return

        if mode == "hub_decline":
            ok = try_decline_join_request(b, chat.id, user.id)
            with jr_lock:
                join_requests[jr_key]["status"] = "auto_declined" if ok else "failed"
            try:
                kb = get_credits_menu_buttons() if is_bot_open(bot_key) else get_welcome_buttons(bot_key, user.id, full_name)
                b.send_message(
                    user.id,
                    f"🔒 <b>1-Movie Channel ဝင်ရောက်ခွင့် မရှိသေးပါ</b>\n\n"
                    f"<blockquote><b>{channel_title}</b> ထဲ ဝင်ရောက်နိုင်ရန် 1-Movie Credit အရင်ဝယ်ယူပေးပါ။\n"
                    f"▫️ 1,000 Ks → 1 Credit (1 ကား)\n"
                    f"▫️ 2,000 Ks → 3 Credits (3 ကား)\n"
                    f"▫️ 3,000 Ks → 5 Credits (5 ကား)\n\n"
                    f"Admin စစ်ဆေးအတည်ပြုပြီးသည်နှင့် ဝင်ရောက်ခွင့် ပေးအပ်ပါမည် 🙏</blockquote>",
                    parse_mode="HTML",
                    reply_markup=kb,
                )
            except Exception:
                pass
            return

        if mode == "movie_credit_accept":
            with order_lock:
                if get_user_credits(user.id) <= 0:
                    deducted = False
                    rem_cr = 0
                else:
                    rem_cr = change_user_credits(user.id, -1)
                    deducted = True
            if not deducted:
                try_decline_join_request(b, chat.id, user.id)
                with jr_lock:
                    join_requests[jr_key]["status"] = "auto_declined"
                return

            ok = try_approve_join_request(b, chat.id, user.id)
            if ok:
                with order_lock:
                    jlist = db_data.setdefault("user_joined_movies", {}).setdefault(str(user.id), [])
                    re_entered = str(chat.id) in jlist
                    if not re_entered:
                        jlist.append(str(chat.id))
                        if len(jlist) > 100:
                            del jlist[:-100]
                log_user_activity(user.id, "movie_join", raw_title, "🎟️ (-1 Cr [ပြန်ဝင်])" if re_entered else "🎟️ (-1 Cr)")
                save_db()
                with jr_lock:
                    join_requests[jr_key]["status"] = "auto_approved"
                try:
                    b.send_message(
                        user.id,
                        f"🎬 <b>ဇာတ်ကားဝင်ရောက်ခွင့် အတည်ပြုပြီးပါပြီ</b>\n\n"
                        f"<b>{channel_title}</b> Channel ထဲသို့ ဝင်ရောက်ကြည့်ရှုနိုင်ပါပြီ ခင်ဗျာ 🙏\n"
                        f"🎟️ အသုံးပြုပြီး: <b>1 Credit</b> | လက်ကျန်: <b>{rem_cr} Credits</b>\n\n"
                        f"⚠️ <i>သတိပြုရန် — ဤဇာတ်ကား Channel မှ ထွက်ခွာသွားပြီး နောက်တစ်ကြိမ် ပြန်လည်ဝင်ရောက်လိုပါက Credit ၁ ခု ထပ်မံနုတ်ယူသွားမည် ဖြစ်ပါသည်။</i>",
                        parse_mode="HTML",
                    )
                except Exception:
                    pass
                re_tag = " [ပြန်ဝင်]" if re_entered else ""
                notify_admins(
                    b,
                    f"🎟️ <b>Auto-Accept (1-Movie Credit -1){re_tag}</b>\n"
                    f"📢 {channel_title}\n"
                    f"👤 {display_name} (<code>{user.id}</code>) | လက်ကျန်: <b>{rem_cr} Cr</b>",
                )
            else:
                with order_lock:
                    change_user_credits(user.id, 1)
                save_db()
                with jr_lock:
                    join_requests[jr_key]["status"] = "failed"
            return

        if mode == "movie_decline":
            ok = try_decline_join_request(b, chat.id, user.id)
            with jr_lock:
                join_requests[jr_key]["status"] = "auto_declined" if ok else "failed"
            try:
                kb = get_credits_menu_buttons() if is_bot_open(bot_key) else get_welcome_buttons(bot_key, user.id, full_name)
                b.send_message(
                    user.id,
                    f"🔒 <b>လက်ကျန် 1-Movie Credit မရှိသေးပါ (0 Credits)</b>\n\n"
                    f"<blockquote><b>{channel_title}</b> ဇာတ်ကား ဝင်ရောက်ကြည့်ရှုရန် (သို့) ပြန်လည်ဝင်ရောက်ရန် 1-Movie Credit အရင်ဝယ်ယူပေးပါ။\n"
                    f"▫️ 1,000 Ks → 1 Credit (1 ကား)\n"
                    f"▫️ 2,000 Ks → 3 Credits (3 ကား)\n"
                    f"▫️ 3,000 Ks → 5 Credits (5 ကား)\n\n"
                    f"Admin စစ်ဆေးအတည်ပြုပြီးသည်နှင့် ဝင်ရောက်ခွင့် ပေးအပ်ပါမည် 🙏</blockquote>",
                    parse_mode="HTML",
                    reply_markup=kb,
                )
            except Exception:
                pass
            return

        # --- Manual Fallback (When Auto-Decline is OFF) ---
        cr = get_user_credits(user.id)
        wl = get_user_whitelist(user.id)
        wl_txt = ", ".join(f"{t}M" for t in wl) if wl else "မရှိ"
        if target_tier:
            warn_tag = f"🔴 One-Time ခွင့်ပြုချက်မရှိ ({target_tier['slot']})"
        elif is_hub:
            warn_tag = f"🔴 1-Movie Main Hub (Credit မရှိပါ: {cr} Cr)"
        else:
            warn_tag = f"🔴 Credit မရှိပါ ({cr} Cr)"

        admin_text = (
            f"🚪 <b>Join Request (Manual Mode)</b> (@{html.escape(bot_usernames.get(bot_key, bot_key))})\n\n"
            f"📢 Channel: <b>{channel_title}</b>\n"
            f"👤 Customer: {display_name}\n"
            f"🆔 User ID: <code>{user.id}</code>\n"
            f"🎟️ Credit: <b>{cr}</b> | ✅ Whitelist: {html.escape(wl_txt)}\n"
            f"⚠️ {warn_tag}"
        )
        markup = InlineKeyboardMarkup(row_width=2)
        markup.add(
            StyledButton("✅ Accept (လက်ခံမည်)", callback_data=f"jr:acc:{chat.id}:{user.id}", style="success"),
            StyledButton("❌ Decline (ငြင်းမည်)", callback_data=f"jr:dec:{chat.id}:{user.id}", style="danger"),
        )

        for aid in ADMIN_IDS:
            try:
                sent = b.send_message(aid, admin_text, parse_mode="HTML", reply_markup=markup, disable_web_page_preview=True)
                with jr_lock:
                    if jr_entry["status"] == "pending":
                        jr_entry["tracked_msgs"].append({
                            "bot_key": bot_key, "chat_id": aid, "message_id": sent.message_id, "text": admin_text,
                        })
                    else:
                        final_line = jr_entry.get("status_line") or "✅ [လုပ်ဆောင်ပြီးပါပြီ]"
                        try:
                            b.edit_message_text(f"{admin_text}\n\n{final_line}", chat_id=aid, message_id=sent.message_id, parse_mode="HTML", reply_markup=None)
                        except Exception:
                            pass
            except Exception as e:
                print(f"JR manual admin notify error ({bot_key}/{aid}): {e}", flush=True)

    # --- Customer Commands ---
    @b.message_handler(commands=["start", "help"])
    def cmd_start(message):
        user = message.from_user
        uid = message.chat.id
        display_name = get_user_display(user)
        daily_members_log.setdefault(today_mm_str(), set()).add(display_name)

        if is_admin(uid):
            ensure_admin_menu(bot_key, b, uid)
            send_home_menu(uid, user, attach_reply_kb=False)
            return

        track_user(user, bot_key, force_save=False)
        notify_admins(
            b,
            f"🔔 <b>Customer ဝင်ရောက်မှု (@{html.escape(bot_usernames.get(bot_key, bot_key))})</b>\n"
            f"👤 Customer: {display_name}\n"
            f"🆔 User ID: <code>{user.id}</code>\n\n"
            f"💡 <i>(ဤစာကို Reply ထောက်ပြီး စာ/ပုံ ပြန်ပို့နိုင်သည်)</i>",
        )
        send_home_menu(uid, user, attach_reply_kb=True)

    @b.message_handler(commands=["vip", "orders"])
    def cmd_vip_access(message):
        user = message.from_user
        track_user(user, bot_key)
        full_name = f"{user.first_name or ''} {user.last_name or ''}".strip() or "Customer"
        txt, kb = build_my_vip_access(bot_key, user.id, full_name)
        b.reply_to(message, txt, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)

    @b.message_handler(commands=["pay"])
    def cmd_pay(message):
        track_user(message.from_user, bot_key)
        send_pay_screen(message.chat.id, message.from_user)

    @b.message_handler(commands=["poster"])
    def cmd_poster(message):
        track_user(message.from_user, bot_key)
        send_poster_screen(message.chat.id)

    @b.message_handler(commands=["contact"])
    def cmd_contact(message):
        track_user(message.from_user, bot_key)
        txt, kb = build_contacts_screen(bot_key)
        b.reply_to(message, txt, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)

    @b.message_handler(commands=["guide"])
    def cmd_guide(message):
        track_user(message.from_user, bot_key)
        send_guide_screen(message.chat.id, message.from_user)

    @b.message_handler(commands=["myid"])
    def cmd_myid(message):
        track_user(message.from_user, bot_key)
        role = "👑 Admin" if is_admin(message.chat.id) else "👤 Customer"
        b.reply_to(message, f"🆔 <b>သင့် Telegram ID:</b> <code>{message.chat.id}</code>\n📌 <b>အဆင့်:</b> {role}", parse_mode="HTML")

    # --- Admin Commands ---
    @b.message_handler(commands=["admin"])
    def cmd_admin(message):
        uid = message.chat.id
        if not ADMIN_IDS:
            ADMIN_IDS.add(uid)
        if not is_admin(uid):
            return
        ensure_admin_menu(bot_key, b, uid)
        admin_states.pop((bot_key, uid), None)
        b.reply_to(message, build_admin_dashboard_text(bot_key), parse_mode="HTML", reply_markup=build_admin_main_kb())

    @b.message_handler(commands=["cancel"])
    def cmd_cancel(message):
        uid = message.chat.id
        if is_admin(uid) and (bot_key, uid) in admin_states:
            admin_states.pop((bot_key, uid), None)
            b.reply_to(message, "✅ လုပ်ဆောင်ချက်ကို ပယ်ဖျက်ပြီးပါပြီ။", reply_markup=build_admin_main_kb())

    @b.message_handler(commands=["addcredit"])
    def cmd_addcredit(message):
        if not is_admin(message.chat.id):
            return
        parts = message.text.split()
        if len(parts) < 3 or not parts[2].lstrip("-+").isdigit():
            b.reply_to(message, "⚠️ ဥပမာ – <code>/addcredit 1660503380 3</code> သို့ <code>/addcredit @username 3</code> (နုတ်လိုပါက <code>-1</code>)", parse_mode="HTML")
            return
        t_uid, _ = parse_optional_uid_or_username(parts[1])
        if not t_uid:
            b.reply_to(message, "❌ User ID (သို့) မှတ်တမ်းဝင် @username မတွေ့ပါ။")
            return
        delta = int(parts[2])
        with order_lock:
            new_bal = change_user_credits(t_uid, delta)
        save_db()
        b.reply_to(message, f"✅ User <code>{t_uid}</code> ၏ Credit ကို <b>{delta:+d}</b> ပြောင်းလဲပြီး (လက်ကျန်: <b>{new_bal} Credits</b>)", parse_mode="HTML")

    @b.message_handler(commands=["report"])
    def cmd_report(message):
        if not is_admin(message.chat.id):
            return
        parts = message.text.split(maxsplit=1)
        if len(parts) > 1 and parts[1].strip():
            arg = parts[1].strip().lower()
            if arg in ("today", "yesterday", "7d", "month", "prev_month", "all"):
                s, e, lbl = resolve_date_range(arg)
            else:
                d1, d2 = parse_date_range_input(arg)
                if not d1:
                    b.reply_to(message, "⚠️ ဥပမာ – <code>/report 2026-12-01 2026-12-08</code> သို့ <code>/report today</code>", parse_mode="HTML")
                    return
                s, e, lbl = resolve_date_range("custom", d1, d2)
        else:
            s, e, lbl = resolve_date_range("month")
        send_long_message(b, message.chat.id, build_cashflow_report_text(s, e, lbl), reply_markup=build_report_kb(s, e), reply_to_msg=message)

    @b.message_handler(commands=["export"])
    def cmd_export(message):
        if not is_admin(message.chat.id):
            return
        parts = message.text.split(maxsplit=1)
        arg = parts[1].strip().lower() if len(parts) > 1 else ""
        if not arg:
            s, e, lbl = resolve_date_range("month")
        elif arg == "all":
            s, e, lbl = resolve_date_range("all")
        elif re.match(r"^\d{4}-\d{2}$", arg):
            s, e, lbl = f"{arg}-01", f"{arg}-31", arg
        else:
            d1, d2 = parse_date_range_input(arg)
            if not d1:
                b.reply_to(message, "⚠️ ဥပမာ – <code>/export</code>, <code>/export all</code>, <code>/export 2026-12-01 2026-12-08</code>", parse_mode="HTML")
                return
            s, e, lbl = resolve_date_range("custom", d1, d2)

        csv_bytes, filename, count, inc_sum, exp_sum = build_csv_export(s, e)
        bio = io.BytesIO(csv_bytes)
        bio.name = filename
        b.send_document(
            message.chat.id,
            bio,
            caption=(
                f"📥 <b>VIP အဝင်/အထွက် Excel/CSV ({html.escape(lbl)})</b>\n"
                f"🟢 အဝင် ({count} Orders): <b>{fmt_ks(inc_sum)}</b>\n"
                f"🔴 အထွက်: <b>{fmt_ks(exp_sum)}</b>\n"
                f"💰 အသားတင်: <b>{fmt_ks(inc_sum - exp_sum)}</b>"
            ),
            parse_mode="HTML",
        )

    @b.message_handler(commands=["find"])
    def cmd_find(message):
        if not is_admin(message.chat.id):
            return
        parts = message.text.split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            b.reply_to(
                message,
                "🔍 <b>Smart Search ရှာဖွေနည်း</b>\n\n"
                "• <code>/find @username</code>\n"
                "• <code>/find 6861229779</code> (User ID)\n"
                "• <code>/find su myat wai</code> (နာမည် — Space မရွေး)\n"
                "• <code>/find 53929</code> (TxID သို့ Order ID)\n"
                "• <i>(သို့) /admin → 🔍 Customer ရှာ နှိပ်ပြီး Customer စာကို Forward ပို့ရှာနိုင်သည်</i>",
                parse_mode="HTML",
            )
            return
        txt, kb = build_customer_search_response(parts[1].strip())
        send_long_message(b, message.chat.id, txt, reply_markup=kb, reply_to_msg=message)

    @b.message_handler(commands=["pending"])
    def cmd_pending(message):
        if not is_admin(message.chat.id):
            return
        txt, kb = build_pending_view()
        b.reply_to(message, txt, parse_mode="HTML", reply_markup=kb)

    @b.message_handler(commands=["addexpense"])
    def cmd_addexpense(message):
        if not is_admin(message.chat.id):
            return
        content = message.text[11:].strip()
        parts = [x.strip() for x in content.split("|")]
        amt = parse_ks(parts[0]) if parts else 0
        if amt <= 0 or len(parts) < 2 or not parts[1]:
            b.reply_to(message, "⚠️ ဥပမာ – <code>/addexpense 15000 | FB Boost</code>", parse_mode="HTML")
            return
        c_date = parts[2] if len(parts) >= 3 and re.match(r"^\d{4}-\d{2}-\d{2}$", parts[2]) else ""
        rec = add_expense_record(amt, parts[1], message.from_user.id, c_date)
        b.reply_to(
            message,
            f"📤 <b>အထွက် / Refund စာရင်းသွင်းပြီးပါပြီ!</b>\n🆔 <code>{rec['exp_id']}</code> | {rec['date']} | {html.escape(rec['reason'])} – <b>{fmt_ks(rec['amount'])}</b>",
            parse_mode="HTML",
        )

    @b.message_handler(commands=["delexpense"])
    def cmd_delexpense(message):
        if not is_admin(message.chat.id):
            return
        parts = message.text.split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            b.reply_to(message, "⚠️ ဥပမာ – <code>/delexpense EXP-1210-A1B2</code>", parse_mode="HTML")
            return
        eid = parts[1].strip().upper()
        with order_lock:
            ex = find_expense(eid)
            if not ex or ex.get("status") == "deleted":
                b.reply_to(message, f"❌ Expense <code>{html.escape(eid)}</code> မတွေ့ပါ။", parse_mode="HTML")
                return
            ex["status"] = "deleted"
        save_db()
        b.reply_to(message, f"🗑️ Expense <code>{ex['exp_id']}</code> ({fmt_ks(ex['amount'])}) ကို ဖျက်လိုက်ပါပြီ။", parse_mode="HTML")

    @b.message_handler(commands=["addsale"])
    def cmd_addsale(message):
        if not is_admin(message.chat.id):
            return
        content = message.text[8:].strip()
        parts = [x.strip() for x in content.split("|")]
        amt = parse_ks(parts[0]) if parts else 0
        if amt <= 0 or len(parts) < 2 or not parts[1]:
            b.reply_to(
                message,
                "⚠️ ဥပမာ – <code>/addsale 5000 | 10 Movies | Mg Mg | @mgmg</code> (သို့) User ID ထည့်နိုင်သည်",
                parse_mode="HTML",
            )
            return
        pkg_label = parts[1]
        cust_name = parts[2] if len(parts) >= 3 and parts[2] else "Direct Customer"
        cust_uid, cust_un = parse_optional_uid_or_username(parts[3]) if len(parts) >= 4 else (0, "")
        if cust_uid:
            track_user_raw(cust_uid, cust_name, cust_un, "manual", force_save=False)
        order_id = f"MAN-{now_mm().strftime('%m%d')}-{secrets.token_hex(2).upper()}"
        now_str, today_s = now_mm_str(), today_mm_str()
        record = {
            "order_id": order_id, "bot_key": "manual", "bot_username": "Manual/Direct",
            "user_id": cust_uid, "user_name": cust_name, "username": cust_un,
            "package_key": "manual", "package_label": pkg_label, "amount": amt,
            "tx_id": "", "note": "Manual /addsale", "slip_hash": "",
            "status": "approved", "date": today_s, "approved_date": today_s,
            "created_at_str": now_str, "handled_by": message.from_user.id, "handled_at": now_str, "tracked_msgs": [],
        }
        with order_lock:
            db_data.setdefault("orders", []).append(record)
        save_db()
        b.reply_to(message, f"✅ <b>အပြင်ဝင်ငွေ စာရင်းသွင်းပြီး!</b> <code>{order_id}</code> ({fmt_ks(amt)})\n🗑️ ဖျက်ရန် (နှိပ် Copy): <code>/delorder {order_id}</code>", parse_mode="HTML")

    @b.message_handler(commands=["delorder"])
    def cmd_delorder(message):
        if not is_admin(message.chat.id):
            return
        parts = message.text.split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            b.reply_to(message, "⚠️ ဥပမာ – <code>/delorder ORD-1210-A1B2</code>", parse_mode="HTML")
            return
        oid = parts[1].strip().upper()
        revoked_note = ""
        with order_lock:
            order = find_order(oid)
            if not order:
                b.reply_to(message, f"❌ Order <code>{html.escape(oid)}</code> မတွေ့ပါ။", parse_mode="HTML")
                return
            if order.get("status") == "deleted":
                b.reply_to(message, f"⚠️ Order <code>{order['order_id']}</code> ကို ဖျက်ပြီးသားဖြစ်ပါသည်။", parse_mode="HTML")
                return

            was_approved = order.get("status") == "approved"
            old_amt = order.get("amount", 0)
            target_uid = int(order.get("user_id") or 0)
            order["status"] = "deleted"
            unlock_order_locks(order)

            if was_approved and target_uid:
                if order.get("is_credit") and int(order.get("credits_amount") or 0) > 0:
                    cr_sub = int(order["credits_amount"])
                    new_cr = change_user_credits(target_uid, -cr_sub)
                    revoked_note = f"\n🎟️ Credit <b>-{cr_sub}</b> ပြန်နုတ်ပြီး (လက်ကျန်: <b>{new_cr} Cr</b>)"
                elif order.get("grant_tiers"):
                    grants = list(order["grant_tiers"])
                    revoke_user_whitelist_tiers(target_uid, grants)
                    revoked_note = f"\n🔒 Whitelist (<b>{', '.join(f'{t}M' for t in grants)}</b>) ပြန်ရုပ်သိမ်းပြီး"
        save_db()

        admin_name = f"{message.from_user.first_name or ''} {message.from_user.last_name or ''}".strip() or "Admin"
        sync_order_messages(order, f"🗑️ <b>DELETED + REVOKED</b> by {html.escape(admin_name)} ({now_mm_str()})")
        b.reply_to(
            message,
            f"🗑️ Order <code>{order['order_id']}</code> ({fmt_ks(old_amt)}) ကို ဖျက်လိုက်ပြီး Slip/TxID Lock ပြန်ဖွင့်ပေးလိုက်ပါပြီ။"
            f"{revoked_note}\n\n"
            f"<i>(Customer က Channel ထဲ ဝင်ရောက်ပြီးသားဖြစ်နေပါက Channel Subscribers ထဲမှ Remove လုပ်ပေးပါ)</i>",
            parse_mode="HTML",
        )

    @b.message_handler(commands=["settings", "setting", "links", "payments"])
    def cmd_settings(message):
        if not is_admin(message.chat.id):
            return
        send_long_message(b, message.chat.id, build_settings_summary_text(bot_key), reply_to_msg=message)

    @b.message_handler(commands=["botopen"])
    def cmd_bot_open(message):
        if not is_admin(message.chat.id):
            return
        db_data["bot_open"] = True
        for bk in bots:
            db_data.setdefault("bot_states", {})[bk] = True
        save_db()
        b.reply_to(message, "🟢 <b>Bot အားလုံးကို ပြန်လည်ဖွင့်လှစ်ပြီးပါပြီ!</b>", parse_mode="HTML")

    @b.message_handler(commands=["botclose"])
    def cmd_bot_close(message):
        if not is_admin(message.chat.id):
            return
        db_data["bot_open"] = False
        save_db()
        b.reply_to(message, "🔴 <b>Bot အားလုံးကို ခေတ္တယာယီပိတ်ထားပြီးပါပြီ။</b>\n<i>(Posters နှင့် Admin Accounts များကို ဆက်ကြည့်နိုင်ပါသည်)</i>", parse_mode="HTML")

    @b.message_handler(commands=["sync"])
    def cmd_sync(message):
        if not is_admin(message.chat.id):
            return
        load_db()
        b.reply_to(message, "🔄 Database မှ Data အသစ်များကို Sync လုပ်ပြီးပါပြီ!")

    @b.message_handler(commands=["today"])
    def cmd_today(message):
        if not is_admin(message.chat.id):
            return
        t_str = today_mm_str()
        members = daily_members_log.get(t_str, set())
        if not members:
            b.reply_to(message, f"📅 ယနေ့ ({t_str}) ဝင်ရောက်လာသူ မရှိသေးပါ။")
        else:
            b.reply_to(message, f"📅 <b>ယနေ့ ({t_str}) ဝင်ရောက်လာသူများ ({len(members)} ဦး):</b>\n\n" + "\n".join(f"• {m}" for m in members), parse_mode="HTML")

    # ====================================================
    # ADMIN SUB-MENU RENDERERS
    # ====================================================
    def build_pending_view():
        pend = get_pending_orders()
        markup = InlineKeyboardMarkup(row_width=1)
        if not pend:
            markup.add(
                StyledButton("🔄 Refresh", callback_data="adm:pending", style="primary"),
                StyledButton("🔙 Admin Menu", callback_data="adm:main", style="danger"),
            )
            return "✅ <b>မစစ်ရသေးသော Payment Slip မရှိပါ!</b>\n\nအားလုံး စစ်ဆေးပြီးစီးနေပါသည်။", markup

        lines = [f"⏳ <b>မစစ်ရသေးသော Payment Slip များ ({len(pend)} ခု)</b>\n"]
        for i, o in enumerate(pend[:15], 1):
            tx = f" | Tx: <code>{html.escape(o['tx_id'])}</code>" if o.get("tx_id") else ""
            lines.append(
                f"{i}. <code>{html.escape(o['order_id'])}</code> — <b>{html.escape(o.get('user_name', '-'))}</b> (<code>{o.get('user_id', 0)}</code>)\n"
                f"   └ {html.escape(o.get('package_label', ''))} (<b>{fmt_ks(o.get('amount', 0))}</b>){tx}"
            )
            markup.add(StyledButton(f"🔎 {o['order_id']} စစ်ဆေးရန် ({fmt_ks(o.get('amount', 0))})", callback_data=f"adm:inspect_ord:{o['order_id']}", style="primary"))
        markup.add(
            StyledButton("🔄 Refresh", callback_data="adm:pending", style="success"),
            StyledButton("🔙 Admin Menu", callback_data="adm:main", style="danger"),
        )
        return "\n".join(lines), markup

    def render_pending_menu(call):
        txt, kb = build_pending_view()
        try:
            b.edit_message_text(txt, chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=kb)
        except Exception:
            b.send_message(call.message.chat.id, txt, parse_mode="HTML", reply_markup=kb)

    def send_inspect_order(chat_id: int, order: dict):
        action_kb = get_order_action_buttons(order)
        base_cap = order.get("base_caption") or f"🧾 <b>Order </b><code>{order['order_id']}</code>"
        photo_fids = order.get("photo_file_ids") or {}

        sent = None
        is_text = False
        fid = photo_fids.get(bot_key)
        if fid:
            try:
                sent = b.send_photo(chat_id, fid, caption=base_cap, parse_mode="HTML", reply_markup=action_kb)
            except Exception:
                sent = None

        if not sent and photo_fids:
            for src_bk, src_fid in photo_fids.items():
                src_bot = bots.get(src_bk)
                if not src_bot or not src_fid:
                    continue
                try:
                    finfo = src_bot.get_file(src_fid)
                    raw = src_bot.download_file(finfo.file_path)
                    bio = io.BytesIO(raw)
                    bio.name = f"{order['order_id']}.jpg"
                    sent = b.send_photo(chat_id, bio, caption=base_cap, parse_mode="HTML", reply_markup=action_kb)
                    if sent and sent.photo:
                        photo_fids[bot_key] = sent.photo[-1].file_id
                    break
                except Exception:
                    continue

        if not sent:
            is_text = True
            sent = b.send_message(chat_id, base_cap, parse_mode="HTML", reply_markup=action_kb)

        with order_lock:
            order.setdefault("tracked_msgs", []).append({
                "bot_key": bot_key, "chat_id": chat_id, "message_id": sent.message_id, "is_text": is_text,
            })
        save_db()

    def render_movie_hub_menu(call):
        hub_link = (db_data.get("movie_hub_link") or "").strip()
        hub_cid = db_data.get("movie_hub_chat_id")
        hub_title = db_data.get("movie_hub_title") or (str(hub_cid) if hub_cid else "")

        link_line = f"🔗 <b>Invite Link:</b> {html.escape(hub_link)}" if hub_link else "🔗 <b>Invite Link:</b> <i>မထည့်ရသေးပါ (မထည့်ပါက Poster Link ကို ယာယီသုံးမည်)</i>"
        id_line = f"🆔 <b>Channel ID:</b> <b>{html.escape(hub_title)}</b> (<code>{hub_cid}</code>)" if hub_cid else "🆔 <b>Channel ID:</b> <i>မချိတ်ရသေးပါ</i>"

        kb = InlineKeyboardMarkup(row_width=1)
        kb.add(
            StyledButton("🔗 Main Channel Invite Link ထည့် / ပြင်မည်", callback_data="adm:set_hub_link", style="success"),
            StyledButton("🆔 Main Channel ID ချိတ်မည် (Forward / ID)", callback_data="adm:set_hub_id", style="primary"),
            StyledButton("🗑️ Main Channel ချိတ်ဆက်မှု ဖျက်မည်", callback_data="adm:clear_hub", style="danger"),
            StyledButton("🔙 နောက်ပြန်သွားမည်", callback_data="adm:menu_vip_admin", style="primary"),
        )
        b.edit_message_text(
            f"🎬 <b>1-Movie Main Channel (Link များ စုထားရာ)</b>\n\n"
            f"<blockquote>"
            f"{link_line}\n"
            f"{id_line}\n\n"
            f"📌 <i>1-Movie Credit Order ကို Approve နှိပ်သည်နှင့် Customer ဆီ ဤ Channel Link ကို တန်းပို့ပေးပါမည်။ "
            f"Channel ID ချိတ်ပြီး Join Request ဖွင့်ထားပါက Credit ≥ 1 ရှိသူကို Credit မနုတ်ဘဲ ဝင်ခွင့်ပေးပြီး၊ 0 Credit ဆို Auto-Decline လုပ်ပေးပါမည်။</i>"
            f"</blockquote>",
            chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True,
        )

    def render_vip_admin_menu(call):
        kb = InlineKeyboardMarkup(row_width=1)
        hub_ok = "✅" if (db_data.get("movie_hub_link") and db_data.get("movie_hub_chat_id")) else "⚙️"
        kb.add(StyledButton(f"{hub_ok} 1-Movie Main Channel (Link & ID) စီမံရန်", callback_data="adm:menu_movie_hub", style="success"))
        for ck in get_sorted_credit_keys():
            cp = db_data["credit_packages"][ck]
            icon = "🟢" if cp.get("open", True) else "🔴"
            kb.add(StyledButton(f"{icon} 🎟️ {cp['label']} – {cp['price']}", callback_data=f"adm:cr_detail:{ck}", style="success" if cp.get("open", True) else "danger"))
        for k in get_standard_pkg_keys():
            pkg = db_data["packages"][k]
            icon = "🟢" if pkg.get("open", True) else "🔴"
            kb.add(StyledButton(f"{icon} 🎬 {pkg['label']} – {pkg['price']} (Links: {len(pkg.get('links', []))})", callback_data=f"adm:pkg_detail:{k}", style="primary" if pkg.get("open", True) else "danger"))
        kb.add(
            StyledButton("➕ VIP Package အသစ်ထည့်ရန် (ဥပမာ 40M)", callback_data="adm:add_pkg", style="success"),
            StyledButton("🔙 Admin Menu", callback_data="adm:main", style="danger"),
        )
        b.edit_message_text("📦 <b>VIP Package နှင့် 1-Movie Credit စီမံခန်း</b>\n<i>(ပြင်လိုသော Package ကို နှိပ်ပါ)</i>", chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=kb)

    def render_up_admin_menu(call):
        kb = InlineKeyboardMarkup(row_width=1)
        for k in get_upgrade_pkg_keys():
            pkg = db_data["packages"][k]
            icon = "🟢" if pkg.get("open", True) else "🔴"
            kb.add(StyledButton(f"{icon} {pkg['label']} – {pkg['price']}", callback_data=f"adm:pkg_detail:{k}", style="primary" if pkg.get("open", True) else "danger"))
        kb.add(
            StyledButton("➕ Upgrade အသစ်ထည့်ရန် (Auto Emoji)", callback_data="adm:add_upgrade", style="success"),
            StyledButton("🔙 Admin Menu", callback_data="adm:main", style="danger"),
        )
        b.edit_message_text("🔄 <b>သက်တမ်းတိုး Upgrade စီမံခန်း</b>\n<i>(ပြင်လိုသော Upgrade ကို နှိပ်ပါ)</i>", chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=kb)

    def render_credit_detail(call, ck: str):
        cp = db_data.get("credit_packages", {}).get(ck)
        if not cp:
            return render_vip_admin_menu(call)
        is_on = cp.get("open", True)
        hub_link = (db_data.get("movie_hub_link") or "").strip() or "မထည့်ရသေးပါ"
        kb = InlineKeyboardMarkup(row_width=1)
        kb.add(
            StyledButton(f"အခြေအနေ: {'🟢 ဖွင့်ထားသည် (နှိပ်၍ပိတ်)' if is_on else '🔴 ပိတ်ထားသည် (နှိပ်၍ဖွင့်)'}", callback_data=f"adm:cr_toggle:{ck}", style="success" if is_on else "danger"),
            StyledButton(f"✏️ ဈေးနှုန်းပြင်ရန် ({cp['price']})", callback_data=f"adm:cr_price:{ck}", style="primary"),
            StyledButton(f"🎟️ Credit အရေအတွက် ပြင်ရန် ({cp['credits']} Credits)", callback_data=f"adm:cr_qty:{ck}", style="primary"),
            StyledButton("🔗 1-Movie Main Channel (Link & ID) ပြင်ရန်", callback_data="adm:menu_movie_hub", style="success"),
            StyledButton("🔙 နောက်ပြန်သွားမည်", callback_data="adm:menu_vip_admin", style="danger"),
        )
        b.edit_message_text(
            f"🎟️ <b>1-Movie Credit Package: {html.escape(cp['label'])}</b>\n\n"
            f"💰 ဈေးနှုန်း: <b>{html.escape(cp['price'])}</b>\n"
            f"🎟️ ရရှိမည့် Credit: <b>{cp['credits']} Credits</b>\n"
            f"🔗 Main Channel Link: {html.escape(hub_link)}",
            chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True,
        )

    def render_pkg_detail(call, k: str):
        pkg = db_data.get("packages", {}).get(k)
        if not pkg:
            return render_vip_admin_menu(call)
        is_up = bool(pkg.get("is_upgrade") or str(k).startswith("up_"))
        is_on = pkg.get("open", True)
        grants = pkg.get("grant_tiers") or []
        g_txt = ", ".join(f"{t}M" for t in grants) if grants else "မသတ်မှတ်ရသေး"
        links = pkg.get("links", [])
        back_cb = "adm:menu_up_admin" if is_up else "adm:menu_vip_admin"

        kb = InlineKeyboardMarkup(row_width=1)
        kb.add(
            StyledButton(f"အခြေအနေ: {'🟢 ဖွင့် (နှိပ်၍ပိတ်)' if is_on else '🔴 ပိတ် (နှိပ်၍ဖွင့်)'}", callback_data=f"adm:pkg_toggle:{k}", style="success" if is_on else "danger"),
            StyledButton(f"✏️ ဈေးနှုန်းပြင်ရန် ({pkg['price']})", callback_data=f"adm:pkg_price:{k}", style="primary"),
            StyledButton(f"🔗 Invite Link များ ({len(links)} ခု)", callback_data=f"adm:pkg_links:{k}", style="primary"),
            StyledButton(f"🏅 One-Time Group များ [{g_txt}]", callback_data=f"adm:pkg_grants:{k}", style="primary"),
            StyledButton("🗑️ ဤ Package ကို ဖျက်မည်", callback_data=f"adm:pkg_del:{k}", style="danger"),
            StyledButton("🔙 နောက်ပြန်သွားမည်", callback_data=back_cb, style="primary"),
        )
        b.edit_message_text(
            f"📦 <b>{html.escape(pkg['label'])}</b>\n\n"
            f"💰 ဈေးနှုန်း: <b>{html.escape(pkg['price'])}</b>\n"
            f"🏅 Approve ပြီးလျှင် ၁ ကြိမ်ဝင်ခွင့်ပြုမည့် Groups: <b>{html.escape(g_txt)}</b>\n"
            f"🔗 သီးသန့် Link များ: <b>{len(links)} ခု</b> <i>(0 ဖြစ်ပါက ခွင့်ပြု Group Link များကို အလိုအလျောက် စုပို့ပေးမည်)</i>",
            chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=kb,
        )

    def render_pkg_links_detail(call, k: str):
        pkg = db_data.get("packages", {}).get(k)
        if not pkg:
            return render_vip_admin_menu(call)
        links = pkg.get("links", [])
        lines = []
        kb = InlineKeyboardMarkup(row_width=1)
        kb.add(StyledButton(f"➕ {pkg['label']} ထဲ Link အသစ်ထည့်ရန်", callback_data=f"adm:pkg_addlink:{k}", style="success"))
        for i, item in enumerate(links):
            nm = item.get("name") or f"Link {i + 1}"
            lines.append(f"{i + 1}. <b>{html.escape(nm)}</b>: {item['url']}")
            kb.add(StyledButton(f"🗑️ ဖျက်ရန် – {i + 1}. {nm[:24]}", callback_data=f"adm:pkg_dellink:{k}:{i}", style="danger"))
        kb.add(StyledButton("🔙 နောက်ပြန်သွားမည်", callback_data=f"adm:pkg_detail:{k}", style="primary"))
        b.edit_message_text(
            f"🔗 <b>{html.escape(pkg['label'])} – Invite Links</b>\n\n" + ("\n".join(lines) if lines else "သီးသန့် Link မထည့်ရသေးပါ (ခွင့်ပြု Group များ၏ Link ကို အလိုအလျောက် ပို့ပေးပါမည်)။"),
            chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True,
        )

    def render_pkg_grants_detail(call, k: str):
        pkg = db_data.get("packages", {}).get(k)
        if not pkg:
            return render_vip_admin_menu(call)
        grants = set(pkg.get("grant_tiers") or [])
        kb = InlineKeyboardMarkup(row_width=2)
        btns = []
        for tk in get_sorted_tier_keys():
            on = str(tk) in grants
            btns.append(StyledButton(f"{'✅' if on else '⬜'} {tk}M", callback_data=f"adm:pkg_togglegrant:{k}:{tk}", style="success" if on else "primary"))
        for i in range(0, len(btns), 2):
            kb.row(*btns[i:i + 2])
        kb.add(StyledButton("🔙 နောက်ပြန်သွားမည်", callback_data=f"adm:pkg_detail:{k}", style="danger"))
        b.edit_message_text(
            f"🏅 <b>{html.escape(pkg['label'])} – One-Time Group များ</b>\n\n"
            f"<i>ဤ Package ကို Admin Approve နှိပ်လိုက်သည်နှင့် Customer ကို ၁ ကြိမ်ဝင်ခွင့်ပြုမည့် Group များကို အမှန်ခြစ်ရွေးထားပါ-</i>",
            chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=kb,
        )

    def render_bot_toggles(call):
        kb = InlineKeyboardMarkup(row_width=1)
        for bk in bots:
            is_on = bool(db_data.get("bot_states", {}).get(bk, True))
            uname = bot_usernames.get(bk, bk)
            kb.add(StyledButton(f"@{uname} ({bk}) : {'🟢 ဖွင့်' if is_on else '🔴 ပိတ်'}", callback_data=f"adm:toggle_single_bot:{bk}", style="success" if is_on else "danger"))
        kb.add(StyledButton("🔙 Admin Menu", callback_data="adm:main", style="primary"))
        b.edit_message_text("🎛️ <b>Bot တစ်ကောင်ချင်းစီ အဖွင့် / အပိတ်</b>", chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=kb)

    def render_tiers_menu(call):
        kb = InlineKeyboardMarkup(row_width=1)
        lines = []
        for tk in get_sorted_tier_keys():
            tg = db_data["tier_groups"][tk]
            cid = tg.get("chat_id")
            if cid:
                lines.append(f"✅ <b>{html.escape(tg['slot'])}</b>\n   └ {html.escape(tg.get('title') or str(cid))} (<code>{cid}</code>)")
                kb.add(StyledButton(f"✏️ {tg['slot']} ပြောင်း / ဖျက်ရန်", callback_data=f"adm:tier_detail:{tk}", style="success"))
            else:
                lines.append(f"⚪ <b>{html.escape(tg['slot'])}</b> – <i>မချိတ်ရသေးပါ</i>")
                kb.add(StyledButton(f"➕ {tg['slot']} ချိတ်ဆက်ရန်", callback_data=f"adm:set_tier:{tk}", style="primary"))
        kb.add(StyledButton("🔙 Admin Menu", callback_data="adm:main", style="danger"))
        b.edit_message_text(
            "🏅 <b>Tier Group ID များ (P.1 / P.2 / P.3)</b>\n\n"
            "<blockquote>10M / 20M / 30M Group များကို One-Time Whitelist စစ်ဆေးမှုနှင့် 1-Movie Credit မှ ခွဲခြားထိန်းချုပ်ရန် ဤနေရာတွင် ချိတ်ထားပေးပါ။</blockquote>\n\n"
            + "\n".join(lines),
            chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=kb,
        )

    def render_tier_detail(call, tk: str):
        tg = db_data.get("tier_groups", {}).get(tk)
        if not tg:
            return render_tiers_menu(call)
        kb = InlineKeyboardMarkup(row_width=1)
        kb.add(
            StyledButton("🔄 Channel အသစ် ပြန်ချိတ်မည်", callback_data=f"adm:set_tier:{tk}", style="primary"),
            StyledButton("🗑️ ချိတ်ဆက်မှု ဖျက်မည်", callback_data=f"adm:clear_tier:{tk}", style="danger"),
            StyledButton("🔙 နောက်ပြန်သွားမည်", callback_data="adm:menu_tiers", style="primary"),
        )
        b.edit_message_text(
            f"🏅 <b>{html.escape(tg['slot'])}</b>\n\n📢 Channel: <b>{html.escape(tg.get('title') or '-')}</b>\n🆔 ID: <code>{tg.get('chat_id') or '-'}</code>",
            chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=kb,
        )

    def render_pays_menu(call):
        kb = InlineKeyboardMarkup(row_width=1)
        kb.add(
            StyledButton("➕ ငွေလွှဲအကောင့် အသစ်ထည့်ရန်", callback_data="adm:add_pay", style="success"),
            StyledButton("🗑️ ရှိပြီးသားအကောင့် ဖျက်ရန်", callback_data="adm:del_pay_list", style="danger"),
            StyledButton("🔙 Admin Menu", callback_data="adm:main", style="primary"),
        )
        b.edit_message_text(f"💳 <b>ငွေလွှဲအကောင့် စီမံခန်း</b>\n\n<blockquote>{format_payments_block()}</blockquote>", chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=kb)

    def render_admins_menu(call):
        accs = db_data.get("admin_accounts", [])
        lines = [f"{i}. <b>{html.escape(a['username'])}</b>" + (f" – {html.escape(a['role'])}" if a.get("role") else "") for i, a in enumerate(accs, 1)]
        kb = InlineKeyboardMarkup(row_width=1)
        kb.add(
            StyledButton("➕ Admin Account အသစ်ထည့်ရန်", callback_data="adm:add_admin_acc", style="success"),
            StyledButton("🗑️ Admin Account ဖျက်ရန်", callback_data="adm:del_admin_list", style="danger"),
            StyledButton("🔙 Admin Menu", callback_data="adm:main", style="primary"),
        )
        b.edit_message_text(
            "📞 <b>ဆက်သွယ်ရန် Admin Accounts စီမံခန်း</b>\n\n<blockquote>" + ("\n".join(lines) if lines else "မထည့်ရသေးပါ") + "</blockquote>",
            chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=kb,
        )

    def render_welcome_menu(call):
        cur = (db_data.get("welcome_text") or "").strip()
        preview = html.escape(cur) if cur else DEFAULT_WELCOME_TEXT
        kb = InlineKeyboardMarkup(row_width=1)
        kb.add(
            StyledButton("✏️ Welcome စာသား အသစ်ပြင်မည်", callback_data="adm:edit_welcome", style="success"),
            StyledButton("🔄 မူလစာသား ပြန်ထားမည်", callback_data="adm:reset_welcome", style="primary"),
            StyledButton("🔙 Admin Menu", callback_data="adm:main", style="danger"),
        )
        b.edit_message_text(
            f"📝 <b>လက်ရှိ /start Welcome စာသား</b>\n\n<blockquote>{preview}</blockquote>",
            chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=kb,
        )

    def render_video_menu(call):
        tv = db_data.get("tutorial_video") or {}
        has_v = has_tutorial_video()
        status_txt = (
            f"✅ <b>Video ထည့်ပြီးသား</b> (Updated: {html.escape(tv.get('updated_at') or '-')})"
            if has_v
            else "⚠️ <b>Video မထည့်ရသေးပါ</b>"
        )
        kb = InlineKeyboardMarkup(row_width=1)
        kb.add(StyledButton("➕ Video အသစ်တင် / ပြောင်းမည်", callback_data="adm:upload_video", style="success"))
        if has_v:
            kb.add(
                StyledButton("▶️ လက်ရှိ Video စမ်းကြည့်မည်", callback_data="adm:preview_video", style="primary"),
                StyledButton("🗑️ လက်ရှိ Video ဖျက်မည်", callback_data="adm:del_video", style="danger"),
            )
        kb.add(StyledButton("🔙 Admin Menu", callback_data="adm:main", style="primary"))
        b.edit_message_text(f"🎥 <b>အသုံးပြုနည်း Video စီမံခန်း</b>\n\n{status_txt}", chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=kb)

    # ====================================================
    # CALLBACK QUERY HANDLER
    # ====================================================
    @b.callback_query_handler(func=lambda call: True)
    def handle_callbacks(call):
        data = call.data
        user = call.from_user
        uid = user.id
        full_name = f"{user.first_name or ''} {user.last_name or ''}".strip() or "Customer"

        if not is_admin(uid):
            track_user(user, bot_key)

        # --- Customer Navigation ---
        if data == "bot_closed_notice":
            b.answer_callback_query(call.id, "⚠️ VIP Member လက်ခံခြင်း ခေတ္တယာယီပိတ်ထားပါသည်။ Posters နှင့် Admin Accounts များကို ဆက်ကြည့်နိုင်ပါသည်။", show_alert=True)
            return

        if data == "menu_main":
            b.answer_callback_query(call.id)
            try:
                b.edit_message_text(
                    build_welcome_message(bot_key, user),
                    chat_id=call.message.chat.id, message_id=call.message.message_id,
                    parse_mode="HTML", reply_markup=get_welcome_buttons(bot_key, uid, full_name), disable_web_page_preview=True,
                )
            except Exception:
                send_home_menu(call.message.chat.id, user, attach_reply_kb=False)
            return

        if data == "menu_vip":
            if not is_bot_open(bot_key) and not is_admin(uid):
                b.answer_callback_query(call.id, "⚠️ VIP Member လက်ခံခြင်း ခေတ္တယာယီပိတ်ထားပါသည်။", show_alert=True)
                return
            b.answer_callback_query(call.id)
            try:
                b.edit_message_text(build_vip_menu_message(uid), chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=get_vip_menu_buttons(uid))
            except Exception:
                b.send_message(call.message.chat.id, build_vip_menu_message(uid), parse_mode="HTML", reply_markup=get_vip_menu_buttons(uid))
            return

        if data == "menu_credits":
            if not is_bot_open(bot_key) and not is_admin(uid):
                b.answer_callback_query(call.id, "⚠️ VIP Member လက်ခံခြင်း ခေတ္တယာယီပိတ်ထားပါသည်။", show_alert=True)
                return
            b.answer_callback_query(call.id)
            try:
                b.edit_message_text(build_credits_menu_message(uid), chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=get_credits_menu_buttons())
            except Exception:
                b.send_message(call.message.chat.id, build_credits_menu_message(uid), parse_mode="HTML", reply_markup=get_credits_menu_buttons())
            return

        if data == "menu_upgrades":
            if not is_bot_open(bot_key) and not is_admin(uid):
                b.answer_callback_query(call.id, "⚠️ VIP Member လက်ခံခြင်း ခေတ္တယာယီပိတ်ထားပါသည်။", show_alert=True)
                return
            b.answer_callback_query(call.id)
            try:
                b.edit_message_text(build_upgrade_list_message(), chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=get_upgrade_menu_buttons())
            except Exception:
                b.send_message(call.message.chat.id, build_upgrade_list_message(), parse_mode="HTML", reply_markup=get_upgrade_menu_buttons())
            return

        if data == "menu_contacts":
            b.answer_callback_query(call.id)
            txt, kb = build_contacts_screen(bot_key)
            try:
                b.edit_message_text(txt, chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
            except Exception:
                b.send_message(call.message.chat.id, txt, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
            return

        if data == "my_orders":
            b.answer_callback_query(call.id)
            txt, kb = build_my_vip_access(bot_key, uid, full_name)
            try:
                b.edit_message_text(txt, chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
            except Exception:
                b.send_message(call.message.chat.id, txt, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
            return

        if data == "show_guide_video":
            b.answer_callback_query(call.id)
            send_guide_screen(call.message.chat.id, user)
            return

        # --- Customer 1-Movie Credit Payment Screen ---
        if data.startswith("cr_"):
            if not is_bot_open(bot_key) and not is_admin(uid):
                b.answer_callback_query(call.id, "⚠️ ခေတ္တယာယီပိတ်ထားပါသည်။", show_alert=True)
                return
            ck = data[3:]
            cp = db_data.get("credit_packages", {}).get(ck)
            if not cp or (not cp.get("open", True) and not is_admin(uid)):
                b.answer_callback_query(call.id, "ဤ Credit Package ကို ပိတ်ထားပါသည်။", show_alert=True)
                return
            b.answer_callback_query(call.id)
            kb = InlineKeyboardMarkup(row_width=1)
            up_btn = make_upload_button(bot_key, uid, full_name, ck, f"🧾 ငွေလွှဲပြေစာ ပို့ရန် ({cp['price']})")
            if up_btn:
                kb.add(up_btn)
            kb.add(StyledButton("🔙 Credit ပြန်ရွေးမည်", callback_data="menu_credits", style="danger"))
            msg_text = (
                f"✦ <b>1-Movie Credit ဝယ်ယူရန်</b> ✦\n\n"
                f"🎟️ <b>ရွေးချယ်မှု:</b> {html.escape(cp['label'])}\n"
                f"💰 <b>ကျသင့်ငွေ:</b> <b>{html.escape(cp['price'])}</b>\n\n"
                f"<blockquote>{format_payments_block()}</blockquote>\n\n"
                f"{CREDIT_USE_WARNING}\n\n"
                f"📌 ငွေလွှဲပြီး ပြေစာတင်ပေးပါ — Admin Team မှ စစ်ဆေးအတည်ပြုပြီးသည်နှင့် <b>+{cp['credits']} Credits</b> နှင့် 1-Movie Channel ဝင်ရောက်ခွင့် ပေးပို့ပေးပါမည် 🙏"
            )
            try:
                b.edit_message_text(msg_text, chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=kb)
            except Exception:
                b.send_message(call.message.chat.id, msg_text, parse_mode="HTML", reply_markup=kb)
            return

        # --- Customer VIP / Upgrade Payment Screen ---
        if data.startswith("pkg_"):
            if not is_bot_open(bot_key) and not is_admin(uid):
                b.answer_callback_query(call.id, "⚠️ ခေတ္တယာယီပိတ်ထားပါသည်။", show_alert=True)
                return
            pkg_key = data.split("_", 1)[1]
            pkg = db_data["packages"].get(pkg_key)
            if not pkg:
                b.answer_callback_query(call.id, "Package မတွေ့ပါ။")
                return
            if not pkg.get("open", True) and not is_admin(uid):
                b.answer_callback_query(call.id, f"🔴 {pkg.get('label')} ကို ခေတ္တယာယီပိတ်ထားပါသည်။", show_alert=True)
                return
            b.answer_callback_query(call.id)
            is_up = bool(pkg.get("is_upgrade") or pkg_key.startswith("up_"))
            kb = InlineKeyboardMarkup(row_width=1)
            up_btn = make_upload_button(bot_key, uid, full_name, pkg_key, f"🧾 ငွေလွှဲပြေစာ ပို့ရန် ({pkg['price']})")
            if up_btn:
                kb.add(up_btn)
            kb.add(StyledButton("🔙 Package ပြန်ရွေးမည်", callback_data="menu_upgrades" if is_up else "menu_vip", style="danger"))
            msg_text = (
                f"✦ <b>ငွေလွှဲရန် အချက်အလက်</b> ✦\n\n"
                f"👑 <b>Package:</b> {html.escape(pkg['label'])}\n"
                f"💰 <b>ကျသင့်ငွေ:</b> <b>{html.escape(pkg['price'])}</b>\n\n"
                f"<blockquote>{format_payments_block()}</blockquote>\n\n"
                f"{VIP_ONE_TIME_WARNING}\n\n"
                f"📌 ငွေလွှဲပြီးပါက အောက်ပါခလုတ်မှ မူရင်းပြေစာပုံနှင့် Transaction ID ကို ပေးပို့ပေးပါ — "
                f"Admin Team မှ စစ်ဆေးအတည်ပြုပြီးသည်နှင့် <b>VIP Channel Link</b> ကို ပေးပို့ပေးပါမည် 🙏"
            )
            try:
                b.edit_message_text(msg_text, chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=kb)
            except Exception:
                b.send_message(call.message.chat.id, msg_text, parse_mode="HTML", reply_markup=kb)
            return

        # --- Admin-Only Callbacks ---
        if not is_admin(uid):
            b.answer_callback_query(call.id, "⛔ Admin သီးသန့်ဖြစ်ပါသည်။", show_alert=True)
            return

        # --- Order Approve / Edit Amount / Reject ---
        if data.startswith("ord:"):
            parts = data.split(":")
            action, order_id = parts[1], parts[2]
            order = find_order(order_id)
            if not order:
                b.answer_callback_query(call.id, "❌ Order မှတ်တမ်း မတွေ့ပါ။", show_alert=True)
                return

            if action == "acc":
                finalize_order_approve(order, order.get("amount", 0), user, call, b)
                return
            if action == "edit":
                if order.get("status") != "pending":
                    b.answer_callback_query(call.id, f"⚠️ ဤ Order ကို {order.get('status')} လုပ်ပြီးသားဖြစ်ပါသည်။", show_alert=True)
                    return
                b.answer_callback_query(call.id, "ငွေပမာဏအမှန်ကို ရွေးချယ်ပါ")
                b.edit_message_reply_markup(call.message.chat.id, call.message.message_id, reply_markup=get_edit_amount_buttons(order_id))
                return
            if action == "back":
                b.answer_callback_query(call.id)
                b.edit_message_reply_markup(call.message.chat.id, call.message.message_id, reply_markup=get_order_action_buttons(order))
                return
            if action == "setamt":
                finalize_order_approve(order, int(parts[3]), user, call, b)
                return
            if action == "custom":
                if order.get("status") != "pending":
                    b.answer_callback_query(call.id, f"⚠️ ဤ Order ကို {order.get('status')} လုပ်ပြီးသားဖြစ်ပါသည်။", show_alert=True)
                    return
                admin_states[(bot_key, uid)] = {"action": "approve_custom_amt", "order_id": order_id}
                b.answer_callback_query(call.id)
                b.send_message(uid, f"✍️ Order <code>{order_id}</code> အတွက် <b>ငွေပမာဏ (ဂဏန်းသီးသန့်)</b> ရိုက်ထည့်ပေးပါ (ဥပမာ – <code>3000</code>)", parse_mode="HTML", reply_markup=build_cancel_kb())
                return
            if action == "rej":
                finalize_order_reject(order, user, call, b)
                return

        # --- Manual Join Request Accept / Decline ---
        if data.startswith("jr:"):
            _, action, cid_s, tid_s = data.split(":")
            chat_id, target_id = int(cid_s), int(tid_s)
            jr_key = f"{chat_id}:{target_id}"
            handled_bot_name = bot_usernames.get(bot_key, bot_key)

            with jr_lock:
                jr_entry = join_requests.get(jr_key)
                if jr_entry and jr_entry.get("status") != "pending":
                    b.answer_callback_query(call.id, "⚠️ ဤ Join Request ကို လုပ်ဆောင်ပြီးသားဖြစ်ပါသည်။", show_alert=True)
                    return

            if action == "acc":
                ok = try_approve_join_request(b, chat_id, target_id)
                status_val = "approved"
                status_line = f"✅ <b>[Admin ({html.escape(full_name)}) မှ @{html.escape(handled_bot_name)} တွင် လက်ခံပြီးပါပြီ]</b>"
                cust_msg = "✨ <b>VIP ဝင်ရောက်ခွင့် အတည်ပြုပြီးပါပြီ</b>\n\nလူကြီးမင်း၏ Channel ဝင်ရောက်ခွင့်ကို Admin Team မှ အတည်ပြုပေးလိုက်ပါပြီ — ဝင်ရောက်ကြည့်ရှုနိုင်ပါပြီ ခင်ဗျာ 🙏"
                toast = "✅ လက်ခံပြီးပါပြီ!"
                if ok:
                    ch_t = (jr_entry or {}).get("channel_title") or "VIP Channel"
                    log_user_activity(target_id, "manual_join", ch_t, "✅ (Admin Accepted)")
                    save_db()
            else:
                ok = try_decline_join_request(b, chat_id, target_id)
                status_val = "declined"
                status_line = f"❌ <b>[Admin ({html.escape(full_name)}) မှ @{html.escape(handled_bot_name)} တွင် ငြင်းပယ်ပြီးပါပြီ]</b>"
                cust_msg = "🔒 <b>VIP ဝင်ရောက်ခွင့် မရှိသေးပါ</b>\n\nလူကြီးမင်း၏ Request ကို ခေတ္တပယ်ဖျက်ထားပါသည်။ ငွေလွှဲပြေစာ ပေးပို့အတည်ပြုပြီးမှ ပြန်လည်ဝင်ရောက်ပေးပါရန် မေတ္တာရပ်ခံအပ်ပါသည် 🙏"
                toast = "❌ ငြင်းပယ်ပြီးပါပြီ!"

            if not ok:
                b.answer_callback_query(call.id, "⚠️ Telegram တွင် လုပ်ဆောင်မရပါ (Request သက်တမ်းကုန်ခြင်း ဖြစ်နိုင်သည်)", show_alert=True)
                return

            with jr_lock:
                if jr_entry:
                    jr_entry["status"] = status_val
                    jr_entry["status_line"] = status_line
                    tracked = copy.deepcopy(jr_entry)
                else:
                    tracked = None

            if tracked:
                sync_join_request_messages(tracked, status_line)
            else:
                try:
                    b.edit_message_text((call.message.text or "") + f"\n\n{status_line}", chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=None)
                except Exception:
                    pass
            try:
                b.send_message(target_id, cust_msg, parse_mode="HTML")
            except Exception:
                pass
            b.answer_callback_query(call.id, toast)
            return

        # --- Admin Panel Callbacks ---
        if data.startswith("adm:"):
            if data in ("adm:main", "adm:cancel"):
                admin_states.pop((bot_key, uid), None)
                b.answer_callback_query(call.id)
                try:
                    b.edit_message_text(build_admin_dashboard_text(bot_key), chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=build_admin_main_kb())
                except Exception:
                    b.send_message(call.message.chat.id, build_admin_dashboard_text(bot_key), parse_mode="HTML", reply_markup=build_admin_main_kb())
                return

            if data == "adm:pending":
                b.answer_callback_query(call.id)
                return render_pending_menu(call)

            if data.startswith("adm:inspect_ord:"):
                oid = data.split(":", 2)[2]
                order = find_order(oid)
                if not order or order.get("status") != "pending":
                    b.answer_callback_query(call.id, "⚠️ ဤ Order ကို စစ်ဆေးပြီးသားဖြစ်နေပါသည်။", show_alert=True)
                    return render_pending_menu(call)
                b.answer_callback_query(call.id, f"🔎 {oid} ဖွင့်ပေးနေပါသည်...")
                send_inspect_order(call.message.chat.id, order)
                return

            # --- CRM Profile Card & Live Refresh ---
            if data.startswith("adm:uprof:") or data.startswith("adm:uprof_refresh:"):
                is_ref = data.startswith("adm:uprof_refresh:")
                t_uid = int(data.split(":", 2)[2])
                b.answer_callback_query(call.id, "🔄 Live Group အခြေအနေ ပြန်စစ်ပြီးပါပြီ" if is_ref else "🔍 Profile ဖွင့်နေပါသည်...")
                txt, kb = build_customer_profile_card(t_uid)
                if len(txt) <= 3850:
                    try:
                        b.edit_message_text(txt, chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
                        return
                    except Exception as e:
                        if "message is not modified" in str(e).lower():
                            return
                send_long_message(b, call.message.chat.id, txt, reply_markup=kb)
                return

            if data.startswith("adm:open_uaccess:"):
                t_uid = int(data.split(":", 2)[2])
                b.answer_callback_query(call.id)
                txt, kb = build_user_access_card(t_uid)
                try:
                    b.edit_message_text(txt, chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=kb)
                except Exception:
                    b.send_message(call.message.chat.id, txt, parse_mode="HTML", reply_markup=kb)
                return

            # --- 1-Movie Main Hub Channel Management ---
            if data == "adm:menu_movie_hub":
                b.answer_callback_query(call.id)
                return render_movie_hub_menu(call)

            if data == "adm:set_hub_link":
                admin_states[(bot_key, uid)] = {"action": "set_hub_link"}
                b.answer_callback_query(call.id)
                b.edit_message_text(
                    "🔗 <b>1-Movie Main Channel Invite Link ထည့်ရန်</b>\n\n"
                    "1-Movie ဇာတ်ကား Link များ စုထားသော Channel ၏ Invite Link (<code>https://t.me/+xxx</code>) ကို ပို့ပေးပါ။",
                    chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=build_cancel_kb(),
                )
                return

            if data == "adm:set_hub_id":
                admin_states[(bot_key, uid)] = {"action": "set_hub_id"}
                b.answer_callback_query(call.id)
                b.edit_message_text(
                    "🆔 <b>1-Movie Main Channel ID ချိတ်ဆက်ရန်</b>\n\n"
                    "ထို Main Channel ထဲမှ စာ (သို့) ပုံတစ်ခုကို ဤ Bot ထံ <b>Forward</b> ပို့ပေးပါ "
                    "(သို့မဟုတ်) <code>-100xxxxxxxxxx</code> ID ဂဏန်းကို တိုက်ရိုက်ရိုက်ပို့ပေးပါ။",
                    chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=build_cancel_kb(),
                )
                return

            if data == "adm:clear_hub":
                db_data["movie_hub_link"] = ""
                db_data["movie_hub_chat_id"] = None
                db_data["movie_hub_title"] = ""
                save_db()
                b.answer_callback_query(call.id, "🗑️ 1-Movie Main Channel ချိတ်ဆက်မှု ဖျက်ပြီးပါပြီ", show_alert=True)
                return render_movie_hub_menu(call)

            # --- Customer Credit & Whitelist Card ---
            if data == "adm:user_access_prompt":
                admin_states[(bot_key, uid)] = {"action": "user_access_wait"}
                b.answer_callback_query(call.id)
                b.edit_message_text(
                    "🎟️ <b>Credit နှင့် Whitelist စီမံရန်</b>\n\n"
                    "Customer ၏ <b>User ID</b> (သို့) <b>@username</b> ကို ရိုက်ပို့ပါ\n"
                    "<i>(သို့မဟုတ် ထို Customer ပို့ထားသော စာတစ်ကြောင်းကို ဤ Bot ထံ Forward ပို့ပေးပါ)</i>",
                    chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=build_cancel_kb(),
                )
                return

            if data.startswith("adm:ucr:"):
                _, _, t_uid_s, delta_s = data.split(":")
                t_uid, delta = int(t_uid_s), int(delta_s)
                with order_lock:
                    new_bal = change_user_credits(t_uid, delta)
                save_db()
                b.answer_callback_query(call.id, f"🎟️ Credit {delta:+d} → လက်ကျန်: {new_bal}")
                txt, kb = build_user_access_card(t_uid)
                b.edit_message_text(txt, chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=kb)
                return

            if data.startswith("adm:uwl:"):
                _, _, t_uid_s, tk = data.split(":")
                t_uid = int(t_uid_s)
                with order_lock:
                    toggle_user_whitelist(t_uid, tk)
                save_db()
                b.answer_callback_query(call.id, f"✅ {tk}M One-Time Whitelist ပြောင်းလဲပြီးပါပြီ")
                txt, kb = build_user_access_card(t_uid)
                b.edit_message_text(txt, chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=kb)
                return

            if data.startswith("adm:uwlclear:"):
                t_uid = int(data.split(":", 2)[2])
                with order_lock:
                    db_data.setdefault("user_whitelist", {}).pop(str(t_uid), None)
                save_db()
                b.answer_callback_query(call.id, "🗑️ Whitelist ဖျက်ပြီးပါပြီ", show_alert=True)
                txt, kb = build_user_access_card(t_uid)
                b.edit_message_text(txt, chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=kb)
                return

            if data.startswith("adm:usendlinks:"):
                t_uid = int(data.split(":", 2)[2])
                wl = get_user_whitelist(t_uid)
                cr = get_user_credits(t_uid)
                links = collect_links_for_tiers(wl)
                kb_send = InlineKeyboardMarkup(row_width=1)
                for item in links:
                    u = clean_url(item.get("url") or "")
                    if u:
                        kb_send.add(StyledButton(f"🔗 {item['name']} ဝင်ရောက်ရန်", url=u, style="success"))
                if cr > 0:
                    hub_btn = make_movie_hub_button("🎬 1-Movie ဇာတ်ကားများ ရွေးချယ်ရန်", style="success")
                    if hub_btn:
                        kb_send.add(hub_btn)
                kb_send.add(StyledButton("👑 ကျွန်ုပ်၏ VIP ဝင်ခွင့်များ ကြည့်ရန်", callback_data="my_orders", style="primary"))
                try:
                    wl_txt = ", ".join(f"{t}M" for t in wl) if wl else "မရှိသေးပါ"
                    warns = []
                    if wl:
                        warns.append(VIP_ONE_TIME_WARNING)
                    if cr > 0:
                        warns.append(CREDIT_USE_WARNING)
                    warn_block = ("\n\n" + "\n\n".join(warns)) if warns else ""
                    b.send_message(
                        t_uid,
                        f"✨ <b>Admin Team မှ VIP ဝင်ရောက်ခွင့် ဖွင့်ပေးလိုက်ပါပြီ</b>\n\n"
                        f"<blockquote>👑 <b>VIP Group ဝင်ခွင့်:</b> {html.escape(wl_txt)}\n"
                        f"🎟️ <b>လက်ကျန် 1-Movie Credit:</b> <b>{cr} Credits</b></blockquote>\n\n"
                        f"👇 အောက်ပါ Link များမှတစ်ဆင့် Request ပေးပို့၍ ဝင်ရောက်ကြည့်ရှုနိုင်ပါပြီ ခင်ဗျာ 🙏{warn_block}",
                        parse_mode="HTML",
                        reply_markup=kb_send,
                    )
                    b.answer_callback_query(call.id, "✅ Customer ဆီ Link / Credit အကြောင်းကြားစာ ပို့ပြီးပါပြီ!", show_alert=True)
                except Exception as e:
                    b.answer_callback_query(call.id, f"❌ ပို့မရပါ (Customer Bot မစထားခြင်း ဖြစ်နိုင်သည်): {e}", show_alert=True)
                return

            # --- Smart Search, Reports, Export, Expense ---
            if data == "adm:find_prompt":
                admin_states[(bot_key, uid)] = {"action": "find_customer"}
                b.answer_callback_query(call.id)
                b.edit_message_text(
                    "🔍 <b>Customer Smart Search</b>\n\n"
                    "အောက်ပါ ကြိုက်ရာတစ်ခု ပို့၍ ရှာနိုင်ပါသည်-\n"
                    "• <b>@username</b> (သို့) <b>User ID</b>\n"
                    "• <b>နာမည်</b> <i>(Space ပါ/မပါ မရွေး)</i>\n"
                    "• <b>Order ID</b> (သို့) <b>TxID</b>\n"
                    "• <b>Customer စာကို တိုက်ရိုက် Forward ပို့ခြင်း</b>",
                    chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=build_cancel_kb(),
                )
                return

            if data.startswith("adm:rep:"):
                mode = data.split(":", 2)[2]
                s, e, lbl = resolve_date_range(mode)
                b.answer_callback_query(call.id)
                rep_txt = build_cashflow_report_text(s, e, lbl)
                rep_kb = build_report_kb(s, e)
                if len(rep_txt) <= 3850:
                    try:
                        b.edit_message_text(rep_txt, chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=rep_kb)
                        return
                    except Exception:
                        pass
                send_long_message(b, call.message.chat.id, rep_txt, reply_markup=rep_kb)
                return

            if data == "adm:rep_custom":
                admin_states[(bot_key, uid)] = {"action": "report_custom_range"}
                b.answer_callback_query(call.id)
                b.edit_message_text("📅 ရက်စွဲအပိုင်းအခြား ပို့ပေးပါ (ဥပမာ – <code>2026-12-01 2026-12-10</code>)", chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=build_cancel_kb())
                return

            if data == "adm:add_expense":
                admin_states[(bot_key, uid)] = {"action": "add_expense_wait"}
                b.answer_callback_query(call.id)
                b.edit_message_text("➖ <code>15000 | FB Boost</code> (သို့) <code>5000 | Refund Mg Mg | 2026-12-06</code> ပုံစံပို့ပါ", chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=build_cancel_kb())
                return

            if data.startswith("adm:export_range:"):
                _, _, s, e = data.split(":", 3)
                b.answer_callback_query(call.id, "📥 Excel/CSV ဖိုင် ထုတ်ပေးနေပါသည်...")
                csv_bytes, filename, count, inc_sum, exp_sum = build_csv_export(s, e)
                bio = io.BytesIO(csv_bytes)
                bio.name = filename
                lbl = "All Time" if s == "all" else f"{s} မှ {e}"
                b.send_document(
                    call.message.chat.id, bio,
                    caption=f"📥 <b>VIP အဝင်/အထွက် ({html.escape(lbl)})</b>\n🟢 အဝင် ({count}): <b>{fmt_ks(inc_sum)}</b> | 🔴 အထွက်: <b>{fmt_ks(exp_sum)}</b> | 💰 Net: <b>{fmt_ks(inc_sum - exp_sum)}</b>",
                    parse_mode="HTML",
                )
                return

            # --- Toggles ---
            if data == "adm:toggle_bot":
                db_data["bot_open"] = not db_data.get("bot_open", True)
                save_db()
                b.answer_callback_query(call.id, "🟢 Bot အားလုံး ဖွင့်လိုက်ပါပြီ" if db_data["bot_open"] else "🔴 Bot အားလုံး ယာယီပိတ်လိုက်ပါပြီ")
                b.edit_message_text(build_admin_dashboard_text(bot_key), chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=build_admin_main_kb())
                return

            if data == "adm:toggle_auto_decline":
                db_data["auto_decline"] = not db_data.get("auto_decline", True)
                save_db()
                b.answer_callback_query(call.id, "🛡️ Auto-Decline ဖွင့်လိုက်ပါပြီ" if db_data["auto_decline"] else "🛡️ Auto-Decline ပိတ်လိုက်ပါပြီ (Manual Mode)")
                b.edit_message_text(build_admin_dashboard_text(bot_key), chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=build_admin_main_kb())
                return

            if data == "adm:menu_bot_toggles":
                b.answer_callback_query(call.id)
                return render_bot_toggles(call)

            if data.startswith("adm:toggle_single_bot:"):
                target_bk = data.split(":", 2)[2]
                if target_bk in bots:
                    cur = bool(db_data.setdefault("bot_states", {}).get(target_bk, True))
                    db_data["bot_states"][target_bk] = not cur
                    save_db()
                    b.answer_callback_query(call.id, f"@{bot_usernames.get(target_bk, target_bk)}: {'🟢 ဖွင့်' if not cur else '🔴 ပိတ်'}")
                    render_bot_toggles(call)
                return

            # --- VIP, 1-Movie Credit & Upgrade Admin ---
            if data == "adm:menu_vip_admin":
                b.answer_callback_query(call.id)
                return render_vip_admin_menu(call)

            if data == "adm:menu_up_admin":
                b.answer_callback_query(call.id)
                return render_up_admin_menu(call)

            if data.startswith("adm:cr_detail:"):
                b.answer_callback_query(call.id)
                return render_credit_detail(call, data.split(":", 2)[2])

            if data.startswith("adm:cr_toggle:"):
                ck = data.split(":", 2)[2]
                if ck in db_data["credit_packages"]:
                    db_data["credit_packages"][ck]["open"] = not db_data["credit_packages"][ck].get("open", True)
                    save_db()
                    b.answer_callback_query(call.id, "✅ ပြောင်းလဲပြီးပါပြီ")
                return render_credit_detail(call, ck)

            if data.startswith("adm:cr_price:"):
                ck = data.split(":", 2)[2]
                admin_states[(bot_key, uid)] = {"action": "edit_cr_price", "key": ck}
                b.answer_callback_query(call.id)
                b.edit_message_text(f"✏️ <b>{html.escape(db_data['credit_packages'][ck]['label'])}</b> ဈေးနှုန်းအသစ် ရိုက်ထည့်ပါ (ဥပမာ – <code>2,000 Ks</code>)", chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=build_cancel_kb())
                return

            if data.startswith("adm:cr_qty:"):
                ck = data.split(":", 2)[2]
                admin_states[(bot_key, uid)] = {"action": "edit_cr_qty", "key": ck}
                b.answer_callback_query(call.id)
                b.edit_message_text("🎟️ ရရှိမည့် Credit အရေအတွက် (ဂဏန်းသီးသန့်) ရိုက်ထည့်ပါ (ဥပမာ – <code>3</code>)", chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=build_cancel_kb())
                return

            if data.startswith("adm:pkg_detail:"):
                b.answer_callback_query(call.id)
                return render_pkg_detail(call, data.split(":", 2)[2])

            if data.startswith("adm:pkg_toggle:"):
                k = data.split(":", 2)[2]
                if k in db_data["packages"]:
                    db_data["packages"][k]["open"] = not db_data["packages"][k].get("open", True)
                    save_db()
                    b.answer_callback_query(call.id, "✅ ပြောင်းလဲပြီးပါပြီ")
                return render_pkg_detail(call, k)

            if data.startswith("adm:pkg_price:"):
                k = data.split(":", 2)[2]
                admin_states[(bot_key, uid)] = {"action": "edit_pkg_price", "key": k}
                b.answer_callback_query(call.id)
                b.edit_message_text(f"✏️ <b>{html.escape(db_data['packages'][k]['label'])}</b> ဈေးနှုန်းအသစ် ရိုက်ထည့်ပါ (ဥပမာ – <code>5,000 Ks</code>)", chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=build_cancel_kb())
                return

            if data.startswith("adm:pkg_links:"):
                b.answer_callback_query(call.id)
                return render_pkg_links_detail(call, data.split(":", 2)[2])

            if data.startswith("adm:pkg_addlink:"):
                k = data.split(":", 2)[2]
                admin_states[(bot_key, uid)] = {"action": "pkg_addlink", "key": k}
                b.answer_callback_query(call.id)
                b.edit_message_text(f"➕ <b>{html.escape(db_data['packages'][k]['label'])}</b> ထဲ Link ၁ ခုချင်း ပို့ပါ:\n<code>https://t.me/+xxx</code> (သို့) <code>P.1 | https://t.me/+xxx</code>", chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=build_cancel_kb())
                return

            if data.startswith("adm:pkg_dellink:"):
                _, _, k, idx_s = data.split(":")
                links = db_data["packages"].get(k, {}).get("links", [])
                if 0 <= int(idx_s) < len(links):
                    links.pop(int(idx_s))
                    save_db()
                    b.answer_callback_query(call.id, "✅ Link ဖျက်ပြီးပါပြီ", show_alert=True)
                return render_pkg_links_detail(call, k)

            if data.startswith("adm:pkg_grants:"):
                b.answer_callback_query(call.id)
                return render_pkg_grants_detail(call, data.split(":", 2)[2])

            if data.startswith("adm:pkg_togglegrant:"):
                _, _, k, tk = data.split(":")
                pkg = db_data.get("packages", {}).get(k)
                if pkg:
                    cur = set(pkg.get("grant_tiers") or [])
                    if tk in cur:
                        cur.remove(tk)
                    else:
                        cur.add(tk)
                    pkg["grant_tiers"] = sorted(cur, key=lambda x: int(x) if x.isdigit() else 999)
                    save_db()
                    b.answer_callback_query(call.id, "✅ ပြောင်းလဲပြီးပါပြီ")
                return render_pkg_grants_detail(call, k)

            if data.startswith("adm:pkg_del:"):
                k = data.split(":", 2)[2]
                is_up = bool(db_data.get("packages", {}).get(k, {}).get("is_upgrade") or str(k).startswith("up_"))
                if k in db_data["packages"]:
                    del db_data["packages"][k]
                    save_db()
                    b.answer_callback_query(call.id, "🗑️ ဖျက်ပြီးပါပြီ", show_alert=True)
                return render_up_admin_menu(call) if is_up else render_vip_admin_menu(call)

            if data == "adm:add_pkg":
                admin_states[(bot_key, uid)] = {"action": "add_pkg"}
                b.answer_callback_query(call.id)
                b.edit_message_text("➕ VIP Package အသစ်ထည့်ရန်: <code>40 | 10,000 Ks</code>", chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=build_cancel_kb())
                return

            if data == "adm:add_upgrade":
                admin_states[(bot_key, uid)] = {"action": "add_upgrade"}
                b.answer_callback_query(call.id)
                b.edit_message_text("⬆️ Upgrade အသစ်ထည့်ရန် (Auto Emoji): <code>50 | 60 | 2,000 Ks</code>", chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=build_cancel_kb())
                return

            # --- Tiers, Payments, Admin Accounts, Welcome, Poster, Video, Ext Slip, Status ---
            if data == "adm:menu_tiers":
                b.answer_callback_query(call.id)
                return render_tiers_menu(call)

            if data.startswith("adm:tier_detail:"):
                b.answer_callback_query(call.id)
                return render_tier_detail(call, data.split(":", 2)[2])

            if data.startswith("adm:set_tier:"):
                tk = data.split(":", 2)[2]
                tg = db_data.get("tier_groups", {}).get(tk)
                if not tg:
                    return render_tiers_menu(call)
                admin_states[(bot_key, uid)] = {"action": "set_tier_group", "tier_key": tk}
                b.answer_callback_query(call.id)
                b.edit_message_text(f"🏅 <b>{html.escape(tg['slot'])}</b> Channel မှ စာ Forward ပို့ပါ (သို့) <code>-100xxxxxxxxxx</code> ID ရိုက်ပို့ပါ", chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=build_cancel_kb())
                return

            if data.startswith("adm:clear_tier:"):
                tk = data.split(":", 2)[2]
                tg = db_data.get("tier_groups", {}).get(tk)
                if tg:
                    tg["chat_id"], tg["title"] = None, ""
                    save_db()
                    b.answer_callback_query(call.id, "🗑️ ချိတ်ဆက်မှု ဖျက်ပြီးပါပြီ", show_alert=True)
                return render_tiers_menu(call)

            if data == "adm:menu_pays":
                b.answer_callback_query(call.id)
                return render_pays_menu(call)

            if data == "adm:add_pay":
                admin_states[(bot_key, uid)] = {"action": "add_pay"}
                b.answer_callback_query(call.id)
                b.edit_message_text("➕ <code>Wave | 09123456789 | Min Zayar Oo</code> ပုံစံပို့ပါ", chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=build_cancel_kb())
                return

            if data == "adm:del_pay_list":
                b.answer_callback_query(call.id)
                kb = InlineKeyboardMarkup(row_width=1)
                for i, p in enumerate(db_data.get("payments", [])):
                    kb.add(StyledButton(f"🗑️ {p['type']} – {p['number']}", callback_data=f"adm:del_pay:{i}", style="danger"))
                kb.add(StyledButton("🔙 နောက်ပြန်သွားမည်", callback_data="adm:menu_pays", style="primary"))
                b.edit_message_text("🗑️ <b>ဖျက်လိုသော ငွေလွှဲအကောင့် နှိပ်ပါ</b>", chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=kb)
                return

            if data.startswith("adm:del_pay:"):
                idx = int(data.split(":", 2)[2])
                if 0 <= idx < len(db_data.get("payments", [])):
                    db_data["payments"].pop(idx)
                    save_db()
                    b.answer_callback_query(call.id, "✅ ဖျက်ပြီးပါပြီ", show_alert=True)
                return render_pays_menu(call)

            if data == "adm:menu_admins":
                b.answer_callback_query(call.id)
                return render_admins_menu(call)

            if data == "adm:add_admin_acc":
                admin_states[(bot_key, uid)] = {"action": "add_admin_acc"}
                b.answer_callback_query(call.id)
                b.edit_message_text("➕ Admin Account ထည့်ရန်:\n<code>@username | တာဝန်</code>\nဥပမာ – <code>@moon_translate25 | ငွေလွှဲစစ်ရန်</code>", chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=build_cancel_kb())
                return

            if data == "adm:del_admin_list":
                b.answer_callback_query(call.id)
                kb = InlineKeyboardMarkup(row_width=1)
                for i, a in enumerate(db_data.get("admin_accounts", [])):
                    kb.add(StyledButton(f"🗑️ {a['username']}", callback_data=f"adm:del_admin_acc:{i}", style="danger"))
                kb.add(StyledButton("🔙 နောက်ပြန်သွားမည်", callback_data="adm:menu_admins", style="primary"))
                b.edit_message_text("🗑️ <b>ဖျက်လိုသော Admin Account နှိပ်ပါ</b>", chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=kb)
                return

            if data.startswith("adm:del_admin_acc:"):
                idx = int(data.split(":", 2)[2])
                if 0 <= idx < len(db_data.get("admin_accounts", [])):
                    db_data["admin_accounts"].pop(idx)
                    save_db()
                    b.answer_callback_query(call.id, "✅ ဖျက်ပြီးပါပြီ", show_alert=True)
                return render_admins_menu(call)

            if data == "adm:menu_welcome":
                b.answer_callback_query(call.id)
                return render_welcome_menu(call)

            if data == "adm:edit_welcome":
                admin_states[(bot_key, uid)] = {"action": "edit_welcome"}
                b.answer_callback_query(call.id)
                b.edit_message_text("✏️ Customer `/start` နှိပ်ချိန် ပြမည့် ကြိုဆိုစာအသစ်ကို ရိုက်ပို့ပေးပါ-", chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=build_cancel_kb())
                return

            if data == "adm:reset_welcome":
                db_data["welcome_text"] = ""
                save_db()
                b.answer_callback_query(call.id, "🔄 မူလစာသား ပြန်ထားပြီးပါပြီ!", show_alert=True)
                return render_welcome_menu(call)

            if data == "adm:edit_poster_link":
                admin_states[(bot_key, uid)] = {"action": "edit_poster_link"}
                b.answer_callback_query(call.id)
                b.edit_message_text("🖼️ <b>3. Poster Channel Link</b> အသစ် ပို့ပေးပါ (<code>https://t.me/+xxx</code>)", chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=build_cancel_kb())
                return

            if data == "adm:add_ext_slip":
                admin_states[(bot_key, uid)] = {"action": "ext_slip_wait_photo"}
                b.answer_callback_query(call.id)
                b.edit_message_text("📸 <b>အပြင်ပြေစာ ထည့်သွင်းရန် (အဆင့် ၁/၂)</b>\n\nငွေလွှဲပြေစာပုံကို ပေးပို့ (သို့) Forward လုပ်ပေးပါ။", chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=build_cancel_kb())
                return

            if data == "adm:menu_video":
                b.answer_callback_query(call.id)
                return render_video_menu(call)

            if data == "adm:upload_video":
                admin_states[(bot_key, uid)] = {"action": "wait_tutorial_video"}
                b.answer_callback_query(call.id)
                b.edit_message_text("🎥 အသုံးပြုနည်း Video (<b>15 MB အောက်</b>) ကို ပေးပို့ပေးပါ။", chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=build_cancel_kb())
                return

            if data == "adm:preview_video":
                b.answer_callback_query(call.id, "▶️ Video စမ်းပြပေးနေပါသည်...")
                if not send_tutorial_video(bot_key, b, call.message.chat.id, build_guide_message(bot_key)):
                    b.send_message(call.message.chat.id, "⚠️ Video ဖိုင် ဆွဲယူမရပါ။")
                return

            if data == "adm:del_video":
                db_data["tutorial_video"] = {"file_ids": {}, "updated_at": ""}
                if LOCAL_VIDEO_FILE.exists():
                    try:
                        LOCAL_VIDEO_FILE.unlink()
                    except Exception:
                        pass
                save_db()
                b.answer_callback_query(call.id, "🗑️ Video ဖျက်ပြီးပါပြီ!", show_alert=True)
                return render_video_menu(call)

            if data == "adm:status":
                b.answer_callback_query(call.id)
                kb = InlineKeyboardMarkup(row_width=1)
                kb.add(StyledButton("🔙 Admin Menu", callback_data="adm:main", style="primary"))
                summary = build_settings_summary_text(bot_key)
                if len(summary) <= 3850:
                    try:
                        b.edit_message_text(summary, chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
                        return
                    except Exception:
                        pass
                send_long_message(b, call.message.chat.id, summary, reply_markup=kb)
                return

    # ====================================================
    # MEDIA & TEXT HANDLERS
    # ====================================================
    @b.message_handler(content_types=["photo", "document", "video"])
    def handle_media(message):
        user = message.from_user
        uid = message.chat.id
        full_name = f"{user.first_name or ''} {user.last_name or ''}".strip() or "Customer"

        if is_admin(uid):
            state = admin_states.get((bot_key, uid))
            if state and state.get("action") == "set_tier_group":
                process_set_tier_group_msg(message, state)
                return

            if state and state.get("action") == "set_hub_id":
                process_set_movie_hub_id_msg(message)
                return

            if state and state.get("action") == "find_customer":
                process_find_customer_msg(message)
                return

            if state and state.get("action") == "user_access_wait":
                t_uid = extract_target_user_id(message)
                if t_uid:
                    admin_states.pop((bot_key, uid), None)
                    txt, kb = build_user_access_card(t_uid)
                    b.reply_to(message, txt, parse_mode="HTML", reply_markup=kb)
                else:
                    b.reply_to(message, "⚠️ User ID ဖတ်မရပါ။ ဂဏန်း User ID (သို့) @username ရိုက်ပို့ပေးပါ။", reply_markup=build_cancel_kb())
                return

            if state and state.get("action") == "wait_tutorial_video":
                vid_obj = message.video or (message.document if (message.document and (message.document.mime_type or "").startswith("video/")) else None)
                if not vid_obj:
                    b.reply_to(message, "⚠️ Video ဖိုင်ကိုသာ ပေးပို့ပေးပါ။", reply_markup=build_cancel_kb())
                    return
                if (vid_obj.file_size or 0) > 19 * 1024 * 1024:
                    b.reply_to(message, "⚠️ <b>15 MB အောက်</b> Video ကိုသာ ပေးပို့ပေးပါ။", parse_mode="HTML", reply_markup=build_cancel_kb())
                    return
                try:
                    finfo = b.get_file(vid_obj.file_id)
                    v_bytes = b.download_file(finfo.file_path)
                    LOCAL_VIDEO_FILE.write_bytes(v_bytes)
                except Exception as e:
                    b.reply_to(message, f"❌ Video ဖတ်မရပါ: {e}", reply_markup=build_cancel_kb())
                    return

                new_file_ids = {bot_key: vid_obj.file_id}
                if DB_CHANNEL_ID:
                    try:
                        bio = io.BytesIO(v_bytes)
                        bio.name = "vip_guide.mp4"
                        sent_v = primary_bot.send_video(DB_CHANNEL_ID, bio, caption=f"🎥 <b>VIP Guide Video</b> ({now_mm_str()})", parse_mode="HTML", disable_notification=True)
                        if sent_v and sent_v.video:
                            new_file_ids[PRIMARY_BOT_KEY] = sent_v.video.file_id
                    except Exception as e:
                        print(f"Video backup failed: {e}", flush=True)

                db_data["tutorial_video"] = {"file_ids": new_file_ids, "updated_at": now_mm_str()}
                save_db()
                admin_states.pop((bot_key, uid), None)
                b.reply_to(message, f"✅ <b>အသုံးပြုနည်း Video သိမ်းဆည်းပြီးပါပြီ!</b> (Bot {len(bots)} ကောင်လုံး Sync ပြီး)", parse_mode="HTML", reply_markup=build_admin_main_kb())
                return

            if state and state.get("action") == "ext_slip_wait_photo":
                fid = message.photo[-1].file_id if message.photo else (message.document.file_id if (message.document and (message.document.mime_type or "").startswith("image/")) else None)
                if not fid:
                    b.reply_to(message, "⚠️ ပုံဖိုင် (Image) ကိုသာ ပေးပို့ပေးပါ။", reply_markup=build_cancel_kb())
                    return
                try:
                    img_bytes = b.download_file(b.get_file(fid).file_path)
                except Exception as e:
                    b.reply_to(message, f"❌ ပုံဖတ်မရပါ: {e}", reply_markup=build_cancel_kb())
                    return
                slip_hash = hashlib.sha256(img_bytes).hexdigest()
                prev = db_data.get("used_slips", {}).get(slip_hash)
                if prev:
                    b.reply_to(message, f"🚨 ဤပြေစာပုံသည် အသုံးပြုပြီးသား ဖြစ်နေပါသည် (Order: <code>{html.escape(str(prev.get('order_id', '-')))}</code>)", parse_mode="HTML", reply_markup=build_cancel_kb())
                    return
                admin_states[(bot_key, uid)] = {"action": "ext_slip_wait_info", "image_bytes": img_bytes, "slip_hash": slip_hash}
                b.reply_to(
                    message,
                    "✅ ပုံစစ်ဆေးပြီး!\n"
                    "📝 <b>အဆင့် ၂/၂:</b> <code>ငွေပမာဏ | Package | Customerနာမည် | @username (သို့) UserID</code>\n"
                    "ဥပမာ – <code>5000 | 10 Movies | Mg Mg | @mgmg</code> <i>(နောက်ဆုံးအကွက် မထည့်လည်းရသည်)</i>",
                    parse_mode="HTML",
                    reply_markup=build_cancel_kb(),
                )
                return

            if message.reply_to_message:
                target_id = extract_target_user_id(message.reply_to_message)
                if target_id:
                    cap = html.escape(message.caption or "")
                    cap_text = f"📩 <b>Admin Team မှ အကြောင်းကြားစာ</b>\n\n{cap}" if cap else "📩 <b>Admin Team မှ အကြောင်းကြားစာ</b>"
                    try:
                        if message.photo:
                            b.send_photo(target_id, message.photo[-1].file_id, caption=cap_text, parse_mode="HTML")
                        elif message.video:
                            b.send_video(target_id, message.video.file_id, caption=cap_text, parse_mode="HTML")
                        else:
                            b.send_document(target_id, message.document.file_id, caption=cap_text, parse_mode="HTML")
                        b.reply_to(message, f"✅ Customer (<code>{target_id}</code>) ဆီ ပို့ပြီးပါပြီ။", parse_mode="HTML")
                    except Exception as e:
                        b.reply_to(message, f"❌ Customer ဆီ ပို့မရပါ: {e}")
                else:
                    b.reply_to(message, "⚠️ Reply ထောက်ထားသောစာထဲတွင် Customer User ID မတွေ့ပါ။")
            return

        track_user(user, bot_key)
        if not is_bot_open(bot_key):
            send_home_menu(uid, user, attach_reply_kb=False)
            return

        upload_btn = make_upload_button(bot_key, uid, full_name)
        kb = InlineKeyboardMarkup(row_width=1)
        if upload_btn:
            kb.add(upload_btn)
        b.reply_to(
            message,
            "🔒 <b>ပြေစာတင်ရန် အသိပေးချက်</b>\n\n"
            "<blockquote>ငွေလွှဲပြေစာပုံကို Chat ထဲ တိုက်ရိုက်မပို့ဘဲ အောက်ပါ <b>«🧾 ငွေလွှဲပြေစာ ပို့ရန်»</b> ခလုတ်မှတစ်ဆင့်သာ မူရင်းပုံနှင့် Transaction ID ထည့်ပေးပါရန် မေတ္တာရပ်ခံအပ်ပါသည် 🙏</blockquote>",
            parse_mode="HTML",
            reply_markup=kb if kb.keyboard else None,
        )

    @b.message_handler(func=lambda message: True)
    def handle_text(message):
        user = message.from_user
        uid = message.chat.id
        text = (message.text or "").strip()

        if is_admin(uid):
            state = admin_states.get((bot_key, uid))
            if state:
                action = state["action"]
                if action == "set_tier_group":
                    process_set_tier_group_msg(message, state)
                    return
                if action == "set_hub_id":
                    process_set_movie_hub_id_msg(message)
                    return
                if action == "set_hub_link":
                    u = clean_url(text)
                    if not u:
                        b.reply_to(message, "⚠️ https://t.me/+... Link အမှန် ပို့ပေးပါ။", reply_markup=build_cancel_kb())
                        return
                    db_data["movie_hub_link"] = u
                    admin_states.pop((bot_key, uid), None)
                    save_db()
                    b.reply_to(
                        message,
                        f"✅ <b>1-Movie Main Channel Link သိမ်းဆည်းပြီးပါပြီ!</b>\n\n🔗 {html.escape(u)}",
                        parse_mode="HTML",
                        reply_markup=build_admin_main_kb(),
                        disable_web_page_preview=True,
                    )
                    return
                if action == "user_access_wait":
                    t_uid = extract_target_user_id(message)
                    if not t_uid:
                        t_uid, _ = parse_optional_uid_or_username(text)
                    if not t_uid:
                        b.reply_to(
                            message,
                            "⚠️ ဂဏန်း User ID (ဥပမာ – <code>1660503380</code>) သို့မဟုတ် မှတ်တမ်းဝင် <code>@username</code> ပို့ပေးပါ။",
                            parse_mode="HTML",
                            reply_markup=build_cancel_kb(),
                        )
                        return
                    admin_states.pop((bot_key, uid), None)
                    txt, kb = build_user_access_card(t_uid)
                    b.reply_to(message, txt, parse_mode="HTML", reply_markup=kb)
                    return
                if action == "find_customer":
                    process_find_customer_msg(message)
                    return
                if action == "report_custom_range":
                    d1, d2 = parse_date_range_input(text)
                    if not d1:
                        b.reply_to(message, "⚠️ ဥပမာ – <code>2026-12-01 2026-12-10</code>", parse_mode="HTML", reply_markup=build_cancel_kb())
                        return
                    admin_states.pop((bot_key, uid), None)
                    s, e, lbl = resolve_date_range("custom", d1, d2)
                    send_long_message(b, uid, build_cashflow_report_text(s, e, lbl), reply_markup=build_report_kb(s, e), reply_to_msg=message)
                    return
                if action == "add_expense_wait":
                    parts = [x.strip() for x in text.split("|")]
                    amt = parse_ks(parts[0]) if parts else 0
                    if amt <= 0 or len(parts) < 2 or not parts[1]:
                        b.reply_to(message, "⚠️ ဥပမာ – <code>15000 | FB Boost</code>", parse_mode="HTML", reply_markup=build_cancel_kb())
                        return
                    c_date = parts[2] if len(parts) >= 3 and re.match(r"^\d{4}-\d{2}-\d{2}$", parts[2]) else ""
                    rec = add_expense_record(amt, parts[1], uid, c_date)
                    admin_states.pop((bot_key, uid), None)
                    s, e, _ = resolve_date_range("month")
                    b.reply_to(message, f"📤 <b>အထွက်စာရင်းသွင်းပြီး!</b> <code>{rec['exp_id']}</code> | {html.escape(rec['reason'])} – <b>{fmt_ks(rec['amount'])}</b>", parse_mode="HTML", reply_markup=build_report_kb(s, e))
                    return
                if action == "ext_slip_wait_info":
                    parts = [x.strip() for x in text.split("|")]
                    amt = parse_ks(parts[0]) if parts else 0
                    if amt <= 0 or len(parts) < 2 or not parts[1]:
                        b.reply_to(message, "⚠️ ဥပမာ – <code>5000 | 10 Movies | Mg Mg | @mgmg</code>", parse_mode="HTML", reply_markup=build_cancel_kb())
                        return
                    pkg_label = parts[1]
                    cust_name = parts[2] if len(parts) >= 3 and parts[2] else "Direct Customer"
                    cust_uid, cust_un = parse_optional_uid_or_username(parts[3]) if len(parts) >= 4 else (0, "")
                    if cust_uid:
                        track_user_raw(cust_uid, cust_name, cust_un, "external", force_save=False)
                    img_bytes, slip_hash = state["image_bytes"], state["slip_hash"]
                    now_str, today_s = now_mm_str(), today_mm_str()
                    admin_name = f"{user.first_name or ''} {user.last_name or ''}".strip() or "Admin"
                    un_txt = f" (@{html.escape(cust_un)})" if cust_un else ""
                    with order_lock:
                        order_id = f"EXT-{now_mm().strftime('%m%d')}-{secrets.token_hex(2).upper()}"
                        base_cap = (
                            f"🧾 <b>External Slip – </b><code>{order_id}</code>\n"
                            f"<blockquote>👤 {html.escape(cust_name)}{un_txt} | 🎬 {html.escape(pkg_label)} | 💰 <b>{fmt_ks(amt)}</b>\n🕒 {now_str}</blockquote>"
                        )
                        tracked_msgs = []
                        if SLIP_ARCHIVE_CHANNEL_ID:
                            try:
                                bio = io.BytesIO(img_bytes)
                                bio.name = f"{order_id}.jpg"
                                sent_ch = primary_bot.send_photo(
                                    SLIP_ARCHIVE_CHANNEL_ID,
                                    bio,
                                    caption=f"{base_cap}\n\n✅ <b>APPROVED (External)</b> by {html.escape(admin_name)}\n🗑️ ဖျက်ရန် (နှိပ် Copy): <code>/delorder {order_id}</code>",
                                    parse_mode="HTML",
                                )
                                tracked_msgs.append({"bot_key": PRIMARY_BOT_KEY, "chat_id": SLIP_ARCHIVE_CHANNEL_ID, "message_id": sent_ch.message_id, "is_text": False})
                            except Exception:
                                pass
                        db_data.setdefault("used_slips", {})[slip_hash] = {"order_id": order_id, "user": cust_name, "time": now_str}
                        db_data.setdefault("orders", []).append({
                            "order_id": order_id, "bot_key": "external", "bot_username": "External/Direct",
                            "user_id": cust_uid, "user_name": cust_name, "username": cust_un,
                            "package_key": "external", "package_label": pkg_label, "amount": amt, "tx_id": "",
                            "note": "Admin External Slip", "slip_hash": slip_hash, "status": "approved",
                            "date": today_s, "approved_date": today_s, "created_at_str": now_str,
                            "handled_by": uid, "handled_at": now_str, "base_caption": base_cap, "tracked_msgs": tracked_msgs,
                        })
                    save_db()
                    admin_states.pop((bot_key, uid), None)
                    b.reply_to(message, f"✅ <b>အပြင်ပြေစာ သိမ်းပြီး!</b> <code>{order_id}</code> ({fmt_ks(amt)})\n🗑️ ဖျက်ရန် (နှိပ် Copy): <code>/delorder {order_id}</code>", parse_mode="HTML", reply_markup=build_admin_main_kb())
                    return
                if action == "approve_custom_amt":
                    amt = parse_ks(text)
                    if amt <= 0:
                        b.reply_to(message, "⚠️ ဂဏန်းသီးသန့် ရိုက်ထည့်ပါ (ဥပမာ – <code>3000</code>)", parse_mode="HTML")
                        return
                    order = find_order(state["order_id"])
                    admin_states.pop((bot_key, uid), None)
                    if order and finalize_order_approve(order, amt, user):
                        b.reply_to(message, f"✅ Order <code>{order['order_id']}</code> ကို <b>{fmt_ks(amt)}</b> ဖြင့် Approve ပြီးပါပြီ!\n🗑️ ဖျက်ရန် (နှိပ် Copy): <code>/delorder {order['order_id']}</code>", parse_mode="HTML")
                    else:
                        b.reply_to(message, "⚠️ Order မတွေ့ပါ သို့မဟုတ် လုပ်ဆောင်ပြီးသားဖြစ်နေပါသည်။")
                    return
                if action == "edit_cr_price":
                    db_data["credit_packages"][state["key"]]["price"] = text
                    admin_states.pop((bot_key, uid), None)
                    save_db()
                    b.reply_to(message, "✅ 1-Movie Credit ဈေးနှုန်း ပြောင်းလဲပြီးပါပြီ။", reply_markup=build_admin_main_kb())
                    return
                if action == "edit_cr_qty":
                    if not text.isdigit() or int(text) < 1:
                        b.reply_to(message, "⚠️ ဂဏန်းအမှန် ရိုက်ထည့်ပါ (ဥပမာ – <code>3</code>)", parse_mode="HTML", reply_markup=build_cancel_kb())
                        return
                    cr_n = int(text)
                    cp = db_data["credit_packages"][state["key"]]
                    cp["credits"] = cr_n
                    cp["label"] = f"{cr_n} Credit{'s' if cr_n > 1 else ''} ({cr_n} ကား)"
                    admin_states.pop((bot_key, uid), None)
                    save_db()
                    b.reply_to(message, f"✅ Credit အရေအတွက်ကို <b>{cr_n} Credits</b> ပြောင်းလဲပြီးပါပြီ။", parse_mode="HTML", reply_markup=build_admin_main_kb())
                    return
                if action == "edit_pkg_price":
                    db_data["packages"][state["key"]]["price"] = text
                    admin_states.pop((bot_key, uid), None)
                    save_db()
                    b.reply_to(message, "✅ Package ဈေးနှုန်း ပြောင်းလဲပြီးပါပြီ။", reply_markup=build_admin_main_kb())
                    return
                if action == "add_pkg":
                    parts = [x.strip() for x in text.split("|")]
                    if len(parts) == 2 and parts[0].isdigit() and parts[1]:
                        k, price = parts[0], parts[1]
                        db_data["packages"][k] = {
                            "label": f"{k} Movies", "price": price, "links": [], "open": True,
                            "is_upgrade": False, "grant_tiers": default_grant_tiers(k),
                        }
                    else:
                        b.reply_to(message, "⚠️ ဥပမာ – <code>40 | 10,000 Ks</code>", parse_mode="HTML", reply_markup=build_cancel_kb())
                        return
                    admin_states.pop((bot_key, uid), None)
                    save_db()
                    b.reply_to(message, "✅ VIP Package အသစ်ထည့်ပြီးပါပြီ။", reply_markup=build_admin_main_kb())
                    return
                if action == "add_upgrade":
                    parts = [x.strip() for x in text.split("|")]
                    if len(parts) < 3 or not parts[0].isdigit() or not parts[1].isdigit() or not parts[2]:
                        b.reply_to(message, "⚠️ ဥပမာ – <code>50 | 60 | 2,000 Ks</code>", parse_mode="HTML", reply_markup=build_cancel_kb())
                        return
                    fn, tn, pr = parts[0], parts[1], parts[2]
                    if pr.isdigit():
                        pr = fmt_ks(int(pr))
                    uk = f"up_{fn}_{tn}"
                    db_data["packages"][uk] = {
                        "label": f"⬆️ Upgrade ({fn} → {tn})", "price": pr,
                        "links": db_data["packages"].get(uk, {}).get("links", []),
                        "open": True, "is_upgrade": True, "grant_tiers": default_grant_tiers(uk),
                    }
                    admin_states.pop((bot_key, uid), None)
                    save_db()
                    b.reply_to(message, f"✅ <b>⬆️ Upgrade ({fn} → {tn}) – {html.escape(pr)}</b> ထည့်သွင်းပြီးပါပြီ!", parse_mode="HTML", reply_markup=build_admin_main_kb())
                    return
                if action == "pkg_addlink":
                    k = state["key"]
                    name_p, raw_u = ([x.strip() for x in text.split("|", 1)] if "|" in text else ("", text))
                    u = clean_url(raw_u)
                    if not u:
                        b.reply_to(message, "⚠️ <code>https://t.me/+xxx</code> (သို့) <code>P.1 | https://t.me/+xxx</code> ပုံစံအမှန် ပို့ပေးပါ။", parse_mode="HTML", reply_markup=build_cancel_kb())
                        return
                    db_data["packages"][k].setdefault("links", []).append({"name": name_p, "url": u})
                    admin_states.pop((bot_key, uid), None)
                    save_db()
                    b.reply_to(message, f"✅ Link အသစ်ထည့်ပြီးပါပြီ:\n🔗 {html.escape(u)}", parse_mode="HTML", reply_markup=build_admin_main_kb(), disable_web_page_preview=True)
                    return
                if action == "edit_poster_link":
                    u = clean_url(text)
                    if not u:
                        b.reply_to(message, "⚠️ https://t.me/... Link အမှန်ပို့ပါ။", reply_markup=build_cancel_kb())
                        return
                    db_data["poster_link"] = u
                    admin_states.pop((bot_key, uid), None)
                    save_db()
                    b.reply_to(message, "✅ Poster Link ပြောင်းလဲပြီးပါပြီ။", reply_markup=build_admin_main_kb())
                    return
                if action == "add_pay":
                    parts = [x.strip() for x in text.split("|")]
                    if len(parts) < 3:
                        b.reply_to(message, "⚠️ ဥပမာ – <code>Wave | 09123456789 | Min Zayar Oo</code>", parse_mode="HTML")
                        return
                    db_data.setdefault("payments", []).append({"type": parts[0], "number": parts[1], "name": parts[2]})
                    admin_states.pop((bot_key, uid), None)
                    save_db()
                    b.reply_to(message, "✅ ငွေလွှဲအကောင့် အသစ်ထည့်ပြီးပါပြီ။", reply_markup=build_admin_main_kb())
                    return
                if action == "add_admin_acc":
                    parts = [x.strip() for x in text.split("|", 1)]
                    un = parts[0]
                    role = parts[1] if len(parts) > 1 else ""
                    if not un:
                        b.reply_to(message, "⚠️ ဥပမာ – <code>@moon_translate25 | ငွေလွှဲစစ်ရန်</code>", parse_mode="HTML")
                        return
                    if not un.startswith("@") and not un.startswith("http"):
                        un = "@" + un
                    db_data.setdefault("admin_accounts", []).append({"username": un, "role": role})
                    admin_states.pop((bot_key, uid), None)
                    save_db()
                    b.reply_to(message, f"✅ Admin Account <b>{html.escape(un)}</b> ထည့်ပြီးပါပြီ။", parse_mode="HTML", reply_markup=build_admin_main_kb())
                    return
                if action == "edit_welcome":
                    db_data["welcome_text"] = text
                    admin_states.pop((bot_key, uid), None)
                    save_db()
                    b.reply_to(message, "✅ `/start` Welcome စာသား ပြောင်းလဲပြီးပါပြီ။", reply_markup=build_admin_main_kb())
                    return

            if message.reply_to_message:
                target_id = extract_target_user_id(message.reply_to_message)
                if target_id:
                    try:
                        b.send_message(target_id, f"📩 <b>Admin Team မှ အကြောင်းကြားစာ</b>\n\n<blockquote>{html.escape(text)}</blockquote>", parse_mode="HTML")
                        b.reply_to(message, f"✅ Customer (<code>{target_id}</code>) ဆီ စာပို့ပြီးပါပြီ။", parse_mode="HTML")
                    except Exception as e:
                        b.reply_to(message, f"❌ Customer ဆီ ပို့မရပါ: {e}")
                else:
                    b.reply_to(message, "⚠️ Reply ထောက်ထားသောစာထဲတွင် Customer User ID မတွေ့ပါ။")
                return

            send_home_menu(uid, user, attach_reply_kb=False)
            return

        # --- Customer Bottom Keyboard & Text ---
        track_user(user, bot_key)
        if text in (BTN_HOME, "🎬 VIP ဈေးနှုန်းများ"):
            send_home_menu(uid, user, attach_reply_kb=False)
            return

        if text in (BTN_UPLOAD, "🧾 ငွေလွှဲပြေစာ ပို့ရန်"):
            send_pay_screen(uid, user)
            return

        if text == "🖼️ ဇာတ်လမ်း Poster များ":
            send_poster_screen(uid)
            return

        notify_admins(
            b,
            f"💬 <b>Customer စာအသစ်</b> (@{html.escape(bot_usernames.get(bot_key, bot_key))})\n"
            f"👤 Customer: {get_user_display(user)}\n"
            f"🆔 User ID: <code>{user.id}</code>\n"
            f"✉️ စာသား: {html.escape(text)}\n\n"
            f"💡 <i>(ဤစာကို Reply ထောက်ပြီး စာ/ပုံ ပြန်ပို့နိုင်သည်)</i>",
        )
        send_home_menu(uid, user, attach_reply_kb=False)


# ====================================================
# 13. POLLING LOOP PER BOT
# ====================================================
def poll_single_bot(bot_key: str, b: telebot.TeleBot):
    try:
        bot_usernames[bot_key] = b.get_me().username or bot_key
    except Exception:
        bot_usernames[bot_key] = bot_key

    try:
        b.set_my_commands(CUSTOMER_COMMANDS, scope=BotCommandScopeDefault())
    except Exception as e:
        print(f"[{bot_key}] Set customer commands error: {e}", flush=True)

    for aid in ADMIN_IDS:
        ensure_admin_menu(bot_key, b, aid)

    while True:
        try:
            b.remove_webhook()
            time.sleep(2)
            print(f"✅ @{bot_usernames[bot_key]} ({bot_key}) စတင်အလုပ်လုပ်နေပါပြီ...", flush=True)
            b.polling(
                non_stop=True,
                interval=1,
                timeout=20,
                allowed_updates=["message", "callback_query", "chat_join_request"],
            )
        except Exception as e:
            print(f"[{bot_key}] Polling error (restarting in 5s): {e}", flush=True)
            time.sleep(5)


if __name__ == "__main__":
    load_db()
    for bk, bot_instance in bots.items():
        register_handlers(bk, bot_instance)

    threading.Thread(target=run_web, daemon=True).start()
    threading.Thread(target=keep_awake_loop, daemon=True).start()

    for bk, bot_instance in bots.items():
        threading.Thread(target=poll_single_bot, args=(bk, bot_instance), daemon=True).start()

    while True:
        time.sleep(60)
