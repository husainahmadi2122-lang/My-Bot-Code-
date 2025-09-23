# -*- coding: utf-8 -*-
# merged_main_final_modified2.py — PTB assistants (group RR) with settlements and commissions
# Requires: python-telegram-bot==20.6 , pyTelegramBotAPI>=4.14.0 , jdatetime
# Save as merged_main_final_modified2.py and run. Make backup of db.sqlite3 first.

import asyncio, re, html, time, threading, sqlite3, datetime as dt
from typing import Dict, Set, Tuple, Optional, List

# =========================
# ======== CONFIG =========
# =========================

# --- ربات اصلی (TeleBot) ---
BOT_TOKEN = "7605512680:AAFEfrOJmCPnc5cIA2gMrBDP9Y5SRcaoe_c"  # توکن ربات
OWNER_ID  = 7982071262
ADMIN_REVIEW_CHAT_ID =- 1002536102247   # آیدی گروه بررسی ثبت نام‌ها (تغییر به گروه واقعی اگر لازم)

DB_PATH = "db.sqlite3"

# --- دستیارهای گروهی (PTB) ---
ASSISTANT_TOKENS = [
    "8438736415:AAF7ogE9xzjIGOh0f_ZZ0cSJxNy3L-HM8ZA",  # Assistant #1
    "8059523996:AAELF4Kd9Q9mmf00ktHKX9ada0PizdG2gNU",  # Assistant #2
]

# === هماهنگی: issuer_bot همان BOT_TOKEN ربات اصلی است
ACCOUNTING_BOT_TOKEN = BOT_TOKEN
ACCOUNTING_BOT_URL   = ""  # پر می‌شود پس از getMe TeleBot

# =========================
# ===== TeleBot (PV) =====
# =========================
import telebot
from telebot.types import (ReplyKeyboardMarkup, KeyboardButton,
                           InlineKeyboardMarkup, InlineKeyboardButton)

bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML")

# ========= DB =========
def db():
    con = sqlite3.connect(DB_PATH, check_same_thread=False)
    con.row_factory = sqlite3.Row
    return con

def db_init():
    con=db(); cur=con.cursor()
    cur.execute("""CREATE TABLE IF NOT EXISTS users(
        user_id INTEGER PRIMARY KEY,
        first_name TEXT, last_name TEXT, alias TEXT,
        phone TEXT, tg_username TEXT,
        approved INTEGER DEFAULT 0,
        created_at TEXT
    )""")
    cur.execute("""CREATE TABLE IF NOT EXISTS ledger(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER, kind TEXT, amount REAL, created_at TEXT
    )""")
    cur.execute("""CREATE TABLE IF NOT EXISTS referrals(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        inviter_id INTEGER, invitee_id INTEGER, created_at TEXT
    )""")
    cur.execute("""CREATE TABLE IF NOT EXISTS trades(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER, side TEXT, size INTEGER, leverage INTEGER,
        commission REAL, price REAL, pnl REAL, symbol TEXT, ts TEXT
    )""")
    cur.execute("""CREATE TABLE IF NOT EXISTS reg_msgs(
        user_id INTEGER PRIMARY KEY,
        chat_id INTEGER, message_id INTEGER
    )""")
    cur.execute("""CREATE TABLE IF NOT EXISTS volumes(
        user_id INTEGER PRIMARY KEY,
        extra_units INTEGER DEFAULT 0
    )""")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_ledger_user ON ledger(user_id)")
    # جدول جدید برای ذخیره DAILY_STATE و حالت‌های دیگر
    cur.execute("""CREATE TABLE IF NOT EXISTS daily_states(
        user_id INTEGER PRIMARY KEY,
        state_data TEXT  -- JSON string of DAILY_STATE
    )""")
    # جدول برای تسویه‌ها
    cur.execute("""CREATE TABLE IF NOT EXISTS settlements(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        settle_price INTEGER,
        settle_date TEXT,
        settle_message_id INTEGER,
        group_chat_id INTEGER,
        status TEXT DEFAULT 'active'  -- active, canceled, modified
    )""")
    # جدول برای معاملات فردایی
    cur.execute("""CREATE TABLE IF NOT EXISTS tomorrow_trades(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER, side TEXT, qty INTEGER, price INTEGER, ts TEXT
    )""")
    con.commit()
db_init()

# >>> ADD-ON: مهاجرت دیتابیس برای جدول tomorrow_trades (افزودن ستون‌های لازم اگر نبود)
def _db_migrate_tomorrow_trades():
    try:
        con=db(); cur=con.cursor()
        cur.execute("PRAGMA table_info(tomorrow_trades)")
        rows = cur.fetchall()
        cols = { (r["name"] if "name" in r.keys() else r[1]) for r in rows }
        def _add(col_name, ddl):
            if col_name not in cols:
                cur.execute(f"ALTER TABLE tomorrow_trades ADD COLUMN {ddl}")
                con.commit()
                cols.add(col_name)
        _add("side",  "side TEXT")
        _add("qty",   "qty INTEGER")
        _add("price", "price INTEGER")
        _add("ts",    "ts TEXT")
    except Exception as e:
        print("[DB MIGRATE tomorrow_trades] ERR:", e)
_db_migrate_tomorrow_trades()
# <<< ADD-ON END

# ========= UTILS =========
def number_f(x):
    try:
        return f"{float(x):,.2f}".replace(",", "٬")
    except: return str(x)

def ensure_user(u):
    con=db(); cur=con.cursor()
    cur.execute("SELECT 1 FROM users WHERE user_id=?", (u.id,))
    if not cur.fetchone():
        cur.execute("""INSERT INTO users(user_id, first_name, last_name, alias, phone, tg_username, approved, created_at)
                       VALUES(?,?,?,?,?,?,0,?)""",
                    (u.id, "", "", "", "", (u.username or ""), dt.datetime.utcnow().isoformat()))
        con.commit()

def get_user(u):
    uid = u.id if hasattr(u, "id") else int(u["user_id"])
    con=db(); cur=con.cursor()
    cur.execute("SELECT * FROM users WHERE user_id=?", (uid,))
    return cur.fetchone()

# ledger balance calculation
def user_balance(uid:int)->float:
    con=db(); cur=con.cursor()
    cur.execute("""SELECT COALESCE(SUM(CASE WHEN kind IN('deposit','adj') THEN amount ELSE 0 END),0)
                   - COALESCE(SUM(CASE WHEN kind IN('commission') THEN amount ELSE 0 END),0) AS bal
                   FROM ledger WHERE user_id=?""",(uid,))
    r=cur.fetchone()
    return float(r["bal"] if r and r["bal"] is not None else 0)

def add_ledger(uid:int, kind:str, amount:float):
    con=db(); cur=con.cursor()
    cur.execute("INSERT INTO ledger(user_id, kind, amount, created_at) VALUES(?,?,?,?)",
                (uid, kind, float(amount), dt.datetime.utcnow().isoformat()))
    con.commit()

def save_reg_msg(user_id:int, chat_id:int, msg_id:int):
    con=db(); cur=con.cursor()
    cur.execute("REPLACE INTO reg_msgs(user_id, chat_id, message_id) VALUES(?,?,?)",
                (user_id, chat_id, msg_id))
    con.commit()

def edit_reg_msg(user_id:int, new_text:str, new_markup=None):
    con=db(); cur=con.cursor()
    cur.execute("SELECT * FROM reg_msgs WHERE user_id=?", (user_id,))
    r=cur.fetchone()
    if not r: return
    try:
        bot.edit_message_text(new_text, chat_id=r["chat_id"], message_id=r["message_id"],
                              reply_markup=new_markup, disable_web_page_preview=True)
    except Exception as e:
        print("EDIT_REG_MSG_ERR:", e)

# volumes helpers (اعتباری/اضافه کردن واحد)
def get_extra_units(uid:int)->int:
    con=db(); cur=con.cursor()
    cur.execute("SELECT extra_units FROM volumes WHERE user_id=?", (uid,))
    r = cur.fetchone()
    return int(r["extra_units"]) if r and r["extra_units"] is not None else 0

def add_extra_units(uid:int, units:int):
    con=db(); cur=con.cursor()
    cur.execute("SELECT extra_units FROM volumes WHERE user_id=?", (uid,))
    r = cur.fetchone()
    if not r:
        cur.execute("INSERT INTO volumes(user_id, extra_units) VALUES(?,?)", (uid, units))
    else:
        cur.execute("UPDATE volumes SET extra_units = extra_units + ? WHERE user_id=?", (units, uid))
    con.commit()

def subtract_extra_units(uid:int, units:int):
    con=db(); cur=con.cursor()
    cur.execute("UPDATE volumes SET extra_units = MAX(0, extra_units - ?) WHERE user_id=?", (units, uid))
    con.commit()

def reset_extra_units(uid:int):
    con=db(); cur=con.cursor()
    cur.execute("UPDATE volumes SET extra_units = 0 WHERE user_id=?", (uid,))
    con.commit()

# ارقام فارسی/عربی
PERSIAN_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹", "0123456789")
ARABIC_DIGITS  = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")
def normalize_digits(s:str)->str:
    return s.translate(PERSIAN_DIGITS).translate(ARABIC_DIGITS)

def parse_amount(text:str)->float:
    t = normalize_digits(text.lower())
    mult = 1
    if "میلیارد" in t: mult = 1_000_000_000
    elif "میلیون" in t: mult = 1_000_000
    elif "هزار" in t:   mult = 1_000
    m = re.search(r'(\d+(?:\.\d+)?)', t.replace("٬"," ").replace(","," "))
    if not m:
        raise ValueError("no number")
    return float(m.group(1)) * mult

# ========= KEYBOARDS =========
def kb_start():
    kb=ReplyKeyboardMarkup(resize_keyboard=True)
    kb.add(KeyboardButton("👥 عضویت"), KeyboardButton("ℹ️ راهنما"))
    kb.add(KeyboardButton("📱 آدرس واریز تومان"))
    return kb

def kb_rules_accept():
    kb=ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    kb.add(KeyboardButton("✅ قوانین را می‌پذیرم"))
    kb.add(KeyboardButton("🔙 بازگشت"))
    return kb

def kb_request_phone():
    kb=ReplyKeyboardMarkup(resize_keyboard=True)
    kb.add(KeyboardButton("📱 ارسال شماره", request_contact=True))
    kb.add(KeyboardButton("🔙 بازگشت_شروع"))
    return kb

def kb_back_main():
    kb=ReplyKeyboardMarkup(resize_keyboard=True)
    kb.add(KeyboardButton("🔙 بازگشت_شروع"))
    return kb

def kb_main():
    kb=ReplyKeyboardMarkup(resize_keyboard=True)
    kb.row(KeyboardButton("📈📉 معاملات"), KeyboardButton("🧾 تسویه موقت"))
    kb.row(KeyboardButton("💰 موجودی مالی"), KeyboardButton("🟢 عملکرد من"))
    kb.row(KeyboardButton("ℹ️ راهنما"), KeyboardButton("💰 کسب درآمد"))
    kb.row(KeyboardButton("📲 آدرس واریز تومان"))
    return kb

def kb_earn():
    kb=ReplyKeyboardMarkup(resize_keyboard=True)
    kb.row(KeyboardButton("💰 دعوت افراد جدید"), KeyboardButton("👥 زیر مجموعه من"))
    kb.row(KeyboardButton("🔙 بازگشت"))
    return kb

WELCOME = "👋 لطفاً یکی از گزینه‌های زیر را انتخاب کنید.\n~~~~~~~~~~~~~~~~~~~~~~"
RULES_TXT = ("..                    بِسْمِ اللَّهِ الرَّحْمَنِ الرَّحِیمِ\n"
             "به نام خدایی که فرصت‌های ناب را به اهل آن می‌بخشد💸\n"
             "اتاق معاملات دلار هرات آریانا؛ جایی برای تحقق رؤیاهای مالی شما 💸\n…")
HELP_TXT = ("..                    بِسْمِ اللَّهِ الرَّحْمَنِ الرَّحِیمِ"
            "به نام خدایی که فرصت‌های ناب را به اهل آن می‌بخشد💸"
            "اتاق معاملات دلار هرات آریانا؛ جایی برای تحقق رؤیاهای مالی شما 💸"
            "🌟 اگر به دنبال محیطی امن و حرفه‌ای برای رشد سرمایه هستید، اینجا جای شماست!\n"
            "✅ شروع با 60 تومان برای هر بسته (امکان واریز تومان)\n"
            "✅ با موجودی 80 تومان، لوریج فعال\n"
            "✅ هر بسته معادل 5000 دلار\n"
            "✅ ربات کال مارجین\n"
            "✅ تسویه روزانه 12:30 (به‌جز جمعه)\n"
            "✅ برداشت‌ها تا ساعت 16 (به‌جز تعطیلات رسمی)\n"
            "📥 ثبت‌نام آسان: @AriyanaHerat1_bot\n"
            "📩 پشتیبانی: @ariyana_admin\n"
            "🌟 اعتماد شما اعتبار ماست 🌱")
USDT_ADDR_TXT = ("آدرس جهت واریز تومان Trc20:\n"
                 "از ادمین بگیرید.\n"
                 "❗نکته1: پروتکل انتقال Trc20 می‌باشد\n"
                 "❗نکته2: لطفا پس از واریز فیش خود را به اکانت حسابداری ارسال کنید: @ariyana_admin")

# ========= STATE =========
PENDING = {}
def reset_stage(uid): PENDING.pop(uid, None)

# ======= helper: فقط PV =======
def is_pv_msg(m):
    return getattr(m.chat, "type", "") == "private"

# ========= START / REGISTRATION HANDLERS (TeleBot PV) =========
@bot.message_handler(commands=['start'])
def cmd_start(m):
    if not is_pv_msg(m): return
    ensure_user(m.from_user)
    if m.text and "start=" in m.text:
        try:
            ref_id = int(m.text.split("start=")[-1])
            if ref_id != m.from_user.id:
                con=db(); cur=con.cursor()
                cur.execute("SELECT 1 FROM referrals WHERE inviter_id=? AND invitee_id=?",
                            (ref_id, m.from_user.id))
                if not cur.fetchone():
                    cur.execute("INSERT INTO referrals(inviter_id, invitee_id, created_at) VALUES(?,?,?)",
                                (ref_id, m.from_user.id, dt.datetime.utcnow().isoformat()))
                    con.commit()
        except: pass
    u = get_user(m.from_user)
    if u and u["approved"]:
        bot.send_message(m.chat.id, WELCOME, reply_markup=kb_main())
    else:
        bot.send_message(m.chat.id, WELCOME, reply_markup=kb_start())

@bot.message_handler(func=lambda m: m.text=="ℹ️ راهنما")
def mh_help(m):
    if not is_pv_msg(m): return
    bot.send_message(m.chat.id, HELP_TXT, reply_markup=kb_start())

@bot.message_handler(func=lambda m: m.text=="📱 آدرس واریز تومان")
def mh_usdt(m):
    if not is_pv_msg(m): return
    bot.send_message(m.chat.id, USDT_ADDR_TXT, reply_markup=kb_start())

# ========= REGISTRATION =========
@bot.message_handler(func=lambda m: m.text=="👥 عضویت")
def mh_join(m):
    if not is_pv_msg(m): return
    u=get_user(m.from_user)
    if u and u["approved"]:
        return bot.send_message(m.chat.id, "شما قبلاً تایید شده‌اید.", reply_markup=kb_main())
    if u and (u["first_name"] or u["last_name"] or u["alias"] or u["phone"]) and not u["approved"]:
        return bot.send_message(m.chat.id, "✅ شما قبلاً ثبت‌نام کرده‌اید. لطفاً منتظر تایید مدیر باشید.", reply_markup=kb_start())
    bot.send_message(m.chat.id, RULES_TXT, reply_markup=kb_rules_accept())

@bot.message_handler(func=lambda m: m.text=="✅ قوانین را می‌پذیرم")
def mh_accept_rules(m):
    if not is_pv_msg(m): return
    ensure_user(m.from_user)
    PENDING[m.from_user.id]={"reg":"name"}
    bot.send_message(m.chat.id, "👤 لطفاً نام کوچک خودتان را بفرستید:", reply_markup=kb_back_main())

@bot.message_handler(func=lambda m: PENDING.get(m.from_user.id,{}).get("reg")=="name")
def reg_name(m):
    if not is_pv_msg(m): return
    PENDING[m.from_user.id]["first_name"]=m.text.strip()
    PENDING[m.from_user.id]["reg"]="lname"
    bot.send_message(m.chat.id, "👥 لطفاً نام خانوادگی خودتان را بفرستید:")

@bot.message_handler(func=lambda m: PENDING.get(m.from_user.id,{}).get("reg")=="lname")
def reg_lname(m):
    if not is_pv_msg(m): return
    PENDING[m.from_user.id]["last_name"]=m.text.strip()
    PENDING[m.from_user.id]["reg"]="alias"
    bot.send_message(m.chat.id, "🏷️ لطفاً نام مستعار خودتان را بفرستید:")

@bot.message_handler(func=lambda m: PENDING.get(m.from_user.id,{}).get("reg")=="alias")
def reg_alias(m):
    if not is_pv_msg(m): return
    PENDING[m.from_user.id]["alias"]=m.text.strip()
    PENDING[m.from_user.id]["reg"]="phone_wait"
    bot.send_message(m.chat.id, "📞 لطفاً با دکمه زیر شماره‌تان را بفرستید.", reply_markup=kb_request_phone())

@bot.message_handler(content_types=['contact'])
def reg_phone_contact(m):
    if not is_pv_msg(m): return
    st = PENDING.get(m.from_user.id, {})
    if st.get("reg")!="phone_wait":
        return

    # >>> ADD-ON: اعتبارسنجی اسم مستعار (فقط فارسی و یکتا)
    try:
        alias = (st.get("alias") or "").strip()
        if not alias or not re.fullmatch(r"^[\u0600-\u06FF\s]+$", alias):
            PENDING[m.from_user.id]["reg"] = "alias"
            bot.send_message(m.chat.id, "⚠️ اسم مستعار باید «فقط فارسی» باشد. لطفاً یک اسم مستعار فارسی وارد کنید.")
            return
        con=db(); cur=con.cursor()
        cur.execute("SELECT user_id FROM users WHERE alias=?", (alias,))
        r = cur.fetchone()
        if r and int(r["user_id"]) != m.from_user.id:
            PENDING[m.from_user.id]["reg"] = "alias"
            bot.send_message(m.chat.id, "⚠️ اسم مستعار تکراری است. لطفاً یک اسم مستعار دیگر انتخاب کنید.")
            return
    except Exception as e:
        print("[ALIAS VALIDATION ERR]", e)
    # <<< ADD-ON END

    if not m.contact or (m.contact.user_id != m.from_user.id):
        return bot.send_message(m.chat.id, "⚠️ لطفاً شماره خودتان را با دکمه «📱 ارسال شماره» بفرستید.", reply_markup=kb_request_phone())
    con=db(); cur=con.cursor()
    cur.execute("""UPDATE users SET first_name=?, last_name=?, alias=?, phone=?, tg_username=?
                   WHERE user_id=?""",
                (st["first_name"], st["last_name"], st["alias"], m.contact.phone_number,
                 (m.from_user.username or ""), m.from_user.id))
    con.commit()
    reset_stage(m.from_user.id)
    bot.send_message(m.chat.id, "✅ اطلاعات شما ثبت شد. لطفاً منتظر تایید مدیر باشید.", reply_markup=kb_start())
    send_registration_to_admin(m.from_user.id)

def send_registration_to_admin(user_id:int):
    u = get_user(telebot.types.User(id=user_id, is_bot=False, first_name="", last_name="", username=""))
    if not u: return
    txt=(f"درخواست عضویت جدید 👥\n"
         f"نام: {u['first_name']} {u['last_name']}\n"
         f"نام مستعار: {u['alias']}\n"
         f"آیدی: {u['user_id']}\n"
         f"یوزرنیم: @{u['tg_username'] or '-'}\n"
         f"تلفن: {u['phone']}\n"
         f"زمان: {dt.datetime.utcnow().strftime('%H:%M:%S %d-%m-%Y')}\n")
    kb=InlineKeyboardMarkup()
    kb.row(InlineKeyboardButton("✅ تایید", callback_data=f"reg:approve:{user_id}"),
           InlineKeyboardButton("❌ رد",     callback_data=f"reg:reject:{user_id}"))
    try:
        sent = bot.send_message(ADMIN_REVIEW_CHAT_ID, txt, reply_markup=kb)
        save_reg_msg(user_id, sent.chat.id, sent.message_id)
    except Exception as e:
        print("SEND_REG_TO_ADMIN_ERR:", e)

@bot.callback_query_handler(func=lambda c: c.data.startswith("reg:"))
def reg_admin_cb(c):
    try:
        _, action, uid_str = c.data.split(":"); uid=int(uid_str)
    except:
        return bot.answer_callback_query(c.id, "Invalid")
    if c.from_user.id != OWNER_ID and c.message.chat.id != ADMIN_REVIEW_CHAT_ID:
        return bot.answer_callback_query(c.id, "اجازه ندارید.")
    u = get_user(telebot.types.User(id=uid,is_bot=False,first_name="",last_name="",username=""))
    if not u:
        return bot.answer_callback_query(c.id, "کاربر یافت نشد.")
    if action=="approve":
        con=db(); cur=con.cursor()
        cur.execute("UPDATE users SET approved=1 WHERE user_id=?", (uid,))
        con.commit()
        bot.answer_callback_query(c.id, "تایید شد.")
        edit_reg_msg(uid, "✅ ثبت‌نام تایید شد.", None)
        try:
            bot.send_message(uid, "✅ حساب شما تایید شد. به منوی اصلی خوش آمدید.", reply_markup=kb_main())
        except: pass
    elif action=="reject":
        bot.answer_callback_query(c.id, "رد شد.")
        edit_reg_msg(uid, "❌ ثبت‌نام رد شد.", None)
        try:
            bot.send_message(uid, "❌ ثبت‌نام شما رد شد. لطفاً با ادمین تماس بگیرید.")
        except: pass

@bot.message_handler(commands=['pending'])
def admin_pending(m):
    if m.from_user.id != OWNER_ID:
        return bot.reply_to(m, "فقط ادمین مجاز است.")
    con=db(); cur=con.cursor()
    cur.execute("SELECT * FROM users WHERE approved=0 ORDER BY created_at DESC")
    rows = cur.fetchall()
    if not rows:
        return bot.reply_to(m, "هیچ ثبت‌نام در حال انتظاری وجود ندارد.")
    lines = ["ثبت‌نام‌های در حال انتظار:"]
    for r in rows:
        lines.append(f"آیدی: {r['user_id']} - نام: {r['first_name']} {r['last_name']} - زمان: {r['created_at'][:19]}")
    bot.reply_to(m, "\n".join(lines))

@bot.message_handler(commands=['approve'])
def admin_approve(m):
    if m.from_user.id != OWNER_ID:
        return bot.reply_to(m, "فقط ادمین مجاز است.")
    parts = m.text.split()
    if len(parts) < 2:
        return bot.reply_to(m, "استفاده: /approve <user_id>")
    try:
        uid = int(parts[1])
    except:
        return bot.reply_to(m, "آیدی معتبر نیست.")
    con=db(); cur=con.cursor()
    cur.execute("UPDATE users SET approved=1 WHERE user_id=?", (uid,))
    if cur.rowcount > 0:
        con.commit()
        bot.reply_to(m, f"✅ کاربر {uid} تایید شد.")
        try:
            bot.send_message(uid, "✅ حساب شما تایید شد. به منوی اصلی خوش آمدید.", reply_markup=kb_main())
        except: pass
    else:
        bot.reply_to(m, "کاربر یافت نشد یا قبلاً تایید شده.")

@bot.message_handler(commands=['addmoney'])
def admin_addmoney(m):
    if m.from_user.id != OWNER_ID:
        return bot.reply_to(m, "فقط ادمین مجاز است.")
    parts = m.text.split()
    if len(parts) < 3:
        return bot.reply_to(m, "استفاده: /addmoney <user_id> <amount>")
    try:
        uid = int(parts[1]); amt = float(parts[2])
    except:
        return bot.reply_to(m, "پارامترها معتبر نیستند.")
    add_ledger(uid, "deposit", amt)
    bot.reply_to(m, f"✅ {number_f(amt)} تومان به حساب {uid} اضافه شد.")
    try:
        bot.send_message(uid, f"✅ {number_f(amt)} تومان به موجودی شما اضافه شد (از طرف ادمین).")
    except: pass

@bot.message_handler(commands=['subtractmoney'])
def admin_subtractmoney(m):
    if m.from_user.id != OWNER_ID:
        return bot.reply_to(m, "فقط ادمین مجاز است.")
    parts = m.text.split()
    if len(parts) < 3:
        return bot.reply_to(m, "استفاده: /subtractmoney <user_id> <amount>")
    try:
        uid = int(parts[1]); amt = float(parts[2])
    except:
        return bot.reply_to(m, "پارامترها معتبر نیستند.")
    add_ledger(uid, "adj", -amt)
    bot.reply_to(m, f"✅ {number_f(amt)} تومان از حساب {uid} کم شد.")
    try:
        bot.send_message(uid, f"✅ {number_f(amt)} تومان از موجودی شما کم شد (از طرف ادمین).")
    except: pass

# ========= PROFILE / BALANCE / EARN =========
@bot.message_handler(func=lambda m: m.text=="👤 اطلاعات فردی")
def mh_profile(m):
    if not is_pv_msg(m): return
    u=get_user(m.from_user)
    if not u or not u["approved"]:
        return bot.send_message(m.chat.id, "⛔ ابتدا تایید شوید.", reply_markup=kb_start())
    txt=(f"____________________\n"
         f"شناسه: {u['user_id']}\n\n"
         f"نام و نام خانوادگی: {u['first_name']} {u['last_name']}\n\n"
         f"نام مستعار: {u['alias']}\n\n"
         f"تلفن همراه: {u['phone']}\n\n"
         f"کد تلگرام: {u['user_id']}\n"
         f"نام کاربری تلگرام: @{u['tg_username'] or '-'}\n"
         f"____________________\n.")
    bot.send_message(m.chat.id, txt, reply_markup=kb_back_main())

@bot.message_handler(func=lambda m: m.text=="💰 موجودی مالی")
def mh_balance(m):
    if not is_pv_msg(m): return
    u=get_user(m.from_user)
    if not u or not u["approved"]:
        return bot.send_message(m.chat.id, "⛔ ابتدا تایید شوید.", reply_markup=kb_start())
    uid=m.from_user.id
    bal=user_balance(uid)
    # units calculation
    UNITS_PER_MONEY = 3_000_000
    money_units = int(bal // UNITS_PER_MONEY)
    extra_units = get_extra_units(uid)
    try:
        from __main__ import DAILY_STATE as _DAILY_STATE  # type: ignore
        open_buys = _DAILY_STATE.get(uid,{}).get("open_buy", 0)
        open_sells = sum(q for _, q in _DAILY_STATE.get(uid,{}).get("sells", []))
    except Exception:
        open_buys = 0; open_sells = 0
    total_units = money_units + extra_units
    txt=(f"✨ {u['alias'] or u['first_name'] or 'کاربر'} عزیز\n\n"
         f"💰 موجودی فعلی شما: <b>{number_f(bal)}</b> تومان\n\n"
         f"🏅 تعداد واحد مجاز: <b>{total_units}</b> بسته\n"
         + (f"شما {open_sells} بسته معامله باز فروش امروزی دارید.\n" if open_sells>0 else "شما معامله باز امروزی ندارید.\n")
         + "_________________________\n"
         f"🔵 واحد مجاز خرید: <b>{total_units-open_buys}</b> بسته\n"
         f"🔴 واحد مجاز فروش: <b>{total_units-open_sells}</b> بسته.")
    bot.send_message(m.chat.id, txt, reply_markup=kb_back_main())

@bot.message_handler(func=lambda m: m.text=="💰 کسب درآمد")
def mh_earn(m):
    if not is_pv_msg(m): return
    u=get_user(m.from_user)
    if not u or not u["approved"]:
        return bot.send_message(m.chat.id, "⛔ ابتدا تایید شوید.", reply_markup=kb_start())
    bot.send_message(m.chat.id, "کاربر گرامی لطفاً یکی از گزینه‌های زیر را انتخاب نمایید.\n"
                                "برای درآمد زایی دکمه 💰 دعوت افراد جدید را بزنید", reply_markup=kb_earn())

@bot.message_handler(func=lambda m: m.text=="💰 دعوت افراد جدید")
def mh_invite(m):
    if not is_pv_msg(m): return
    u=get_user(m.from_user)
    if not u or not u["approved"]:
        return bot.send_message(m.chat.id, "⛔ ابتدا تایید شوید.", reply_markup=kb_start())
    link = f"t.me/{bot.get_me().username}?start={m.from_user.id}"
    txt=("🎗️ با معرفی دوستان و همکاران خود به سامانه هوشمند آریانا کسب درآمد کنید.\n"
         "بلافاصله و بصورت خودکار بعد از تسویه معاملات کمیسیون به حساب شما واریز خواهد شد.\n\n"
         "شما می‌توانید لینک زیر را برای کاربران جدید ارسال کنید تا از طرف شما ثبت‌نام کنند:\n\n"
         f"{link}")
    bot.send_message(m.chat.id, txt, reply_markup=kb_back_main())

@bot.message_handler(func=lambda m: m.text=="👥 زیر مجموعه من")
def mh_myteam(m):
    if not is_pv_msg(m): return
    u=get_user(m.from_user)
    if not u or not u["approved"]:
        return bot.send_message(m.chat.id, "⛔ ابتدا تایید شوید.", reply_markup=kb_start())
    con=db(); cur=con.cursor()
    cur.execute("SELECT COUNT(*) c FROM referrals WHERE inviter_id=?", (m.from_user.id,))
    c=cur.fetchone()["c"]
    bot.send_message(m.chat.id, f"👥 زیر مجموعه شما: <b>{c}</b> نفر", reply_markup=kb_back_main())

# ========= Admin command: givevol (اعطای واحد اعتباری) =========
@bot.message_handler(func=lambda m: m.text and (m.text.startswith("/givevol") or m.text.startswith("!givevol")))
def admin_givevol(m):
    if m.from_user.id != OWNER_ID:
        return bot.reply_to(m, "فقط ادمین مجاز است.")
    parts = m.text.split()
    if len(parts) < 3:
        return bot.reply_to(m, "استفاده: /givevol <user_id> <units>")
    try:
        uid = int(parts[1]); units = int(parts[2])
    except:
        return bot.reply_to(m, "پارامترها معتبر نیستند.")
    add_extra_units(uid, units)
    bot.reply_to(m, f"✅ {units} واحد به {uid} اضافه شد.")
    try:
        bot.send_message(uid, f"✅ {units} واحد اعتباری به حساب شما اضافه شد (از طرف ادمین).")
    except: pass

@bot.message_handler(commands=['subtractvol'])
def admin_subtractvol(m):
    if m.from_user.id != OWNER_ID:
        return bot.reply_to(m, "فقط ادمین مجاز است.")
    parts = m.text.split()
    if len(parts) < 3:
        return bot.reply_to(m, "استفاده: /subtractvol <user_id> <units>")
    try:
        uid = int(parts[1]); units = int(parts[2])
    except:
        return bot.reply_to(m, "پارامترها معتبر نیستند.")
    subtract_extra_units(uid, units)
    bot.reply_to(m, f"✅ {units} واحد اعتباری از {uid} کم شد.")
    try:
        bot.send_message(uid, f"✅ {units} واحد اعتباری از حساب شما کم شد (از طرف ادمین).")
    except: pass

@bot.message_handler(commands=['resetvol'])
def admin_resetvol(m):
    if m.from_user.id != OWNER_ID:
        return bot.reply_to(m, "فقط ادمین مجاز است.")
    parts = m.text.split()
    if len(parts) < 2:
        return bot.reply_to(m, "استفاده: /resetvol <user_id>")
    try:
        uid = int(parts[1])
    except:
        return bot.reply_to(m, "پارامترها معتبر نیستند.")
    reset_extra_units(uid)
    bot.reply_to(m, f"✅ حجم اعتباری {uid} صفر شد.")
    try:
        bot.send_message(uid, f"✅ حجم اعتباری شما صفر شد (از طرف ادمین).")
    except: pass

# ========= OTHER BTNS / FALLBACK =========
@bot.message_handler(func=lambda m: True, content_types=['text','photo','document','audio','voice','video'])
def fallback(m):
    if not is_pv_msg(m): return
    u=get_user(m.from_user)
    if u and u["approved"]:
        if m.from_user.id in PENDING:
            return
        bot.send_message(m.chat.id, "👇 یکی از گزینه‌ها را انتخاب کنید.", reply_markup=kb_main())
    else:
        bot.send_message(m.chat.id, WELCOME, reply_markup=kb_start())

def run_telebot_polling():
    print("===== TeleBot (Main PV) starting… =====")
    try:
        me=bot.get_me()
        print("[TeleBot OK] getMe:", {'id':me.id,'username':me.username})
        global ACCOUNTING_BOT_URL
        ACCOUNTING_BOT_URL = f"https://t.me/{me.username}" if me and me.username else ""
    except Exception as e:
        print("TeleBot getMe ERR:", e)
    try:
        bot.delete_webhook(drop_pending_updates=True)
        print("[TeleBot OK] deleteWebhook")
    except Exception as e:
        print("TeleBot deleteWebhook ERR:", e)
    print("===== TeleBot polling… (program running) =====")
    bot.infinity_polling(timeout=60, long_polling_timeout=60, skip_pending=True)

# ======================================
# ===== PTB Assistants (Group RR) ======
# ======================================
import jdatetime
import json
from telegram import Update, ChatMember, ChatMemberAdministrator, ChatMemberOwner, Bot as PTBBot
from telegram.ext import Application, ContextTypes, MessageHandler, filters, CommandHandler
from telegram.request import HTTPXRequest
from telegram.error import TimedOut, NetworkError

EXPIRY_SECONDS = 60
SHARD_COUNT   = len(ASSISTANT_TOKENS)

LINE_VALUE      = 5000
COMM_PER_OPEN   = 30000   # 30k per opened position
COMM_GROUP_ID: int = 0

# units mapping
UNITS_PER_MONEY = 3_000_000

# کال مارجین
CALL_MARGIN_PERCENT = 70  # پیشفرض 70%
CALL_MARGIN_PERCENT_DICT: Dict[int, int] = {}  # برای هر گروه جدا

# فردایی
TOMORROW_ACTIVE: Dict[int, bool] = {}  # برای هر گروه

def make_request() -> HTTPXRequest:
    return HTTPXRequest(
        http_version="1.1",
        connect_timeout=10.0,
        read_timeout=20.0,
        write_timeout=20.0,
        pool_timeout=60.0,
    )

issuer_bot: Optional[PTBBot] = PTBBot(ACCOUNTING_BOT_TOKEN, request=make_request())

BOT_IDS: Set[int] = set()
BOT_MSG_OWNER: Dict[int, Dict[int, int]] = {}
USER_BOT_MSGS: Dict[int, Dict[int, Set[int]]] = {}
LAST_KIND_MSG: Dict[int, Dict[int, Dict[str, int]]] = {}
LAST_MOZENNE: Dict[int, int] = {}
MABNA: Dict[int, int]       = {}
INVOICE_COUNTER: Dict[int, int] = {}
ORDER_BOOK: Dict[int, Dict[Tuple[str, int], List[dict]]] = {}
MSG_META: Dict[int, Dict[int, dict]] = {}
ROTATE_INVOICE = 0
ROTATE_OFFER   = 0
DAILY_STATE: Dict[int, Dict] = {}
USER_NAMES: Dict[int, str]   = {}

PERSIAN_DIGITS_PTB = "۰۱۲۳۴۵۶۷۸۹"; EN_DIGITS_PTB = "0123456789"
P2E = str.maketrans({p: e for p, e in zip(PERSIAN_DIGITS_PTB, EN_DIGITS_PTB)})

def fa2en(s: str) -> str:
    s = (s or "").translate(P2E)
    return s.replace("٬", ",").replace("،", ",")

async def is_admin(update: Update, user_id: int) -> bool:
    chat = update.effective_chat
    try:
        m: ChatMember = await update.get_bot().get_chat_member(chat.id, user_id)
        return isinstance(m, (ChatMemberAdministrator, ChatMemberOwner))
    except Exception:
        return False

def parse_lafz(text: str):
    if not text: return None
    s = fa2en(text)
    s = re.sub(r"[^\dخفق]+", " ", s).strip()
    m = re.search(r"(?:(\d+)\s*)?([خف])\s*([0-9]{1,6})", s)
    if m:
        count = max(1, int(m.group(1) or "1"))
        kind  = "buy" if m.group(2) == "خ" else "sell"
        raw   = int(m.group(3))
        return (kind, count, raw)
    m2 = re.search(r"([0-9]{1,6})\s*([خف])", s)
    if m2:
        raw = int(m2.group(1)); kind = "buy" if m2.group(2) == "خ" else "sell"
        return (kind, 1, raw)
    m3 = re.search(r"([خف])\s*([0-9]{1,6})", s)
    if m3:
        kind = "buy" if m3.group(1) == "خ" else "sell"
        raw = int(m3.group(2))
        return (kind, 1, raw)
    return None

def parse_tomorrow_lafz(text: str, mozenne: int):
    s = fa2en(text).lower()
    patterns = [
        r"(?:(\d+)\s*)?ف\s*ف\s*(\d+)",  # فروش فردایی
        r"(?:(\d+)\s*)?خ\s*ف\s*(\d+)",  # خرید فردایی
        r"ف\s*ف\s*(\d+)",
        r"خ\s*ف\s*(\d+)",
    ]
    for pat in patterns:
        m = re.search(pat, s)
        if m:
            count = int(m.group(1) or 1) if len(m.groups()) > 1 else 1
            raw = int(m.group(2) if len(m.groups()) > 1 else m.group(1))
            kind = "sell_tomorrow" if "ف ف" in s or "فف" in s else "buy_tomorrow"
            price = fold_price(raw, mozenne)
            return (kind, count, price)
    return None

def parse_barakat(text: str) -> Optional[int]:
    s = re.sub(r"\s+", " ", fa2en(text)).strip()
    if not s: return None
    if re.fullmatch(r"(ب|برکت|ل)", s): return None
    m = re.fullmatch(r"(?:ب|ل)?\s*(\d+)", s)
    return int(m.group(1)) if m else None

def extract_number_from_text(text: str, min_digits=3, max_digits=6) -> Optional[int]:
    s = fa2en(text)
    nums = [int(n.replace(",", "")) for n in re.findall(rf"\d[\d,]{{{min_digits-1},{max_digits}}}", s)]
    return nums[-1] if nums else None

async def get_mozenne(update: Update, context: ContextTypes.DEFAULT_TYPE) -> Optional[int]:
    chat = update.effective_chat
    try:
        c = await context.bot.get_chat(chat.id)
        if c.pinned_message and (c.pinned_message.text or c.pinned_message.caption):
            pin_text = c.pinned_message.text or c.pinned_message.caption or ""
            pin = extract_number_from_text(pin_text)
            if pin:
                LAST_MOZENNE[chat.id] = pin
                return pin
    except Exception:
        pass
    return LAST_MOZENNE.get(chat.id) or MABNA.get(chat.id)

def fold_price(raw_price: int, mozenne: Optional[int]) -> int:
    if raw_price < 1000:
        if mozenne is None: return raw_price
        return (mozenne // 1000) * 1000 + raw_price
    if raw_price < 10000:
        if mozenne is None: return raw_price
        return (mozenne // 10000) * 10000 + raw_price
    return raw_price

def fmt_num(n: int) -> str: return f"{n:,}"

def name_of(update: Update) -> str:
    u = update.effective_user
    name = (u.full_name or u.first_name or u.username or "کاربر").strip() if u else "کاربر"
    return html.escape(name)

def now_jalali_strings():
    jd = jdatetime.datetime.now()
    return f"{jd.year:04d}/{jd.month:02d}/{jd.day:02d}", jd.strftime("%H:%M")

def now_jalali_with_seconds():
    jd = jdatetime.datetime.now()
    return f"{jd.year:04d}/{jd.month:02d}/{jd.day:02d}", jd.strftime("%H:%M:%S")

def is_expired(rec: dict) -> bool:
    return (time.time() - rec.get("ts", 0)) > EXPIRY_SECONDS

async def delete_safe(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int, mid: int):
    try:
        await ctx.bot.delete_message(chat_id=chat_id, message_id=mid)
        return
    except Exception:
        pass
    if issuer_bot:
        try: await issuer_bot.delete_message(chat_id=chat_id, message_id=mid)
        except Exception: pass

def offer_text(kind: str, name: str, count: int, price: int) -> str:
    emj = "🔵" if kind=="buy" else "🔴"
    ch  = "خ" if kind=="buy" else "ف"
    return f"{emj} <b>{name} {count} {ch} {fmt_num(price)}</b>"

def tomorrow_offer_text(kind: str, name: str, count: int, price: int) -> str:
    emj = "🔹" if "buy" in kind else "🔸"
    ch  = "خ ف" if "buy" in kind else "ف ف"
    return f"{emj} <b>{name} {count} {ch} {fmt_num(price)}</b>"

def expired_notice_text(offer: dict) -> str:
    emj = "🔵" if offer["kind"]=="buy" else "🔴"
    ch  = "خ" if offer["kind"]=="buy" else "ف"
    return f"{emj} {offer['name']} {offer['orig']} {ch} <b>{fmt_num(offer['price'])}</b>\n\nمنقضی شد⌛️_تایید مجدد♻️"

def remaining_text(kind: str, name: str, orig: int, remain: int, price: int) -> str:
    emj = "🔵" if kind=="buy" else "🔴"
    ch  = "خ" if kind=="buy" else "ف"
    return f"{emj} {name} {orig} {ch} <b>{fmt_num(price)}</b>\n\n🔰مانده: <b>{fmt_num(remain)}</b>\n."

def choose_sender_for_offer(context: ContextTypes.DEFAULT_TYPE):
    global ROTATE_OFFER
    sender = issuer_bot if (ROTATE_OFFER % 2 == 0 and issuer_bot is not None) else context.bot
    ROTATE_OFFER += 1
    return sender

def choose_sender_for_invoice(context: ContextTypes.DEFAULT_TYPE):
    global ROTATE_INVOICE
    sender = issuer_bot if (ROTATE_INVOICE % 2 == 0 and issuer_bot is not None) else context.bot
    ROTATE_INVOICE += 1
    return sender

async def send_invoice(context: ContextTypes.DEFAULT_TYPE, chat_id: int, buyer: str, seller: str, qty: int, price: int, is_tomorrow=False):
    seq = INVOICE_COUNTER.get(chat_id, 0) + 1
    INVOICE_COUNTER[chat_id] = seq
    date_s, time_s = now_jalali_strings()
    mab = MABNA.get(chat_id, 0)
    link = ACCOUNTING_BOT_URL or "#"
    tag = "#فردایی" if is_tomorrow else "#عادی"
    text = (
        f"🔵 خریدار: {buyer}\n"
        f"🔴 فروشنده : {seller}\n"
        f"✅تعداد: {fmt_num(qty)}  بسته قیمت: <b>{fmt_num(price)}</b> ✅\n"
        f"⏱ ساعت: {date_s} {time_s}\n"
        f"🔖 شماره حواله: {seq} {tag}\n"
        f"⚖️ مبنا: <b><a href=\"{link}\">{fmt_num(mab)}</a></b>\n"
        f"<b><a href=\"{link}\">ربات حسابداری</a></b>"
    )
    chosen = choose_sender_for_invoice(context)
    for attempt in range(3):
        try:
            await chosen.send_message(chat_id=chat_id, text=text, parse_mode="HTML")
            break
        except (TimedOut, NetworkError) as e:
            if attempt == 2: print("[INVOICE SEND FAILED]", e); raise
            await asyncio.sleep(0.8 * (attempt + 1))
    return INVOICE_COUNTER[chat_id]

def today_key() -> str:
    jd = jdatetime.datetime.now()
    return f"{jd.year:04d}/{jd.month:02d}/{jd.day:02d}"

def tomorrow_key() -> str:
    jd = jdatetime.datetime.now() + dt.timedelta(days=1)
    return f"{jd.year:04d}/{jd.month:02d}/{jd.day:02d}"

def ensure_day(user_id: int):
    d = today_key()
    st = DAILY_STATE.get(user_id)
    if (st is None) or (st.get("day") != d):
        DAILY_STATE[user_id] = {
            "day": d,
            "buys": [], "sells": [],
            "realized_pnl": 0,
            "commission": 0,
            "commission_open": 0,
            "commission_open_applied": False,
            "open_buy": 0,
            "sum_buy_px_qty": 0,
            "sum_buy_qty": 0
        }
        save_daily_state(user_id)

def avg_buy_today(user_id: int) -> int:
    ensure_day(user_id)
    st = DAILY_STATE[user_id]
    if st["sum_buy_qty"] == 0: return 0
    return round(st["sum_buy_px_qty"] / st["sum_buy_qty"])

def fifo_match(user_id: int, side: str, qty: int, price: int, is_tomorrow=False) -> int:
    ensure_day(user_id)
    st = DAILY_STATE[user_id]
    pnl = 0; remain = qty
    if is_tomorrow:
        # ذخیره در جدول فردایی
        con=db(); cur=con.cursor()
        cur.execute("INSERT INTO tomorrow_trades(user_id, side, qty, price, ts) VALUES(?,?,?,?,?)",
                    (user_id, side, qty, price, dt.datetime.utcnow().isoformat()))
        con.commit()
        return 0
    if side == "buy":
        sells = st["sells"]; i = 0
        while remain > 0 and i < len(sells):
            sp, sq = sells[i]
            take = min(remain, sq)
            pnl += (sp - price) * LINE_VALUE * take
            sq -= take; remain -= take
            if sq == 0: sells.pop(i)
            else: sells[i][1] = sq; i += 1
        if remain > 0:
            st["buys"].append([price, remain])
            st["open_buy"]       += remain
            st["sum_buy_px_qty"] += price * remain
            st["sum_buy_qty"]    += remain
            add_ledger(user_id, "commission", COMM_PER_OPEN)
            st["commission_open"] += COMM_PER_OPEN
    else:
        buys = st["buys"]; i = 0
        while remain > 0 and i < len(buys):
            bp, bq = buys[i]
            take = min(remain, bq)
            pnl += (price - bp) * LINE_VALUE * take
            bq -= take; remain -= take
            st["open_buy"]       -= take
            st["sum_buy_px_qty"] -= bp * take
            st["sum_buy_qty"]    -= take
            if bq == 0: buys.pop(i)
            else: buys[i][1] = bq; i += 1
        if remain > 0:
            st["sells"].append([price, remain])
            add_ledger(user_id, "commission", COMM_PER_OPEN)
            st["commission_open"] += COMM_PER_OPEN
    st["realized_pnl"] += pnl
    save_daily_state(user_id)
    return pnl

def balance_today(user_id: int) -> int:
    ensure_day(user_id)
    st = DAILY_STATE[user_id]
    return st["realized_pnl"] - st["commission_open"]

def personal_report_text(kind: str, name: str, qty: int, price: int, seq: int,
                         open_cnt: int, avg_buy: int,
                         pnl_this: int, balance_val: int, is_tomorrow=False) -> str:
    date_s, time_s = now_jalali_with_seconds()
    tag = "#فردایی" if is_tomorrow else "#عادی"
    if kind == "buy":
        head = f"مقدار خرید: 🔵 <b>{fmt_num(qty)}</b> بسته به قیمت <b>{fmt_num(price)}</b>"
        open_line = f"⭕️ شما {fmt_num(open_cnt)} بسته معامله باز <b>خرید</b> {'فردایی' if is_tomorrow else 'امروزی'} دارید."
    else:
        head = f"مقدار فروش: 🔴 <b>{fmt_num(qty)}</b> بسته به قیمت <b>{fmt_num(price)}</b>"
        open_line = f"⭕️ شما {fmt_num(open_cnt)} بسته معامله باز <b>فروش</b> {'فردایی' if is_tomorrow else 'امروزی'} دارید."
    pnl_line = (f"✨ سود شما :  <b>{fmt_num(pnl_this)}</b> 😁"
                if pnl_this >= 0 else
                f"❗️ زیان شما :  <b>{fmt_num(abs(pnl_this))}</b> 😔")
    balance_sign = "" if balance_val >= 0 else "-"
    balance_abs  = fmt_num(abs(balance_val))
    return (
        f"👤 معامله گر گرامی «<b>{name}</b>»\n"
        f"\n{head}\n\n"
        f"🔖 شماره حواله : {seq} {tag}\n⏱ زمان : {date_s} {time_s}\n\n"
        f"{pnl_line}\n\n"
        f"{open_line}\n\n"
        f"⭕️ میانگین  خرید: {fmt_num(avg_buy)}\n\n"
        f"💰 مانده حساب شما : <b>{balance_sign}{balance_abs}</b>"
    )

async def send_personal_reports(buyer_id: int, buyer_name: str,
                                seller_id: int, seller_name: str,
                                qty: int, price: int, seq: int, is_tomorrow=False):
    if issuer_bot is None: return
    pnl_buyer = fifo_match(buyer_id, "buy", qty, price, is_tomorrow)
    ensure_day(buyer_id)
    USER_NAMES[buyer_id] = buyer_name
    ob_buyer   = DAILY_STATE[buyer_id]["open_buy"]
    av_buyer   = avg_buy_today(buyer_id)
    bal_buyer  = balance_today(buyer_id)
    txt_buy  = personal_report_text("buy",  buyer_name,  qty, price, seq,
                                    ob_buyer, av_buyer,
                                    pnl_buyer, bal_buyer, is_tomorrow)

    pnl_seller = fifo_match(seller_id, "sell", qty, price, is_tomorrow)
    ensure_day(seller_id)
    USER_NAMES[seller_id] = seller_name
    open_sell_cnt = sum(q for _, q in DAILY_STATE[seller_id]["sells"])
    av_seller = avg_buy_today(seller_id)
    bal_seller = balance_today(seller_id)
    txt_sell = personal_report_text("sell", seller_name, qty, price, seq,
                                    open_sell_cnt, av_seller,
                                    pnl_seller, bal_seller, is_tomorrow)

    try:    await issuer_bot.send_message(chat_id=buyer_id,  text=txt_buy,  parse_mode="HTML")
    except Exception: pass
    try:    await issuer_bot.send_message(chat_id=seller_id, text=txt_sell, parse_mode="HTML")
    except Exception: pass

def register_offer(chat_id: int, rec: dict):
    mid = rec["mid"]
    BOT_MSG_OWNER.setdefault(chat_id, {})[mid] = rec["user_id"]
    USER_BOT_MSGS.setdefault(chat_id, {}).setdefault(rec["user_id"], set()).add(mid)
    MSG_META.setdefault(chat_id, {})[mid] = {"type":"offer", **rec}
    ORDER_BOOK.setdefault(chat_id, {}).setdefault((rec["kind"], rec["price"]), []).append(rec)

def register_expired(chat_id: int, mid: int, offer: dict, attempt_user_id: int, attempt_qty: int, attempt_user_name: str):
    MSG_META.setdefault(chat_id, {})[mid] = {
        "type":"expired",
        "offer": offer,
        "attempt_user_id": attempt_user_id,
        "attempt_qty": attempt_qty,
        "attempt_user_name": attempt_user_name,
    }

def unregister_any(chat_id: int, mid: int):
    owner_map = BOT_MSG_OWNER.get(chat_id, {})
    owner = owner_map.pop(mid, None)
    if owner is not None:
        USER_BOT_MSGS.get(chat_id, {}).get(owner, set()).discard(mid)
    meta = MSG_META.get(chat_id, {}).pop(mid, None)
    if meta and meta.get("type") == "offer":
        rec = meta
        # حذف از OrderBook
        arr = ORDER_BOOK.get(chat_id, {}).get((rec["kind"], rec["price"]), [])
        for i, r in enumerate(list(arr)):
            if r.get("mid") == rec["mid"]:
                arr.pop(i)
        if arr == []:
            ORDER_BOOK.get(chat_id, {}).pop((rec["kind"], rec["price"]), None)
    if owner is not None:
        kinds = LAST_KIND_MSG.get(chat_id, {}).get(owner, {})
        for k, m in list(kinds.items()):
            if m == mid:
                kinds.pop(k, None)

async def post_offer(update: Update, context: ContextTypes.DEFAULT_TYPE, kind: str, count: int, price: int, is_tomorrow: bool=False):
    chat_id = update.effective_chat.id
    user_id = update.effective_user.id
    # نمایش نام — ترجیح: اسم مستعار ذخیره‌شده
    urow = get_user(telebot.types.User(id=user_id, is_bot=False, first_name="", last_name="", username=""))
    name = html.escape((urow["alias"] or "کاربر") if urow else "کاربر")

    last_map = LAST_KIND_MSG.setdefault(chat_id, {}).setdefault(user_id, {})
    old = last_map.get(kind)
    if old:
        await delete_safe(context, chat_id, old)
        unregister_any(chat_id, old)

    sender_bot = choose_sender_for_offer(context)
    txt = tomorrow_offer_text(kind, name, count, price) if is_tomorrow else offer_text(kind, name, count, price)
    sent = await sender_bot.send_message(chat_id=chat_id, text=txt, parse_mode="HTML")

    rec = {
        "mid": sent.message_id, "user_id": user_id, "count": count, "orig": count,
        "name": name, "price": price, "kind": kind, "ts": time.time()
    }
    register_offer(chat_id, rec)
    last_map[kind] = sent.message_id

    # تلا‌ش برای مچ خودکار همان قیمت
    await try_auto_match(context, chat_id, price)

async def post_remaining_offer(context: ContextTypes.DEFAULT_TYPE, chat_id: int, kind: str,
                               user_id: int, name: str, price: int, orig: int, remain: int):
    sender_bot = choose_sender_for_offer(context)
    txt = remaining_text(kind, name, orig, remain, price)
    sent = await sender_bot.send_message(chat_id=chat_id, text=txt, parse_mode="HTML")
    rec = {"mid": sent.message_id, "user_id": user_id, "count": remain, "orig": orig,
           "name": name, "price": price, "kind": kind, "ts": time.time()}
    register_offer(chat_id, rec)
    LAST_KIND_MSG.setdefault(chat_id, {}).setdefault(user_id, {})[kind] = sent.message_id

async def _try_match_pair(context: ContextTypes.DEFAULT_TYPE, chat_id: int, price: int,
                          buy_key: Tuple[str, int], sell_key: Tuple[str, int], is_tomorrow: bool):
    ob = ORDER_BOOK.setdefault(chat_id, {})
    buys  = ob.get(buy_key, [])
    sells = ob.get(sell_key, [])
    if not buys or not sells:
        return
    buys[:]  = [b for b in buys  if not is_expired(b) and b["count"] > 0]
    sells[:] = [s for s in sells if not is_expired(s) and s["count"] > 0]
    if not buys or not sells:
        return

    while True:
        buys[:]  = [b for b in buys  if b["count"] > 0]
        sells[:] = [s for s in sells if s["count"] > 0]
        if not buys or not sells:
            break

        pair = None
        for b in buys:
            for s in sells:
                if b["user_id"] != s["user_id"]:
                    pair = (b, s)
                    break
            if pair:
                break
        if not pair:
            break

        b, s = pair
        qty = min(b["count"], s["count"])

        await delete_safe(context, chat_id, b["mid"])
        await delete_safe(context, chat_id, s["mid"])
        unregister_any(chat_id, b["mid"])
        unregister_any(chat_id, s["mid"])

        if b["count"] > qty:
            await post_remaining_offer(context, chat_id, b["kind"], b["user_id"], b["name"],
                                       b["price"], b.get("orig", b["count"]), b["count"] - qty)
        if s["count"] > qty:
            await post_remaining_offer(context, chat_id, s["kind"], s["user_id"], s["name"],
                                       s["price"], s.get("orig", s["count"]), s["count"] - qty)

        seq = await send_invoice(context, chat_id, b["name"], s["name"], qty, price, is_tomorrow)
        await send_personal_reports(b["user_id"], b["name"], s["user_id"], s["name"], qty, price, seq, is_tomorrow)

async def try_auto_match(context: ContextTypes.DEFAULT_TYPE, chat_id: int, price: int):
    # مچ عادی
    await _try_match_pair(context, chat_id, price, ("buy", price), ("sell", price), False)
    # مچ فردایی
    await _try_match_pair(context, chat_id, price, ("buy_tomorrow", price), ("sell_tomorrow", price), True)

# ====== (اصلاح‌شده برای تومان) دستور /settle ======
async def cmd_settle(update: Update, context: ContextTypes.DEFAULT_TYPE):
    print(f"[DEBUG] Command /settle received from user ID: {update.effective_user.id}")

    # چک ادمین
    is_adm = False
    try:
        member = await context.bot.get_chat_member(update.effective_chat.id, update.effective_user.id)
        is_adm = isinstance(member, (ChatMemberAdministrator, ChatMemberOwner))
    except Exception as e:
        print(f"[DEBUG] get_chat_member failed: {e}")

    if not (is_adm or update.effective_user.id == OWNER_ID):
        await update.message.reply_text("فقط ادمین مجاز است.")
        print("[DEBUG] User not admin or owner.")
        return

    if len(context.args) < 1:
        await update.message.reply_text("استفاده: /settle <price>")
        print("[DEBUG] No price provided.")
        return

    try:
        settle_price = int(context.args[0])
    except ValueError:
        await update.message.reply_text("قیمت معتبر نیست.")
        print("[DEBUG] Invalid price format.")
        return

    print(f"[DEBUG] Starting settlement with price: {settle_price}")

    jd = jdatetime.datetime.now()
    date_s = f"{jd.year:04d}/{jd.month:02d}/{jd.day:02d}"
    time_s = jd.strftime("%H:%M:%S")

    group_text = (
        f"🔔کاربران محترم\n\n"
        f"⏳تسویه توسط سامانه با موفقیت انجام شد.\n"
        f"🗓تاریخ تسویه: {date_s} {time_s}\n"
        f"⚜️مظنه تسویه: {fmt_num(settle_price)}\n"
        f"سلامت و پرسود باشید.🌻"
    )
    try:
        sent = await context.bot.send_message(chat_id=update.effective_chat.id, text=group_text, parse_mode="HTML")
        save_settlement(settle_price, date_s + " " + time_s, sent.message_id, update.effective_chat.id)
        print("[DEBUG] Group settlement message sent successfully.")
    except Exception as e:
        print(f"[DEBUG] Error sending group settlement message: {e}")
        await update.message.reply_text("❌ خطا در ارسال پیام گروهی. لطفاً دسترسی‌های ربات را بررسی کنید.")

    if not DAILY_STATE and not _has_any_tomorrow_trades():
        print("[DEBUG] No DAILY_STATE and no tomorrow_trades, nothing to settle.")
        await update.message.reply_text("⚠️ هیچ داده‌ای برای تسویه وجود ندارد.")
        return

    admin_report = ["📊 گزارش تسویه روزانه:"]
    total_pnl_all = 0

    for uid, st in list(DAILY_STATE.items()):
        if st.get("day") != today_key():
            print(f"[DEBUG] Skipping user {uid} due to outdated day: {st.get('day')} vs {today_key()}")
            continue

        user = get_user(telebot.types.User(id=uid, is_bot=False, first_name="", last_name="", username=""))
        if not user:
            print(f"[DEBUG] User {uid} not found in database.")
            continue
        alias = user["alias"] or "کاربر"

        unrealized = 0
        for bp, q in st["buys"]:
            unrealized += (settle_price - bp) * q * LINE_VALUE
        for sp, q in st["sells"]:
            unrealized += (sp - settle_price) * q * LINE_VALUE

        total_pnl = st["realized_pnl"] + unrealized
        balance = user_balance(uid) + unrealized

        admin_report.append(
            f"👤 {alias} (ID: {uid}): {'سود' if total_pnl >= 0 else 'زیان'} {fmt_num(abs(total_pnl))} تومان"
        )
        total_pnl_all += total_pnl

        user_text = (
            f"🔰 {alias} عزیز\n"
            f"_________________________\n"
            f"⚜️ شما در تسویه عادی روز {jd.strftime('%A')}\n\n"
            f"🗓 مورخ {date_s} {time_s}\n\n"
            f"🖥با نرخ تسویه {fmt_num(settle_price)}\n\n"
            f"مبلغ {fmt_num(abs(total_pnl))} تومان {'سود' if total_pnl >= 0 else 'زیان'} کردید. {'😊' if total_pnl >= 0 else ''}\n"
            f"_________________________\n"
            f"💰صورتحساب نهایی شما:\n {fmt_num(balance)} تومان\n\n"
            f"{'از سودمندی شما خرسندیم 🤩' if total_pnl >= 0 else 'امیدواریم در معاملات آتی جبران شود🙏'}\n"
            f"امیدواریم همیشه پر سود و پربرکت باشید🌹"
        )
        for attempt in range(3):
            try:
                if issuer_bot:
                    await issuer_bot.send_message(uid, user_text, parse_mode="HTML")
                else:
                    await context.bot.send_message(uid, user_text, parse_mode="HTML")
                print(f"[DEBUG] User settlement message sent to: {uid}")
                break
            except Exception as e:
                print(f"[SETTLE USER MSG ERR] User {uid}, attempt {attempt + 1}: {e}")
                if attempt < 2:
                    await asyncio.sleep(1)

        add_ledger(uid, "adj", unrealized)
        print(f"[DEBUG] Ledger updated for user {uid} with adjustment: {unrealized}")

        # ریست معاملات امروزی
        DAILY_STATE[uid] = {
            "day": today_key(),
            "buys": [], "sells": [],
            "realized_pnl": 0,
            "commission": 0,
            "commission_open": 0,
            "commission_open_applied": False,
            "open_buy": 0,
            "sum_buy_px_qty": 0,
            "sum_buy_qty": 0
        }
        save_daily_state(uid)
        print(f"[DEBUG] DAILY_STATE reset for user {uid}")

    # تبدیل معاملات فردایی ذخیره‌شده به «امروزی» برای روز جدید
    _roll_tomorrow_into_today()

    admin_report.append(f"\n💵 جمع کل سود/زیان: {'سود' if total_pnl_all >= 0 else 'زیان'} {fmt_num(abs(total_pnl_all))} تومان")
    for attempt in range(3):
        try:
            if issuer_bot:
                await issuer_bot.send_message(OWNER_ID, "\n".join(admin_report), parse_mode="HTML")
            else:
                await context.bot.send_message(OWNER_ID, "\n".join(admin_report), parse_mode="HTML")
            print("[DEBUG] Admin settlement report sent.")
            break
        except Exception as e:
            print(f"[SETTLE ADMIN REPORT ERR] Attempt {attempt + 1}: {e}")
            if attempt < 2:
                await asyncio.sleep(1)

    await update.message.reply_text("✅ تسویه روزانه انجام شد.")
    print(f"[DEBUG] Settlement completed with price {settle_price} for group {update.effective_chat.id}")

def save_settlement(price: int, date: str, msg_id: int, chat_id: int):
    con=db(); cur=con.cursor()
    cur.execute("INSERT INTO settlements(settle_price, settle_date, settle_message_id, group_chat_id) VALUES(?,?,?,?)",
                (price, date, msg_id, chat_id))
    con.commit()

def get_last_settlement(chat_id: int):
    con=db(); cur=con.cursor()
    cur.execute("SELECT * FROM settlements WHERE group_chat_id=? ORDER BY id DESC LIMIT 1", (chat_id,))
    return cur.fetchone()

async def cancel_settlement(update: Update, context: ContextTypes.DEFAULT_TYPE, settle_id: int):
    # برگرداندن سود/زیان و معاملات
    for uid in list(DAILY_STATE.keys()):
        # برگرداندن adj آخر از ledger
        con=db(); cur=con.cursor()
        cur.execute("SELECT id, amount FROM ledger WHERE user_id=? AND kind='adj' ORDER BY id DESC LIMIT 1", (uid,))
        r = cur.fetchone()
        if r:
            add_ledger(uid, "adj", -r["amount"])
            cur.execute("DELETE FROM ledger WHERE id=?", (r["id"],))
            con.commit()
        # ریست DAILY_STATE به حالت قبل (از DB لود کن)
        load_daily_state(uid)
    # آپدیت وضعیت تسویه به canceled
    con=db(); cur=con.cursor()
    cur.execute("UPDATE settlements SET status='canceled' WHERE id=?", (settle_id,))
    con.commit()
    # ویرایش پیام گروهی
    settle = get_last_settlement(update.effective_chat.id)
    try:
        await context.bot.edit_message_text(chat_id=update.effective_chat.id, message_id=settle["settle_message_id"], text="کنسل شد\n" + settle["settle_date"])
    except: pass

async def modify_settlement(update: Update, context: ContextTypes.DEFAULT_TYPE, settle_id: int, new_price: int):
    # اول کنسل کن، بعد دوباره تسویه با قیمت جدید
    await cancel_settlement(update, context, settle_id)
    context.args = [str(new_price)]
    await cmd_settle(update, context)

def save_daily_state(uid: int):
    con=db(); cur=con.cursor()
    state_json = json.dumps(DAILY_STATE.get(uid, {}))
    cur.execute("REPLACE INTO daily_states(user_id, state_data) VALUES(?,?)", (uid, state_json))
    con.commit()

def load_daily_state(uid: int):
    con=db(); cur=con.cursor()
    cur.execute("SELECT state_data FROM daily_states WHERE user_id=?", (uid,))
    r = cur.fetchone()
    if r:
        DAILY_STATE[uid] = json.loads(r["state_data"])

def load_all_daily_states():
    con=db(); cur=con.cursor()
    cur.execute("SELECT user_id, state_data FROM daily_states")
    rows = cur.fetchall()
    for r in rows:
        DAILY_STATE[r["user_id"]] = json.loads(r["state_data"])

def _has_any_tomorrow_trades() -> bool:
    con=db(); cur=con.cursor()
    cur.execute("SELECT COUNT(*) c FROM tomorrow_trades")
    c = cur.fetchone()["c"]
    return c > 0

def _roll_tomorrow_into_today():
    con=db(); cur=con.cursor()
    cur.execute("SELECT * FROM tomorrow_trades")
    rows = cur.fetchall()
    for r in rows:
        uid = r["user_id"]
        ensure_day(uid)
        st = DAILY_STATE[uid]
        if r["side"] == "buy_tomorrow" or r["side"] == "buy":
            st["buys"].append([r["price"], r["qty"]])
            st["open_buy"] += r["qty"]
            st["sum_buy_px_qty"] += r["price"] * r["qty"]
            st["sum_buy_qty"] += r["qty"]
        else:
            st["sells"].append([r["price"], r["qty"]])
        save_daily_state(uid)
    cur.execute("DELETE FROM tomorrow_trades")
    con.commit()

async def check_call_margin(update: Update, context: ContextTypes.DEFAULT_TYPE, chat_id: int, mozenne: int):
    percent = CALL_MARGIN_PERCENT_DICT.get(chat_id, CALL_MARGIN_PERCENT)
    warnings = []
    for uid, st in DAILY_STATE.items():
        bal = user_balance(uid)  # فقط پول واقعی، نه اعتباری
        unrealized = 0
        for bp, q in st["buys"]:
            unrealized += (mozenne - bp) * q * LINE_VALUE
        for sp, q in st["sells"]:
            unrealized += (sp - mozenne) * q * LINE_VALUE
        if unrealized < 0 and abs(unrealized) >= (percent / 100) * bal:
            # کال مارجین: لفظ بنداز
            name = USER_NAMES.get(uid, "کاربر")
            if st["buys"]:
                qty = sum(q for _, q in st["buys"])
                await context.bot.send_message(chat_id=chat_id, text=f"📣🔵دادش {qty} خ {mozenne}")
            if st["sells"]:
                qty = sum(q for _, q in st["sells"])
                await context.bot.send_message(chat_id=chat_id, text=f"📣🔴دادش {qty} ف {mozenne}")
            # ریست معاملات کاربر
            st["buys"] = []; st["sells"] = []; st["open_buy"] = 0; st["sum_buy_px_qty"] = 0; st["sum_buy_qty"] = 0
            save_daily_state(uid)
        elif unrealized < 0 and abs(unrealized) >= (percent / 100 * 0.9) * bal:
            warnings.append(f"کاربر {uid} نزدیک کال مارجین: اگر مظنه {mozenne + 10} بشه کال می‌شه.")
    if warnings:
        await context.bot.send_message(chat_id=OWNER_ID, text="\n".join(warnings))

def make_handler(shard_id: int, shard_count: int):
    def is_my_shard(chat_id: int, msg_id: int) -> bool:
        return ((chat_id ^ msg_id) % shard_count) == shard_id

    async def cmd_setcom(update: Update, context: ContextTypes.DEFAULT_TYPE):
        global COMM_GROUP_ID
        if not await is_admin(update, update.effective_user.id): return
        COMM_GROUP_ID = update.effective_chat.id
        await update.effective_message.reply_text("✅ گروه کمیسیون ثبت شد.")

    async def cmd_comsum(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await is_admin(update, update.effective_user.id): return
        if update.effective_chat.id != COMM_GROUP_ID or COMM_GROUP_ID == 0: return
        rows = []
        total = 0
        today = today_key()
        for uid, st in DAILY_STATE.items():
            if st.get("day") != today: continue
            v = st.get("commission_open", 0)
            if v > 0:
                name = USER_NAMES.get(uid, f"User {uid}")
                rows.append((name, v)); total += v
        if not rows:
            await update.effective_message.reply_text("امروز هنوز کمیسیونی ثبت نشده.")
            return
        rows.sort(key=lambda x: -x[1])
        lines = [f"📊 <b>کمیسیون‌های امروز</b>"]
        for name, v in rows:
            lines.append(f"• {html.escape(name)}: <b>{fmt_num(v)}</b>")
        lines.append("\n— — —")
        lines.append(f"🧮 جمع امروز: <b>{fmt_num(total)}</b>")
        await update.effective_message.reply_text("\n".join(lines), parse_mode="HTML")

    async def cmd_start_tomorrow(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await is_admin(update, update.effective_user.id): return
        chat_id = update.effective_chat.id
        TOMORROW_ACTIVE[chat_id] = True
        await update.message.reply_text("✅ لفظ فردایی فعال شد.")

    async def cmd_end_tomorrow(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await is_admin(update, update.effective_user.id): return
        chat_id = update.effective_chat.id
        TOMORROW_ACTIVE[chat_id] = False
        await update.message.reply_text("✅ لفظ فردایی غیرفعال شد.")

    async def cmd_set_call_percent(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await is_admin(update, update.effective_user.id): return
        if len(context.args) < 1:
            await update.message.reply_text("استفاده: /setcallpercent <percent>")
            return
        try:
            percent = int(context.args[0])
            chat_id = update.effective_chat.id
            CALL_MARGIN_PERCENT_DICT[chat_id] = percent
            await update.message.reply_text(f"✅ درصد کال مارجین به {percent}% تنظیم شد.")
        except:
            await update.message.reply_text("درصد معتبر نیست.")

    async def handle_all(update: Update, context: ContextTypes.DEFAULT_TYPE):
        msg   = update.effective_message
        chat  = update.effective_chat
        user  = update.effective_user
        if not (msg and chat and user): return
        if not is_my_shard(chat.id, msg.message_id): return

        chat_id = chat.id
        text = (msg.text or msg.caption or "").strip()

        # کامندها را به CommandHandler بسپار
        if text.startswith("/"):
            return

        if text in ("/setcom", "setcom"):  return await cmd_setcom(update, context)
        if text in ("/comsum", "کمیسیون امروز"): return await cmd_comsum(update, context)
        if text == "شروع فردایی": return await cmd_start_tomorrow(update, context)
        if text == "ختم فردایی": return await cmd_end_tomorrow(update, context)

        # چک برای "تسویه <نرخ>"
        s = fa2en(text).strip()
        m = re.match(r"تسویه\s*(\d+)", s, re.IGNORECASE)
        if m and await is_admin(update, user.id):
            try:
                settle_price = int(m.group(1))
                context.args = [str(settle_price)]
                await cmd_settle(update, context)
                try: await msg.delete()
                except Exception: pass
                return
            except Exception as e:
                print(f"[DEBUG] Error in text-based settle: {e}")
                await msg.reply_text("❌ خطا در پردازش تسویه. لطفاً از /settle <price> استفاده کنید.")

        # حذف لفظ‌های قدیمی با «ن»
        if text and fa2en(text).strip() == "ن":
            try: await msg.delete()
            except Exception: pass
            if msg.reply_to_message and msg.reply_to_message.from_user and msg.reply_to_message.from_user.is_bot and (msg.reply_to_message.from_user.id in BOT_IDS):
                bot_mid = msg.reply_to_message.message_id
                if BOT_MSG_OWNER.get(chat_id, {}).get(bot_mid) == user.id:
                    await delete_safe(context, chat_id, bot_mid); unregister_any(chat_id, bot_mid)
            else:
                for mid in list(USER_BOT_MSGS.get(chat_id, {}).get(user.id, set())):
                    await delete_safe(context, chat_id, mid); unregister_any(chat_id, mid)
            return

        # ست کردن مبنا
        s_admin = fa2en(text)
        m_mab = re.fullmatch(r"\s*مب\s*([0-9]{3,6})\s*", s_admin)
        if m_mab and await is_admin(update, user.id):
            MABNA[chat_id] = int(m_mab.group(1))
            try: await msg.delete()
            except Exception: pass
            return

        # چک کنسل یا اصلاح تسویه
        if msg.reply_to_message and "تسویه" in (msg.reply_to_message.text or ""):
            if await is_admin(update, user.id):
                settle = get_last_settlement(chat_id)
                if settle and settle["settle_message_id"] == msg.reply_to_message.message_id:
                    if text == "کنسل":
                        await cancel_settlement(update, context, settle["id"])
                        await msg.reply_text("✅ تسویه کنسل شد.")
                        try: await msg.delete()
                        except: pass
                        return
                    m_mod = re.match(r"اصلاح به (\d+)", text)
                    if m_mod:
                        new_price = int(m_mod.group(1))
                        await modify_settlement(update, context, settle["id"], new_price)
                        await msg.reply_text(f"✅ تسویه به {new_price} اصلاح شد.")
                        try: await msg.delete()
                        except: pass
                        return

        # برکت/ب پذیرش روی پیام بات
        if msg.reply_to_message and msg.reply_to_message.from_user and msg.reply_to_message.from_user.is_bot and (msg.reply_to_message.from_user.id in BOT_IDS):
            want = parse_barakat(text)
            if (want is not None) or re.fullmatch(r"(ب|برکت|ل)", fa2en(text) or ""):
                target_mid = msg.reply_to_message.message_id
                meta = MSG_META.get(chat_id, {}).get(target_mid)

                if meta and meta.get("type") == "expired":
                    offer = meta["offer"]
                    owner_id = offer["user_id"]
                    attempt_user = meta["attempt_user_id"]
                    attempt_qty  = meta["attempt_qty"]
                    attempt_user_name = meta.get("attempt_user_name", "کاربر")
                    if user.id != owner_id:
                        try: await msg.delete()
                        except Exception: pass
                        return
                    qty = attempt_qty if re.fullmatch(r"(ب|برکت|ل)", fa2en(text) or "") else max(1, int(want or attempt_qty))
                    qty = min(qty, offer["count"])
                    try: await msg.delete()
                    except Exception: pass
                    await delete_safe(context, chat_id, target_mid); unregister_any(chat_id, target_mid)
                    remain = offer["count"] - qty
                    if remain > 0:
                        await post_remaining_offer(context, chat_id, offer["kind"], owner_id, offer["name"], offer["price"], offer.get("orig", offer["count"]), remain)

                    buyer_name  = attempt_user_name if "sell" in offer["kind"] else offer["name"]
                    seller_name = offer["name"] if "sell" in offer["kind"] else attempt_user_name
                    seq = await send_invoice(context, chat_id, buyer_name, seller_name, qty, offer["price"], "tomorrow" in offer["kind"])
                    buyer_id  = attempt_user if "sell" in offer["kind"] else owner_id
                    seller_id = owner_id     if "sell" in offer["kind"] else attempt_user
                    await send_personal_reports(buyer_id, buyer_name, seller_id, seller_name, qty, offer["price"], seq, "tomorrow" in offer["kind"])
                    return

                if meta and meta.get("type") == "offer":
                    rec = meta
                    owner_id = rec["user_id"]
                    if user.id == owner_id:
                        try: await msg.delete()
                        except Exception: pass
                        return
                    if is_expired(rec):
                        try: await msg.delete()
                        except Exception: pass
                        await delete_safe(context, chat_id, rec["mid"]); unregister_any(chat_id, rec["mid"])
                        exp = await context.bot.send_message(chat_id=chat_id, text=expired_notice_text(rec), parse_mode="HTML")
                        qty_req = rec["count"] if re.fullmatch(r"(ب|برکت|ل)", fa2en(text) or "") else max(1, int(want or 1))
                        register_expired(chat_id, exp.message_id, rec, user.id, min(qty_req, rec["count"]), html.escape(get_user(telebot.types.User(id=user.id, is_bot=False, first_name="", last_name="", username=""))["alias"] or "کاربر"))
                        return
                    qty = rec["count"] if re.fullmatch(r"(ب|برکت|ل)", fa2en(text) or "") else min(rec["count"], max(1, int(want or rec["count"])))

                    buyer_name  = html.escape((get_user(telebot.types.User(id=user.id, is_bot=False, first_name="", last_name="", username=""))["alias"] or "کاربر")) if "sell" in rec["kind"] else rec["name"]
                    seller_name = rec["name"] if "sell" in rec["kind"] else html.escape((get_user(telebot.types.User(id=user.id, is_bot=False, first_name="", last_name="", username=""))["alias"] or "کاربر"))

                    buyer_id  = user.id if "sell" in rec["kind"] else owner_id
                    seller_id = owner_id if "sell" in rec["kind"] else user.id
                    is_tomorrow = "tomorrow" in rec["kind"]
                    try: await msg.delete()
                    except Exception: pass
                    await delete_safe(context, chat_id, rec["mid"]); unregister_any(chat_id, rec["mid"])
                    remain = rec["count"] - qty
                    if remain > 0:
                        await post_remaining_offer(context, chat_id, rec["kind"], owner_id, rec["name"], rec["price"], rec.get("orig", rec["count"]), remain)
                    seq = await send_invoice(context, chat_id, buyer_name, seller_name, qty, rec["price"], is_tomorrow)
                    await send_personal_reports(buyer_id, buyer_name, seller_id, seller_name, qty, rec["price"], seq, is_tomorrow)
                    return

        # پارس لفظ‌ها
        lafz = parse_lafz(text) if text else None
        tomorrow_lafz = None
        mo = await get_mozenne(update, context)
        if TOMORROW_ACTIVE.get(chat_id, False):
            tomorrow_lafz = parse_tomorrow_lafz(text, mo)

        want_b = parse_barakat(text)
        uid = user.id
        u = get_user(telebot.types.User(id=uid, is_bot=False, first_name="", last_name="", username=""))
        if (lafz or tomorrow_lafz or want_b is not None or re.fullmatch(r"(ب|برکت|ل)", fa2en(text) or "")) and (not u or not u["approved"] or user_balance(uid) < UNITS_PER_MONEY):
            try: await msg.delete()
            except Exception: pass
            notice = "شما حجم کافی برای معامله ندارید."
            try:
                if issuer_bot:
                    await issuer_bot.send_message(chat_id=uid, text=notice)
                else:
                    await context.bot.send_message(chat_id=uid, text=notice)
            except Exception:
                pass
            return

        if tomorrow_lafz:
            kind, count, price = tomorrow_lafz
            uid = user.id
            money_units = int(user_balance(uid) // UNITS_PER_MONEY)
            extra_units = get_extra_units(uid)
            ensure_day(uid)
            open_buy = DAILY_STATE.get(uid,{}).get("open_buy", 0)
            open_sell = sum(q for _, q in DAILY_STATE.get(uid,{}).get("sells", []))
            available_units = money_units + extra_units
            available_buy = available_units - open_buy
            available_sell = available_units - open_sell
            avail = available_buy if "buy" in kind else available_sell
            if avail < count:
                try: await msg.delete()
                except Exception: pass
                notice = (f"کاربر گرامی، شما حجم کافی برای انجام این معامله را ندارید.\n"
                          f"واحدهای در دسترس: {avail} — شما درخواست {count} واحد کردید.\n"
                          "لطفاً از مدیر درخواست واحد کنید.")
                try:
                    if issuer_bot:
                        await issuer_bot.send_message(chat_id=uid, text=notice)
                    else:
                        await context.bot.send_message(chat_id=uid, text=notice)
                except Exception:
                    pass
                return
            try: await msg.delete()
            except Exception: pass
            await post_offer(update, context, kind, count, price, True)
            return
        elif lafz and TOMORROW_ACTIVE.get(chat_id, False) and ("فف" in text or "خف" in text):
            try: await msg.delete()
            except: pass
            return  # وقتی فردایی فعاله اما لفظ عادی تایپ شده

        if lafz:
            kind, count, raw_price = lafz
            uid = user.id
            money_units = int(user_balance(uid) // UNITS_PER_MONEY)
            extra_units = get_extra_units(uid)
            ensure_day(uid)
            open_buy = DAILY_STATE.get(uid,{}).get("open_buy", 0)
            open_sell = sum(q for _, q in DAILY_STATE.get(uid,{}).get("sells", []))
            available_units = money_units + extra_units
            available_buy = available_units - open_buy
            available_sell = available_units - open_sell
            avail = available_buy if kind == "buy" else available_sell
            if avail < count:
                try: await msg.delete()
                except Exception: pass
                notice = (f"کاربر گرامی، شما حجم کافی برای انجام این معامله را ندارید.\n"
                          f"واحدهای در دسترس: {avail} — شما درخواست {count} واحد کردید.\n"
                          "لطفاً از مدیر درخواست واحد کنید.")
                try:
                    if issuer_bot:
                        await issuer_bot.send_message(chat_id=uid, text=notice)
                    else:
                        await context.bot.send_message(chat_id=uid, text=notice)
                except Exception:
                    pass
                return

            mo = await get_mozenne(update, context)
            price = fold_price(raw_price, mo)
            if (raw_price < 10000) and (mo is None) and (MABNA.get(chat_id,0)==0):
                try: await msg.delete()
                except Exception: pass
                try:
                    hint = "قیمت کوتاه فرستاده شد ولی مبنا/مُزنه گروه تنظیم نیست. لطفاً ادمین با دستور 'مب 102650' مبنا را ست کند یا پیام پین کند."
                    if issuer_bot:
                        await issuer_bot.send_message(chat_id=uid, text=hint)
                    else:
                        await context.bot.send_message(chat_id=uid, text=hint)
                except Exception:
                    pass
                return

            try: await msg.delete()
            except Exception: pass
            await post_offer(update, context, kind, count, price, False)
            return

        if not await is_admin(update, user.id):
            try: await msg.delete()
            except Exception: pass
        else:
            mo_new = extract_number_from_text(text)
            if mo_new:
                LAST_MOZENNE[chat_id] = mo_new
                await check_call_margin(update, context, chat_id, mo_new)

    return handle_all

# ===== FIX for NameError: top-level handler for /setcallpercent =====
async def cmd_set_call_percent(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, update.effective_user.id):
        return
    if len(context.args) < 1:
        await update.message.reply_text("استفاده: /setcallpercent <percent>")
        return
    try:
        percent = int(context.args[0])
        chat_id = update.effective_chat.id
        CALL_MARGIN_PERCENT_DICT[chat_id] = percent
        await update.message.reply_text(f"✅ درصد کال مارجین به {percent}% تنظیم شد.")
    except:
        await update.message.reply_text("درصد معتبر نیست.")

async def start_assistant(token: str, shard_id: int):
    app = Application.builder().token(token).request(make_request()).build()
    app.add_handler(MessageHandler(filters.ALL, make_handler(shard_id, SHARD_COUNT)))
    app.add_handler(CommandHandler("settle", cmd_settle))
    app.add_handler(CommandHandler("setcallpercent", cmd_set_call_percent))
    async def on_error(update, context): print("[PTB ERROR]", context.error)
    app.add_error_handler(on_error)
    await app.initialize()
    me = await app.bot.get_me(); BOT_IDS.add(me.id)
    await app.start()
    await app.updater.start_polling(drop_pending_updates=True, allowed_updates=["message"])
    return app

async def register_issuer_id():
    try:
        me = await issuer_bot.get_me(); BOT_IDS.add(me.id)
        print("[PTB issuer_bot OK]", {'id': me.id, 'is_bot': True})
    except Exception as e:
        print("[WARNING] Cannot fetch accounting bot id (PTB side):", e)

async def ptb_main():
    load_all_daily_states()  # لود حالت‌ها از DB
    await register_issuer_id()
    await asyncio.gather(
        start_assistant(ASSISTANT_TOKENS[0], 0),
        start_assistant(ASSISTANT_TOKENS[1], 1),
    )
    print("All PTB assistants running — RR+match+reports+PnL + per-open commission + settlements.")
    await asyncio.Event().wait()

# ========= RUN BOTH =========
if __name__ == "__main__":
    t = threading.Thread(target=run_telebot_polling, daemon=True)
    t.start()
    asyncio.run(ptb_main())