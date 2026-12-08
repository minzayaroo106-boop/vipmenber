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
state = {}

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
                             parse_mode="HTML", reply_markup=kb([pay_btn(i, arg)]))
        elif act == "help":
            bot.send_message(chat, help_text)
        elif act == "my":
            names = {"pending": "⏳ စစ်နေဆဲ", "approved": "✅ အတည်ပြုပြီး", "rejected": "❌ ငြင်းပယ်"}
            mine = [o for o in list(DB["orders"].values()) if o["uid"] == chat][-5:]
            bot.send_message(chat, "\n".join(f"{o['pkg']} - {names[o['status']]}" for o in mine) or "Order မရှိသေးပါ")
        elif act in ("ok", "no"):
            decide(arg, act == "ok")
        elif act == "ed":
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

# ---------- web ----------
app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024

def verify(init_data, token):
    data = dict(parse_qsl(init_data, keep_blank_values=True))
    given = data.pop("hash", "")
    check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    good = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(good, given) or time.time() - int(data.get("auth_date", 0)) > 86400:
        return None
    return json.loads(data.get("user", "null"))

@app.get("/")
@app.get("/health")
def health():
    return "OK"

@app.get("/miniapp/upload")
def miniapp():
    return send_file("upload.html")

@app.get("/api/upload-config")
def config():
    return jsonify(payments=DB["payments"], packages={k: p for k, p in DB["packages"].items() if p["open"]})

@app.post("/api/upload-slip")
def upload():
    def fail(msg, code=400):
        return jsonify(ok=False, error=msg), code
    form = request.form
    try:
        i, qty = int(form.get("bot", 0)), int(form.get("qty", 1))
        user = verify(form.get("initData", ""), TOKENS[i])
    except (ValueError, IndexError):
        return fail("bad request")
    if not user:
        return fail("auth failed", 403)
    key, tx, note = form.get("package", ""), form.get("tx_id", ""), form.get("note", "").strip()[:200]
    p, file = DB["packages"].get(key), request.files.get("slip")
    if not p or not p["open"] or not file or not file.mimetype.startswith("image/"):
        return fail("package / ပုံ မမှန်ပါ")
    if not re.fullmatch(r"[0-9]{6}", tx):
        return fail("TxID ဂဏန်း ၆ လုံး လိုပါသည်")
    if p["kind"] == "single" and (not note or not 1 <= qty <= 20):
        return fail("ဇာတ်ကားနာမည် / အရေအတွက် စစ်ပါ")
    qty = qty if p["kind"] == "single" else 1
    raw = file.read()
    digest = hashlib.sha256(raw).hexdigest()
    base = max_tier(user["id"]) if p["kind"] == "up" else 0
    with order_lock:
        if digest in DB["used_slips"] or tx in DB["used_tx_ids"]:
            return fail("ဤပြေစာ တင်ပြီးသားဖြစ်ပါသည်", 409)
        oid = uuid.uuid4().hex[:8]
        o = {"id": oid, "uid": user["id"], "name": user.get("first_name", ""), "bot": i, "pkg": p["name"],
             "kind": p["kind"], "qty": qty, "amount": p["price"] * qty, "tx": tx, "note": note, "base": base,
             "hash": digest, "status": "pending", "msgs": [], "time": datetime.now(MMT).strftime("%Y-%m-%d %H:%M")}
        DB["orders"][oid] = o
        DB["used_slips"][digest] = DB["used_tx_ids"][tx] = oid
    mark = kb([btn("✅ Approve", "ok:" + oid, "success")], [btn("✏️ ငွေပြင်ပြီး Approve", "ed:" + oid, "primary")],
              [btn("⚠️ Reject", "no:" + oid, "danger")])
    for target in [SLIP_CH] + ADMINS:
        sent = safe(bots[i].send_photo, target, raw, caption=caption(o), parse_mode="HTML", reply_markup=mark)
        if sent:
            o["msgs"].append([i, target, sent.message_id])
    if not o["msgs"]:
        with order_lock:
            DB["orders"].pop(oid)
            DB["used_slips"].pop(digest)
            DB["used_tx_ids"].pop(tx)
        return fail("ပို့မရပါ၊ ထပ်စမ်းပါ", 502)
    save()
    return jsonify(ok=True, order_id=oid)

def keep_awake():
    while True:
        time.sleep(int(os.getenv("KEEP_AWAKE_SECONDS", "240")))
        safe(requests.get, BASE + "/health", timeout=10)

if __name__ == "__main__":
    load()
    for i, bot in enumerate(bots):
        register(i, bot)
        cmds = [types.BotCommand(c, c) for c in ("start", "pay", "poster", "guide")]
        safe(bot.set_my_commands, cmds, scope=types.BotCommandScopeDefault())
        for a in ADMINS:
            safe(bot.set_my_commands, [types.BotCommand("start", "start"), types.BotCommand("settier", "Tier Group")],
                 scope=types.BotCommandScopeChat(a))
        safe(bot.remove_webhook)
        threading.Thread(target=bot.infinity_polling, daemon=True,
                         kwargs={"allowed_updates": ["message", "callback_query", "chat_join_request"]}).start()
    threading.Thread(target=keep_awake, daemon=True).start()
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "10000")))
