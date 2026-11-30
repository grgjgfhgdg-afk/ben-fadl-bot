import os
import json
import sqlite3
import base64
import logging
import uuid
from decimal import Decimal, ROUND_HALF_UP, InvalidOperation
from datetime import datetime, timezone

import requests
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler, MessageHandler,
    ContextTypes, filters
)

# =====================================================================
# =============== البيانات السرية والإعدادات (عدّلها هنا) ===============
# =====================================================================
BOT_TOKEN = "7808300065:AAG5qIAV6DAGqjRVuWrdhlfja4KZE1jU0tE"
MEGA_USERNAME = "u_2634570198"
MEGA_API_KEY = "1NQNWjrBEABz0mdHgJSbdwDwwmJzhJLlUN1e1R5eQOM3k"

ADMIN_IDS = {8141842500}
ADMIN_USERNAME = "@AaMohammedFadel"
ADMIN_LINK = "https://t.me"

DEFAULT_MARKUP = Decimal("9")  # نسبة الربح التلقائية 9%
CURRENCY = "$"
BOT_TITLE = "♕☜بن فضل لشحن الالعاب☞♕"
MEGA_API_URL = "https://megatec-center.com"
DB_PATH = os.getenv("DB_PATH", "ben_fadl.sqlite3")
# =====================================================================

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    level=logging.INFO
)
log = logging.getLogger("ben-fadl")


# ===================== أدوات مساعدة وقاعدة البيانات =====================
def money(value):
    return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def db():
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    return con


def init_db():
    with db() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            tg_id INTEGER PRIMARY KEY,
            account_no INTEGER UNIQUE,
            username TEXT,
            full_name TEXT,
            balance TEXT NOT NULL DEFAULT '0.00',
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tg_id INTEGER NOT NULL,
            reference TEXT NOT NULL UNIQUE,
            mega_order_id TEXT,
            service_id TEXT NOT NULL,
            service_name TEXT NOT NULL,
            fields_json TEXT NOT NULL,
            cost TEXT NOT NULL,
            sell_price TEXT NOT NULL,
            profit TEXT NOT NULL,
            progress INTEGER NOT NULL DEFAULT 1,
            result TEXT,
            refunded INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            FOREIGN KEY(tg_id) REFERENCES users(tg_id)
        );
        """)
        con.execute(
            "INSERT OR IGNORE INTO settings(key,value) VALUES('markup',?)",
            (str(DEFAULT_MARKUP),)
        )


def is_admin(user_id):
    return user_id in ADMIN_IDS


def ensure_user(tg_user):
    with db() as con:
        existing = con.execute(
            "SELECT account_no FROM users WHERE tg_id=?",
            (tg_user.id,)
        ).fetchone()
        if existing:
            con.execute("""
                UPDATE users SET username=?, full_name=? WHERE tg_id=?
            """, (tg_user.username or "", tg_user.full_name or "", tg_user.id))
        else:
            row = con.execute(
                "SELECT COALESCE(MAX(account_no), 1000) AS max_acc FROM users"
            ).fetchone()
            next_acc = int(row["max_acc"]) + 1
            con.execute("""
                INSERT INTO users(tg_id, account_no, username, full_name, created_at)
                VALUES(?,?,?,?,?)
            """, (
                tg_user.id,
                next_acc,
                tg_user.username or "",
                tg_user.full_name or "",
                datetime.now(timezone.utc).isoformat()
            ))


def get_user(tg_id):
    with db() as con:
        return con.execute("SELECT * FROM users WHERE tg_id=?", (tg_id,)).fetchone()


def find_user_by_id_or_account(identifier: int):
    with db() as con:
        return con.execute(
            "SELECT * FROM users WHERE account_no=? OR tg_id=?",
            (identifier, identifier)
        ).fetchone()


def update_balance(tg_id, delta: Decimal):
    with db() as con:
        row = con.execute(
            "SELECT balance FROM users WHERE tg_id=?",
            (tg_id,)
        ).fetchone()
        if not row:
            raise ValueError("المستخدم غير موجود")
        current = Decimal(row["balance"])
        new_bal = money(current + delta)
        if new_bal < Decimal("0.00"):
            raise ValueError("الرصيد غير كافٍ")
        con.execute("UPDATE users SET balance=? WHERE tg_id=?", (str(new_bal), tg_id))
        return new_bal


def get_markup():
    with db() as con:
        row = con.execute("SELECT value FROM settings WHERE key='markup'").fetchone()
    return Decimal(row["value"]) if row else DEFAULT_MARKUP


def set_markup(value: Decimal):
    with db() as con:
        con.execute(
            "INSERT INTO settings(key,value) VALUES('markup',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(value),)
        )


def calc_sell_price(cost: Decimal) -> Decimal:
    markup = get_markup()
    return money(cost * (Decimal("1") + markup / Decimal("100")))


# ===================== الاتصال بـ Mega Center API =====================
def mega_request(data: dict) -> dict:
    if not MEGA_USERNAME or not MEGA_API_KEY or "ضع_مفتاح" in MEGA_API_KEY:
        raise RuntimeError("يرجى وضع MEGA_API_KEY الصحيح في أعلى الكود.")
    token = base64.b64encode(
        f"{MEGA_USERNAME}:{MEGA_API_KEY}".encode("utf-8")
    ).decode("ascii")
    headers = {"Authorization": f"Basic {token}"}
    response = requests.post(
        MEGA_API_URL, headers=headers, data=data, timeout=45
    )
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise RuntimeError("رد غير مفهوم من خادم Mega Center.")
    return payload


def get_services():
    payload = mega_request({"request": "servicelist"})
    if not payload.get("status"):
        raise RuntimeError(payload.get("message", "تعذر جلب الخدمات"))
    return payload.get("ServiceList", [])


def get_mega_balance():
    payload = mega_request({"request": "balance"})
    if not payload.get("status"):
        raise RuntimeError(payload.get("message", "تعذر جلب الرصيد"))
    return payload.get("balance", "غير معروف")


def place_mega_order(service_id: str, reference: str, fields: dict):
    data = {
        "request": "neworder",
        "service": str(service_id),
        "reference": reference,
    }
    data.update(fields)
    return mega_request(data)


def check_mega_order_status(mega_order_id: str):
    return mega_request({
        "request": "orderstatus",
        "id": str(mega_order_id)
    })


# ===================== لوحات المفاتيح =====================
def user_keyboard(uid: int):
    rows = [
        [InlineKeyboardButton("🎮 شحن الألعاب والتطبيقات", callback_data="services:0")],
        [
            InlineKeyboardButton("💰 محفظتي", callback_data="wallet"),
            InlineKeyboardButton("📋 طلباتي", callback_data="myorders")
        ],
        [InlineKeyboardButton("💳 تغذية الحساب (تواصل مع الإدارة)", callback_data="howtopup")]
    ]
    if is_admin(uid):
        rows.append([InlineKeyboardButton("⚙️ لوحة تحكم المدير", callback_data="admin")])
    return InlineKeyboardMarkup(rows)


# ===================== أوامر المستخدم =====================
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    ensure_user(update.effective_user)
    user = get_user(update.effective_user.id)
    await update.message.reply_text(
        f"أهلاً بك في *{BOT_TITLE}*\n\n"
        f"🔢 رقم حسابك: `{user['account_no']}`\n"
        f"💵 رصيدك الحالي: *{CURRENCY}{user['balance']}*\n\n"
        "اختر من القائمة أدناه:",
        parse_mode="Markdown",
        reply_markup=user_keyboard(user["tg_id"])
    )


async def whoami(update: Update, context: ContextTypes.DEFAULT_TYPE):
    ensure_user(update.effective_user)
    user = get_user(update.effective_user.id)
    await update.message.reply_text(
        f"🔢 رقم حسابك في البوت: `{user['account_no']}`\n"
        f"🆔 Telegram ID: `{user['tg_id']}`\n"
        f"👤 Username: @{update.effective_user.username or 'غير محدد'}",
        parse_mode="Markdown"
    )


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        f"*{BOT_TITLE}*\n\n"
        "الأوامر المتاحة:\n"
        "/start - القائمة الرئيسية\n"
        "/whoami - عرض رقم حسابك\n"
        "/admin - لوحة المدير (للمشرف فقط)",
        parse_mode="Markdown"
    )


# ===================== معالجة الأزرار =====================
async def callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    uid = q.from_user.id
    ensure_user(q.from_user)

    if q.data == "home":
        context.user_data.clear()
        user = get_user(uid)
        await q.edit_message_text(
            f"*{BOT_TITLE}*\n\n"
            f"🔢 رقم حسابك: `{user['account_no']}`\n"
            f"💵 رصيدك: *{CURRENCY}{user['balance']}*",
            parse_mode="Markdown",
            reply_markup=user_keyboard(uid)
        )

    elif q.data == "wallet":
        user = get_user(uid)
        await q.edit_message_text(
            f"💰 *محفظتك الشخصية*\n\n"
            f"🔢 رقم الحساب: `{user['account_no']}`\n"
            f"💵 الرصيد المتاح: *{CURRENCY}{user['balance']}*",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("➕ تغذية الرصيد الآن", callback_data="howtopup")],
                [InlineKeyboardButton("🔙 رجوع", callback_data="home")]
            ])
        )

    elif q.data == "howtopup":
        user = get_user(uid)
ser(uid)
