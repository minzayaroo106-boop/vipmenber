import os, re, json, time, hmac, html, uuid, hashlib, threading
from datetime import datetime, timezone, timedelta
from urllib.parse import parse_qsl
import requests, telebot
from telebot import types
from flask import Flask, request, jsonify, send_file

TOKENS = [t for t in (os.getenv("BOT_TOKEN_1") or os.getenv("BOT_TOKEN"),
          os.getenv("BOT_TOKEN_2"), os.getenv("BOT_TOKEN_3")) if t]
ADMINS = [int(x) for x in (os.getenv("ADMIN_IDS") or os.getenv("ADMIN_ID", "")).split(",") if x.strip()]
DB_CH = int(os.environ["DB_CHANNEL_ID"])
SLIP_CH = int(os.environ["SLIP_ARCHIVE_CHANNEL_ID"])
BASE = (os.getenv("BASE_URL") or os.getenv("RENDER_EXTERNAL_URL", "")).rstrip("/")
DB_FILE = "kenbs_multi_db.json"
MMT = timezone(timedelta(hours=6, minutes=30))
WARN = "⚠️ ပြေစာကို Chat ထဲမပို့ပါနှင့်။ «🧾 ငွေလွှဲပြေစာ ပို့ရန်» ခလုတ်မှသာ ထည့်ပါ။ (အသစ်/Upgrade အားလုံး)"

db_lock, order_lock, jr_lock = threading.RLock(), threading.RLock(), threading.RLock()
bots = [telebot.TeleBot(t) for t in TOKENS]
state, ask = {}, {}

def P(name, price, kind, open_=True):
    return {"name": name, "price": price, "kind": kind, "open": open_}

PKGS = {"m1": P("1 Movie", 1000, "single"), "special": P("1 Movie (အထူးကား)", 2000, "single"),
        "m10": P("10 Movies", 5000, "full"), "m20": P("20 Movies", 6000, "full"),
        "m30": P("30 Movies", 8000, "full")}
for a, b, price in [(10, 20, 2000), (10, 30, 4000), (20, 30, 2000)]:
    PKGS[f"u{a}_{b}"] = P(f"⬆️ Upgrade ({a} → {b})", price, "up")
for a, b in [(10,40),(10,50),(20,40),(20,50),(30,40),(30,50),(40,50)]:
    PKGS[f"u{a}_{b}"] = P(f"⬆️ Upgrade ({a} → {b})", 0, "up", False)

DB = {"packages": PKGS, "orders": {}, "used_slips": {}, "used_tx_ids": {}, "jr": {}, "users": [],
      "poster_link": "https://t.me/+f6ZEADkKaZQwNmRl", "contacts": ["@moon_translate25", "@beststoryken"],
      "payments": [{"type": "KPay", "number": "09764199664", "name": "Min Zayar Oo"}],
      "tier_groups": {str(s): {"chat_id": None, "value": v, "slot": f"P.{n}"}
                      for n, (s, v) in enumerate([(10,5000),(20,6000),(30,8000),(40,10000),(50,12000)], 1)}}

# ---------- database ----------
def load():
    # a failed read stops startup, so the channel copy is never overwritten by defaults
    desc = bots[0].get_chat(DB_CH).description or ""
    if desc.startswith("DB:"):
        ref = json.loads(desc[3:])
        raw = bots[0].download_file(bots[0].get_file(ref["f"]).file_path)
        DB.update(json.loads(raw))
        DB["_ref"] = ref

def save():
    with db_lock, order_lock, jr_lock:
        text = json.dumps(DB, ensure_ascii=False)
    with db_lock:
        with open(DB_FILE, "w", encoding="utf-8") as f:
            f.write(text)
        try:
            ref = DB.get("_ref")
            with open(DB_FILE, "rb") as f:
                m = (bots[0].edit_message_media(types.InputMediaDocument(f), DB_CH, ref["m"])
                     if ref else bots[0].send_document(DB_CH, f))
            DB["_ref"] = {"m": m.message_id, "f": m.document.file_id}
            bots[0].set_chat_description(DB_CH, "DB:" + json.dumps(DB["_ref"]))
        except Exception as e:
            print("DB sync:", e)

# ---------- UI helpers ----------
class StyledButton(types.InlineKeyboardButton):
    def __init__(self, text, style=None, **kw):
        super().__init__(text, **kw)
        self.btn_style = style
    def to_dict(self):
        d = super().to_dict()
        if self.btn_style:
            d["style"] = self.btn_style
        return d

def kb(*rows):
    m = types.InlineKeyboardMarkup()
    for r in rows:
        m.row(*r)
    return m

def btn(text, data, style=None):
    return StyledButton(text, style, callback_data=data)

def pay_btn(i, pkg=""):
    return StyledButton("🧾 ငွေလွှဲပြေစာ ပို့ရန်", "success",
                        web_app=types.WebAppInfo(f"{BASE}/miniapp/upload?bot={i}&pkg={pkg}"))

def safe(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except Exception as e:
        print(e)

# ---------- orders ----------
def caption(o):
    icon = {"pending": "⏳", "approved": "✅", "rejected": "❌"}[o["status"]]
    return (f"{icon} Order {o['id']}\n👤 {html.escape(o['name'])}\n🆔 User ID: <code>{o['uid']}</code>\n"
            f"📦 {o['pkg']} x{o['qty']}\n💰 {o['amount']:,} Ks | TxID {o['tx']}\n"
            f"📝 {html.escape(o['note'])}\n🕒 {o['time']}")

def decide(oid, ok, amount=None):
    with order_lock:
        o = DB["orders"].get(oid)
        if not o or o["status"] != "pending":
            return
        o["status"] = "approved" if ok else "rejected"
        if amount is not None:
            o["amount"] = amount
        if not ok:
            DB["used_slips"].pop(o["hash"], None)
            DB["used_tx_ids"].pop(o["tx"], None)
    for i, chat, mid in o["msgs"]:
        safe(bots[i].edit_message_caption, caption(o), chat, mid, parse_mode="HTML")
    safe(bots[o["bot"]].send_message, o["uid"],
         "✅ ငွေလွှဲမှု အတည်ပြုပြီးပါပြီ။" if ok else "❌ ပြေစာ ငြင်းပယ်ခံရပါသည်။ ပြန်စစ်ပြီး တင်ပါ။")
    refresh_jr(o["uid"])
    save()

# ---------- join requests ----------
def max_tier(uid):
    best = 0
    for g in DB["tier_groups"].values():
        for b in bots if g["chat_id"] else []:
            try:
                m = b.get_chat_member(g["chat_id"], uid)
            except Exception:
                continue
            if m.status in ("member", "administrator", "creator") or (m.status == "restricted" and m.is_member):
                best = max(best, g["value"])
            break
    return best

def pay_status(uid, chat):
    ok = [o for o in list(DB["orders"].values()) if o["uid"] == uid and o["status"] == "approved"]
    need = next((g["value"] for g in DB["tier_groups"].values() if g["chat_id"] == chat), None)
    if need is None:
        total = sum(o["amount"] for o in ok)
        return (f"🟢 ငွေလွှဲပြီး : {total:,} Ks", "success") if total else ("🔴 ငွေမလွှဲရသေးပါ (0 Ks)", "danger")
    multi = [o for o in ok if o["kind"] != "single"]
    paid = sum(o["amount"] for o in multi)
    if any(o["kind"] == "full" for o in multi):
        old = 0
    elif multi:   # tier saved at upload time, so a later join is not counted twice
        old = min(o["base"] for o in multi)
    else:
        old = max_tier(uid)
    if not paid:
        return (f"🔴 Upgrade မလွှဲရသေး (ဟောင်း: {old:,} Ks)" if old else "🔴 ငွေမလွှဲရသေးပါ (0 Ks)", "danger")
    total = old + paid
    if total < need:
        return f"🔴 ငွေမပြည့်သေး ({total:,} / {need:,} Ks)", "danger"
    detail = f"ဟောင်း {old:,} + Upgrade {paid:,} = {total:,}" if old else f"{total:,}"
    return f"🟢 ငွေပြည့်ပြီး ({detail} Ks)", "success"

def jr_kb(key, j):
    text, style = pay_status(j["uid"], j["chat"])
    return kb([btn(text, "st:" + key, style)],
              [btn("✅ Accept", "ja:" + key, "success"), btn("❌ Decline", "jd:" + key, "danger")])

def refresh_jr(uid):
    for key, j in list(DB["jr"].items()):
        if j["uid"] == uid:
            mark = jr_kb(key, j)
            for i, c, mid in j["msgs"]:
                safe(bots[i].edit_message_reply_markup, c, mid, reply_markup=mark)

# ---------- handlers ----------
def register(i, bot):
    def menu(chat):
        if chat not in DB["users"]:   # one message cannot carry both keyboards
            rk = types.ReplyKeyboardMarkup(resize_keyboard=True, is_persistent=True)
            rk.row("🏠 မူလမီနူး", "🧾 ပြေစာပို့ရန်")
            bot.send_message(chat, "👋 မင်္ဂလာပါ", reply_markup=rk)
            DB["users"].append(chat)
            save()
        bot.send_message(chat, "🎬 VIP Movie\n\n" + WARN, reply_markup=kb(
            [btn("🎬 VIP ဝင်မယ် / ဈေးနှုန်းကြည့်မယ်", "ls:new", "primary")],
            [btn("🔄 သက်တမ်းတိုး / Upgrade", "ls:up")], [pay_btn(i)],
            [types.InlineKeyboardButton("🖼️ Poster များ", url=DB["poster_link"]), btn("🎥 ဝယ်နည်း", "help")],
            [btn("📋 ကျွန်ုပ်၏ Order များ", "my")]))

    help_text = "Package ရွေး → ငွေလွှဲ → ပြေစာတင်ပါ။\n" + WARN

    @bot.message_handler(commands=["start", "pay", "poster", "guide"], chat_types=["private"])
    def commands(m):
        cmd = m.text.split()[0][1:].split("@")[0]
        if cmd == "start":
            menu(m.chat.id)
        elif cmd == "pay":
            bot.send_message(m.chat.id, WARN, reply_markup=kb([pay_btn(i)]))
        elif cmd == "poster":
            bot.send_message(m.chat.id, DB["poster_link"])
        else:
            bot.send_message(m.chat.id, help_text + "\n" + " ".join(DB["contacts"]))

    @bot.message_handler(commands=["settier"], func=lambda m: m.from_user.id in ADMINS)
    def settier(m):
        try:
            _, slot, chat = m.text.split()
            DB["tier_groups"][slot]["chat_id"] = int(chat)
            save()
            bot.reply_to(m, "✅")
        except (ValueError, KeyError):
            bot.reply_to(m, "/settier 10 -100xxxxxxxxxx")

    @bot.message_handler(func=lambda m: (i, m.chat.id) in state)
    def new_amount(m):
        if m.text and m.text.isdecimal():
            decide(state.pop((i, m.chat.id)), True, int(m.text))
            bot.reply_to(m, "✅")
        else:
            state.pop((i, m.chat.id))
            bot.reply_to(m, "ပယ်ဖျက်ပြီး")

    @bot.message_handler(func=lambda m: m.chat.id in ADMINS and m.reply_to_message is not None,
                         content_types=["text", "photo", "video", "document", "voice"])
    def admin_reply(m):
        r = m.reply_to_message
        found = re.search(r"(?:User ID:|🆔)\s*(\d+)", r.text or r.caption or "")
        uid = int(found.group(1)) if found else (r.forward_from.id if r.forward_from else None)
        if not uid:
            return
        try:
            bot.copy_message(uid, m.chat.id, m.message_id)
            bot.reply_to(m, "✅")
        except Exception as e:
            bot.reply_to(m, f"❌ မပို့နိုင်ပါ (Bot ကို Block ထားနိုင်သည်): {e}")

    @bot.message_handler(chat_types=["private"], content_types=["text", "photo", "video", "document", "voice"])
    def customer(m):
        if m.text == "🏠 မူလမီနူး":
            return menu(m.chat.id)
        if m.text == "🧾 ပြေစာပို့ရန်" or m.content_type in ("photo", "document"):
            return bot.send_message(m.chat.id, WARN, reply_markup=kb([pay_btn(i)]))
        if m.chat.id not in ADMINS:
            for a in ADMINS:
                safe(bot.send_message, a, f"💬 {m.from_user.full_name}\n🆔 User ID: {m.chat.id}\n{m.text or ''}")
                if m.content_type != "text":
                    safe(bot.forward_message, a, m.chat.id, m.message_id)

    @bot.chat_join_request_handler()
    def join(r):
        uid, key = r.from_user.id, f"{r.chat.id}:{r.from_user.id}"
        with jr_lock:
            first = key not in DB["jr"]
            j = DB["jr"].setdefault(key, {"uid": uid, "chat": r.chat.id, "msgs": []})
        if first:
            safe(bot.send_message, r.user_chat_id, "📩 Join Request ရပါပြီ။\n" + WARN, reply_markup=kb([pay_btn(i)]))
        for a in ADMINS:
            sent = safe(bot.send_message, a, f"🔔 Join: {r.chat.title}\n👤 {r.from_user.full_name}\n🆔 User ID: {uid}",
                        reply_markup=jr_kb(key, j))
            if sent:
                j["msgs"].append([i, a, sent.message_id])
        save()

    @bot.callback_query_handler(func=lambda c: True)
    def callback(c):
        act, _, arg = c.data.partition(":")
        chat = c.message.chat.id
        admin = c.from_user.id in ADMINS
        if act in ("ok", "no", "ed", "st", "ja", "jd") and not admin:
            return bot.answer_callback_query(c.id, "⛔")
        if act == "st":
            j = DB["jr"].get(arg)
            return bot.answer_callback_query(c.id, pay_status(j["uid"], j["chat"])[0] if j else "ပြီးပါပြီ", show_alert=True)
        bot.answer_callback_query(c.id)
        if act == "ls":
            rows = [[btn(f"{p['name']} - {p['price']:,} Ks", "pk:" + k)] for k, p in DB["packages"].items()
                    if p["open"] and (p["kind"] == "up") == (arg == "up")]
            bot.send_message(chat, WARN, reply_markup=kb(*rows))
        elif act == "pk" and DB["packages"].get(arg, {}).get("open"):
            p = DB["packages"][arg]
            acc = "\n".join(f"{x['type']}: <code>{x['number']}</code> ({x['name']})" for x in DB["payments"])
            bot.send_message(chat, f"📦 {p['name']} - {p['price']:,} Ks\n{acc}\n\n{WARN}",
                             parse_mode="HTML", reply_markup=kb(*([[types.InlineKeyboardButton("🔗 Join Request ပို့ရန်", url=p["link"])]] if p.get("link") else []), [pay_btn(i, arg)]))
        elif act == "help":
            bot.send_message(chat, help_text)
        elif act == "my":
            names = {"pending": "⏳ စစ်နေဆဲ", "approved": "✅ အတည်ပြုပြီး", "rejected": "❌ ငြင်းပယ်"}
            mine = [o for o in list(DB["orders"].values()) if o["uid"] == chat][-5:]
            bot.send_message(chat, "\n".join(f"{o['pkg']} - {names[o['status']]}" for o in mine) or "Order မရှိသေးပါ")
        elif act in ("ok", "no"):
            decide(arg, act == "ok")
        elif act == "ed":
            ask.pop((i, chat), None)
            state[(i, chat)] = arg
            bot.send_message(chat, "💰 ငွေပမာဏကို ဂဏန်းဖြင့် ပို့ပါ")
        elif act in ("ja", "jd"):
            with jr_lock:
                j = DB["jr"].pop(arg, None)
            if not j:
                return
            try:
                (bot.approve_chat_join_request if act == "ja" else bot.decline_chat_join_request)(j["chat"], j["uid"])
            except Exception as e:
                DB["jr"][arg] = j
                return bot.send_message(chat, f"❌ {e}")
            for n, c_id, mid in j["msgs"]:
                safe(bots[n].edit_message_reply_markup, c_id, mid, reply_markup=None)
            save()

# ---------- admin panel ----------
PROMPTS = {"price": "💰 ဈေးအသစ် (ဥပမာ 2000)", "link": "🔗 Join Request Link (https://...)  ဖျက်ရန် -",
           "tier": "🏅 Channel ID (-100...)", "poster": "🖼️ Poster Link (https://...)",
           "contact": "📞 @user1 @user2", "pay": "💳 KPay | 09xxx | နာမည်\nအကောင့်တစ်ခု တစ်ကြောင်း၊ အကုန်ပြန်ရေးပါ",
           "newup": "⬆️ 50 | 60 | 2000"}

def number(text):
    return int(re.sub(r"\D", "", text))

def https_link(text):
    if not text.startswith("https://") or " " in text:
        raise ValueError
    return text

def apply_setting(field, text):
    kind, _, key = field.partition(":")
    if kind == "price":
        if not number(text):
            raise ValueError
        DB["packages"][key]["price"] = number(text)
    elif kind == "link":
        DB["packages"][key]["link"] = "" if text == "-" else https_link(text)
    elif kind == "tier":
        if not text.startswith("-100"):
            raise ValueError
        DB["tier_groups"][key]["chat_id"] = int(text)
    elif kind == "poster":
        DB["poster_link"] = https_link(text)
    elif kind == "contact":
        DB["contacts"] = text.split()
    elif kind == "pay":
        rows = [[x.strip() for x in line.split("|")] for line in text.splitlines() if line.strip()]
        if re.search(r"[<>&]", text) or not rows or any(len(r) != 3 or not all(r) for r in rows):
            raise ValueError
        DB["payments"] = [dict(zip(("type", "number", "name"), r)) for r in rows]
    elif kind == "newup":
        a, b, price = map(number, text.split("|"))
        if b <= a or not price:
            raise ValueError
        DB["packages"][f"u{a}_{b}"] = P(f"⬆️ Upgrade ({a} → {b})", price, "up")

def panel():
    n = sum(o["status"] == "pending" for o in list(DB["orders"].values()))
    return kb([btn(f"⏳ မစစ်ရသေးသော Slip ({n})", "a:pend", "primary")],
              [btn("📦 Package / ဈေး / Join Link", "a:pkgs")],
              [btn("💳 ငွေလွှဲအကောင့်", "a:in:pay"), btn("📞 Contact", "a:in:contact")],
              [btn("🖼️ Poster Link", "a:in:poster"), btn("🏅 Tier Group", "a:tiers")],
              [btn("⬆️ Upgrade အသစ်ထည့်ရန်", "a:in:newup")])

def pkg_kb(key):
    p = DB["packages"][key]
    return kb([btn("🟢 ဖွင့်ထား (နှိပ်၍ပိတ်)" if p["open"] else "🔴 ပိတ်ထား (နှိပ်၍ဖွင့်)", "a:tog:" + key,
                   "success" if p["open"] else "danger")],
              [btn(f"💰 {p['price']:,} Ks", "a:in:price:" + key),
               btn("🔗 Link " + ("✅" if p.get("link") else "➕"), "a:in:link:" + key)])

def order_kb(oid):
    return kb([btn("✅ Approve", "ok:" + oid, "success")], [btn("✏️ ငွေပြင်ပြီး Approve", "ed:" + oid, "primary")],
              [btn("⚠️ Reject", "no:" + oid, "danger")])

def register_admin(i, bot):
    @bot.message_handler(commands=["admin"], chat_types=["private"], func=lambda m: m.from_user.id in ADMINS)
    def admin(m):
        ask.pop((i, m.chat.id), None)
        state.pop((i, m.chat.id), None)
        bot.send_message(m.chat.id, "⚙️ Admin Panel", reply_markup=panel())

    @bot.message_handler(func=lambda m: (i, m.chat.id) in ask and not m.reply_to_message
                         and not (m.text or "").startswith("/"))
    def setting_input(m):
        try:
            apply_setting(ask[(i, m.chat.id)], m.text.strip())
        except (ValueError, KeyError):
            return bot.reply_to(m, "❌ ပုံစံမှားနေပါသည်။ ထပ်ပို့ပါ (ပယ်ရန် /admin)")
        ask.pop((i, m.chat.id))
        save()
        bot.reply_to(m, "✅ သိမ်းပြီးပါပြီ", reply_markup=panel())

    @bot.callback_query_handler(func=lambda c: c.data.startswith("a:"))
    def admin_buttons(c):
        if c.from_user.id not in ADMINS:
            return bot.answer_callback_query(c.id, "⛔")
        act, _, arg = c.data[2:].partition(":")
        chat = c.message.chat.id
        if act == "tog":
            p = DB["packages"][arg]
            if not p["open"] and not p["price"]:
                return bot.answer_callback_query(c.id, "ဈေး အရင်သတ်မှတ်ပါ", show_alert=True)
            p["open"] = not p["open"]
            bot.answer_callback_query(c.id)
            bot.edit_message_reply_markup(chat, c.message.message_id, reply_markup=pkg_kb(arg))
            return save()
        bot.answer_callback_query(c.id)
        if act == "pkgs":
            rows = [[btn(("🟢 " if p["open"] else "🔴 ") + f"{p['name']} - {p['price']:,}", "a:p:" + k)]
                    for k, p in DB["packages"].items()]
            bot.send_message(chat, "📦 ရွေးပါ", reply_markup=kb(*rows))
        elif act == "p":
            bot.send_message(chat, DB["packages"][arg]["name"], reply_markup=pkg_kb(arg))
        elif act == "tiers":
            rows = [[btn(f"{g['slot']} ({k} ကား) {g['chat_id'] or '❌'}", "a:in:tier:" + k)]
                    for k, g in DB["tier_groups"].items()]
            bot.send_message(chat, "🏅 Tier Group", reply_markup=kb(*rows))
        elif act == "in":
            state.pop((i, chat), None)
            ask[(i, chat)] = arg
            bot.send_message(chat, PROMPTS[arg.split(":")[0]])
        elif act == "pend":
            rows = [[btn(f"{o['name']} | {o['pkg']} | {o['amount']:,}", "a:o:" + k)]
                    for k, o in list(DB["orders"].items()) if o["status"] == "pending"]
            bot.send_message(chat, f"⏳ Pending: {len(rows)}", reply_markup=kb(*rows[:30]) if rows else None)
        elif act == "o":
            o = DB["orders"].get(arg)
            if not o or o["status"] != "pending":
                return bot.send_message(chat, "စစ်ပြီးသားပါ")
            ref = next((r for r in o["msgs"] if r[1] == SLIP_CH), o["msgs"][0])
            sent = safe(bot.copy_message, chat, ref[1], ref[2], reply_markup=order_kb(arg))
            if not sent:
                return bot.send_message(chat, "❌ Slip Channel မှာ ဒီ Bot ကို admin ထည့်ပါ")
            o["msgs"].append([i, chat, sent.message_id])
            save()

# ---------- web ----------
app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024

def verify(init_data, token):
    data = dict(parse_qsl(init_data, keep_blank_values=True))
    given = data.pop("hash", "")
    check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest