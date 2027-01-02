import asyncio
import base64
import gzip
import hashlib
import hmac
import html
import io
import json
import logging
import math
import os
import unicodedata
import re
import struct
import sys
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

from telegram import (
    BotCommand,
    InputMediaDocument,
    BotCommandScopeChat,
    BotCommandScopeDefault,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    MessageEntity,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
)
from telegram.error import BadRequest, Forbidden, RetryAfter
from telegram.ext import (
    ApplicationBuilder,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    ChatMemberHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    TypeHandler,
    filters,
)

# ============ কনফিগ ============
# টোকেন কখনো কোডে লিখবেন না (GitHub এ গেলে অন্যরা চুরি করতে পারে)।
# Render এর Environment Variables এ BOT_TOKEN নামে বসাতে হবে।
TOKEN = os.getenv("BOT_TOKEN", "").strip()
if not TOKEN:
    sys.exit("❌ BOT_TOKEN সেট করা নেই! Render > Environment এ BOT_TOKEN বসান।")
MONGODB_URI = os.getenv("MONGODB_URI", "").strip()

# বাধ্যতামূলক চ্যানেল (ইউজারকে এখানে জয়েন করতেই হবে)
FORCE_CHANNEL = os.getenv("FORCE_CHANNEL", "@EasyIncomeBD_Payment").strip()
FORCE_URL = f"https://t.me/{FORCE_CHANNEL.lstrip('@')}"
# দ্বিতীয় বাধ্যতামূলক চ্যানেল (টিউটোরিয়াল)। বটকে দুই চ্যানেলেরই অ্যাডমিন বানাতে হবে।
SECOND_CHANNEL = os.getenv("SECOND_CHANNEL", "@easytech_bd").strip()
SECOND_URL = f"https://t.me/{SECOND_CHANNEL.lstrip('@')}"
REQUIRED_CHANNELS = (FORCE_CHANNEL, SECOND_CHANNEL)
JOIN_BTN = "✅ জয়েন করেছি"
ADMIN_ID = int(os.getenv("ADMIN_ID") or 8274424703)

USERS_FILE = "users.json"
GMAIL_FILE = "gmail_tasks.json"
FACEBOOK_FILE = "facebook_tasks.json"
FB_ACCOUNTS_FILE = "fb_accounts.json"
INSTAGRAM_FILE = "instagram_tasks.json"
ACTIVITY_FILE = "activity_log.json"
USER_STATS_FILE = "user_stats.json"
BLOCKED_FILE = "blocked_users.json"
SETTINGS_FILE = "settings.json"
WITHDRAW_FILE = "withdraw_log.json"
SESSION_FILE = "active_tasks.json"      # ইউজারের অসমাপ্ত কাজ (রিস্টার্টেও থাকে)
VAULT_FILE = "account_vault.json"       # অ্যাকাউন্ট ফাইল ডাউনলোডের জন্য কুকি/2FA
REVIEW_FILE = "review_details.json"   # /review প্যানেলে দেখানোর জন্য প্রতিটি জমার বিস্তারিত (স্ক্রিনশট/2FA/কুকি)
SHOP_FILE = "shop.json"               # Buy শপের স্টক ও বিক্রি
PROFIT_FILE = "profit_ledger.json"   # হাতে যোগ করা আয়/খরচ + অটো বোনাস খরচ
OLD_GMAIL_FILE = "old_gmail.json"   # পুরাতন জিমেইল জমা (৫০% অ্যাডভান্স সিস্টেম)

(
    PROOF_SUBMIT,
    WITHDRAW_NUM,
    WITHDRAW_AMT,
    SELL_USD_AMT,
    SELL_USD_PROOF,
    SELL_USD_ACC,
    FB_NUMBER,
    PRICE_INPUT,
    FB_UID,
    FB_COOKIES,
    IG_2FA,
    TOTP_KEY,
) = range(12)



logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
# httpx প্রতিটি রিকোয়েস্টের URL লগ করে, তাতে BOT_TOKEN থাকে — তাই বন্ধ রাখা হলো
logging.getLogger("httpx").setLevel(logging.WARNING)


# ============ ডাটা সেভ/লোড ============
# MONGODB_URI দেওয়া থাকলে সব ডাটা MongoDB তে থাকে, তাই Render রিস্টার্ট হলেও
# ইউজার, ব্যালেন্স, কাজ, সেটিং কিছুই হারায় না।
# MONGODB_URI না দিলে (যেমন Termux এ) আগের মতো .json ফাইলে সেভ হয়।
_mongo_col = None
_cache = {}
_db_lock = threading.Lock()

if MONGODB_URI:
    from pymongo import MongoClient

    _mongo_col = MongoClient(MONGODB_URI, serverSelectionTimeoutMS=8000)["momin_bot"]["kv"]
    _mongo_col.database.client.admin.command("ping")
    print("✅ MongoDB সংযুক্ত হয়েছে")
else:
    print("⚠️ MONGODB_URI নেই: ডাটা শুধু ফাইলে সেভ হবে (Render এ রিস্টার্টে মুছে যাবে)")


# ডাটা সর্বশেষ কখন বদলেছে তা এই ফাইলে থাকে, যাতে রিস্টার্টে পুরনো ফাইল নতুন ব্যাকআপকে চাপা না দেয়।
STATE_FILE = "backup_state.json"
_save_info = {"dirty": False, "count": 0}


def to_num(x, positive=False):
    """টাকার ইনপুট: nan / inf / অস্বাভাবিক বড় সংখ্যা বাতিল (ব্যালেন্স নষ্ট হওয়া ঠেকায়)।"""
    v = float(x)
    if not math.isfinite(v) or abs(v) > 1e9 or (positive and v <= 0):
        raise ValueError("bad number")
    return v


def _write_atomic(filename, data):
    """আগে অস্থায়ী ফাইলে পুরো লিখে তারপর বদলায়, তাই মাঝপথে বন্ধ হলেও ফাইল নষ্ট হয় না।"""
    tmp = filename + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    if os.path.exists(filename):
        os.replace(filename, filename + ".bak")
    os.replace(tmp, filename)


def _read_local(filename, default_val):
    broken = False
    for path in (filename, filename + ".bak"):
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception as e:
                broken = True
                logging.error("Cannot read %s: %s", path, e)
                try:
                    os.replace(path, f"{path}.corrupt{int(time.time())}")
                except OSError:
                    pass
    if broken:
        logging.error("%s is damaged; will try to restore from the Telegram backup", filename)
        _save_info["damaged"] = True
    return default_val


def _mark_changed():
    _save_info["dirty"] = True
    _save_info["count"] += 1
    try:
        state = _read_local(STATE_FILE, {})
        state["saved_at"] = time.time()
        _write_atomic(STATE_FILE, state)
    except Exception as e:
        logging.warning("State save failed: %s", e)


def load_json_file(filename, default_val):
    if _mongo_col is None:
        return _read_local(filename, default_val)
    if filename in _cache:
        return _cache[filename]
    # পড়তে এরর হলে ইচ্ছা করে বট থামিয়ে দিই; নইলে খালি ডাটা দিয়ে আসল ডাটা মুছে যেত।
    doc = _mongo_col.find_one({"_id": filename})
    if doc is not None:
        data = json.loads(doc["json"])
    elif os.path.exists(filename):
        # প্রথমবার: পুরনো .json ফাইলের ডাটা অটো MongoDB তে তুলে দেয়
        data = _read_local(filename, default_val)
        _mongo_col.replace_one(
            {"_id": filename}, {"_id": filename, "json": json.dumps(data, ensure_ascii=False)}, upsert=True
        )
    else:
        data = default_val
    _cache[filename] = data
    return data


_db_failed = {}


def save_json_file(filename, data):
    if _mongo_col is None:
        try:
            _write_atomic(filename, data)
        except Exception as e:
            logging.error("Save failed for %s: %s", filename, e)
        _mark_changed()
        return
    _mark_changed()
    try:
        with _db_lock:
            _cache[filename] = data
            _mongo_col.replace_one(
                {"_id": filename},
                {"_id": filename, "json": json.dumps(data, ensure_ascii=False)},
                upsert=True,
            )
        _db_failed.pop(filename, None)
    except Exception as e:
        _db_failed[filename] = data
        logging.error("MongoDB save failed for %s: %s", filename, e)


# ============ Render এর জন্য ওয়েব সার্ভার + অটো-পিং ============
class _HealthHandler(BaseHTTPRequestHandler):
    timeout = 15   # ধীর/আটকে থাকা কানেকশন যেন সার্ভার দখল করে না রাখে

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"Bot is running")

    do_HEAD = do_GET

    def log_message(self, *args):
        pass


def start_keepalive():
    """Render Web Service এ পোর্ট খোলা লাগে। আর নিজেকে নিজে পিং করে ঘুমিয়ে পড়া ঠেকায়।"""
    port = int(os.getenv("PORT", "10000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), _HealthHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    logging.info("Health server port %s এ চালু", port)

    url = os.getenv("RENDER_EXTERNAL_URL", "").strip()
    if url:
        import time

        def _ping():
            while True:
                time.sleep(600)
                try:
                    urllib.request.urlopen(url, timeout=20).read()
                except Exception as e:
                    logging.warning("Self ping failed: %s", e)

        threading.Thread(target=_ping, daemon=True).start()


gmail_tasks = load_json_file(GMAIL_FILE, [])
facebook_tasks = load_json_file(FACEBOOK_FILE, [])
fb_accounts = load_json_file(FB_ACCOUNTS_FILE, [])
instagram_tasks = load_json_file(INSTAGRAM_FILE, [])
activity_log = load_json_file(ACTIVITY_FILE, [])   # কে কখন কোন অ্যাকাউন্ট জমা দিয়েছে (স্থায়ী, নিজে মুছলে তবেই মোছে)
user_data_db = load_json_file(USER_STATS_FILE, {})
withdraw_log = load_json_file(WITHDRAW_FILE, [])   # সব উইথড্র রিকোয়েস্ট (অপেক্ষায়/পেমেন্ট হয়েছে/বাতিল)
blocked_users = set(int(uid) for uid in load_json_file(BLOCKED_FILE, []))
profit_ledger = load_json_file(PROFIT_FILE, [])   # লাভ-ক্ষতির খাতা
old_gmail_db = load_json_file(OLD_GMAIL_FILE, [])   # পুরাতন জিমেইলের সব জমা
review_details = load_json_file(REVIEW_FILE, {})   # "ইউজার|সময়" → জমার বিস্তারিত
sessions = load_json_file(SESSION_FILE, {})        # "ইউজার আইডি" → অসমাপ্ত কাজ
account_vault = load_json_file(VAULT_FILE, {})     # "ইউজার|সময়" → কুকি/2FA
shop_db = load_json_file(SHOP_FILE, {})            # {"stock": {...}, "sales": [...]}


def save_blocked_users():
    save_json_file(BLOCKED_FILE, list(blocked_users))


SHOP_CATS = {"hm": "Hotmail Mail", "om": "Outlook Mail", "px": "Proxy"}
SHOP_PRODUCTS = {   # কোড → (বিভাগ, নাম)
    "hm": ("hm", "Hotmail Live 12-36M"),
    "om": ("om", "Outlook Live 12-36M"),
    "h100": ("px", "H143 Proxy (100MB)"),
    "h200": ("px", "H143 Proxy (200MB)"),
    "h500": ("px", "H143 Proxy (500MB)"),
    "n100": ("px", "9 proxy (100MB)"),
    "n200": ("px", "9 proxy (200MB)"),
    "r200": ("px", "Rapid proxy (200MB)"),
}
SHOP_DEFAULT_PRICE = {"hm": 0.90, "om": 0.90, "h100": 10}   # বাকিগুলো ০ = দাম না দেওয়া পর্যন্ত বিক্রি বন্ধ

SETTINGS_DEFAULTS = {
    **{"shop_price_" + p: SHOP_DEFAULT_PRICE.get(p, 0) for p in SHOP_PRODUCTS},
    **{"shop_cost_" + p: 0 for p in SHOP_PRODUCTS},
    "gmail_price": 14,
    "fb_price": 3,
    "ig_price": 2,
    "usd_rate": 115,
    "old_gmail_price": 10,
    "sell_old_price": 0,           # একটা পুরাতন জিমেইল বিক্রির দাম
    "sell_gmail_price": 0,          # একটা জিমেইল আপনি যত টাকায় বিক্রি করেন (লাভ-ক্ষতির হিসাবের জন্য)
    "sell_fb_price": 0,             # একটা ফেসবুক অ্যাকাউন্ট বিক্রির দাম
    "tt_price": 3,                  # একটা TikTok কাজের দাম
    "sell_tt_price": 0,             # একটা TikTok অ্যাকাউন্ট বিক্রির দাম
    "sell_ig_price": 0,             # একটা ইনস্টাগ্রাম অ্যাকাউন্ট বিক্রির দাম
    "pl_count_bonus": True,         # বোনাস খরচ নিট লাভ-ক্ষতিতে ধরা হবে কি না (/plbonus on|off)
    # উইথড্র: সর্বনিম্ন পরিমাণ ও চার্জ (বিকাশ/নগদ/রিচার্জ টাকায়, Binance USDT তে)
    "wd_binance_min": 0.25,
    "wd_binance_fee": 0.05,
    "wd_binance_rate": 115,         # ১ USDT = কত টাকা (Binance উইথড্রের হিসাবের জন্য)
    "wd_recharge_min": 25,
    "wd_recharge_fee": 5,
    "wd_bkash_min": 35,
    "wd_bkash_fee": 5,
    "wd_nagad_min": 35,
    "wd_nagad_fee": 5,
    "join_bonus": 1.30,             # চ্যানেল জয়েন করে ভেরিফাই করলে নতুন ইউজার একবার এই টাকা পায়
    "support_username": "mominboss006",
    "support_message": "",
    "referral_extra": "",
    "referral_bonus": 5,
    "referral_gmail_required": 4,   # রেফার করা ইউজার এতগুলো জিমেইল জমা দিলে রেফারকারী বোনাস পায়
    "ig_default_password": "momin@07",   # ইনস্টাগ্রামের নতুন কাজে বসা পাসওয়ার্ড
    "cut_notify": True,             # False হলে /cut করলে ইউজারকে কোনো মেসেজ যায় না
    "dup_guard": True,              # True হলে একই ফেসবুক UID দ্বিতীয়বার জমা নেওয়া হয় না
    "daily_report": True,           # প্রতিদিন রাতে অ্যাডমিনকে নিজে থেকে রিপোর্ট
    "daily_report_time": "23:55",   # বাংলাদেশ সময় (/reporttime দিয়ে বদলানো যায়)
    "daily_report_last": "",        # সর্বশেষ কোন তারিখে রিপোর্ট গেছে (দুবার ঠেকাতে)
    "fb_hold_hours": 24,            # ফেসবুক অ্যাকাউন্ট নিয়ে এত ঘণ্টায় জমা না দিলে স্টকে ফেরে
    "reject_reasons": [             # রিভিউতে এক চাপে রিজেক্টের রেডিমেড কারণ
        "পাসওয়ার্ড ভুল",
        "কুকি কাজ করছে না",
        "অ্যাকাউন্ট নষ্ট বা ডিজেবল",
        "2FA কী কাজ করছে না",
        "এই অ্যাকাউন্ট আগে জমা দেওয়া হয়েছে",
    ],
    "low_stock_limit": 10,          # স্টক এর নিচে নামলে ডেইলি রিপোর্টে সতর্কতা
    "active_days": 7,               # গত এতদিনে কাজ জমা দিলে ইউজার "সক্রিয়" (অ্যাডমিন প্যানেল থেকে বদলানো যায়)
    "auto_tag": True,               # বট নিজে ইউজার যাচাই করে ট্যাগ বসাবে (/autotag on|off)
    "auto_tag_notify": True,        # নতুন সন্দেহজনক/ফেক ইউজার ধরা পড়লে অ্যাডমিনকে মেসেজ
    "gmail_work_on": True,          # False হলে নতুন জিমেইল কাজ দেওয়া হয় না (/admin > কাজ চালু/বন্ধ)
    "fb_work_on": True,             # False হলে নতুন ফেসবুক কাজ দেওয়া হয় না
    "ig_work_on": True,             # False হলে নতুন ইনস্টাগ্রাম কাজ দেওয়া হয় না
    "usd_work_on": True,            # False হলে নতুন ডলার বিক্রি শুরু করা যায় না
    "old_work_on": True,            # False হলে পুরাতন জিমেইল বিক্রি বন্ধ
    "tt_work_on": True,             # False হলে নতুন Tiktok কাজ দেওয়া হয় না
}
settings = load_json_file(SETTINGS_FILE, {})
for _k, _v in SETTINGS_DEFAULTS.items():
    settings.setdefault(_k, _v)
# বাতিল হওয়া সিস্টেমের পুরনো সেটিং মুছে ফেলা (লক বোনাস, পুরনো উইথড্র লিমিট)
for _k in ("welcome_bonus", "welcome_unlock_gmail", "welcome_unlock_refer", "welcome_unlock_fb",
           "old_user_bonus", "withdraw_min", "withdraw_min_binance"):
    settings.pop(_k, None)


def sget(key):
    """সেটিং পড়ে; ব্যাকআপ থেকে ফেরত আনা পুরনো সেটিংয়ে না থাকলে ডিফল্ট দেয়।"""
    return settings.get(key, SETTINGS_DEFAULTS.get(key))


def save_settings():
    save_json_file(SETTINGS_FILE, settings)


def get_support_message(lang="bn"):
    """অ্যাডমিন /setsupportmsg দিয়ে পুরো বার্তা কাস্টম করলে সেটাই দেখাবে,
    নইলে /setsupportuser দিয়ে বসানো ইউজারনেম দিয়ে স্বয়ংক্রিয়ভাবে বার্তা তৈরি হবে।"""
    custom = settings.get("support_message", "").strip()
    if custom:
        return custom
    return tr(lang, "support", user=settings["support_username"])


def load_registered_users():
    data = load_json_file(USERS_FILE, [])
    return set(int(uid) for uid in data)


def save_user_id(user_id):
    users = load_registered_users()
    if int(user_id) not in users:
        users.add(int(user_id))
        save_json_file(USERS_FILE, list(users))


def get_user_stats(user_id):
    key = str(user_id)
    brand_new = key not in user_data_db
    if brand_new:
        user_data_db[key] = {"joined": datetime.now(timezone(timedelta(hours=6))).strftime("%Y-%m-%d")}
    defaults = {
        "fb_completed": 0,          # অ্যাডমিন "সম্পূর্ণ" বাটন চাপা ফেসবুক কাজের সংখ্যা
        "join_bonus_given": not brand_new,   # চ্যানেল-জয়েন ভেরিফাই বোনাস পেয়েছে কি না (আগের ইউজাররা পাবে না)
        "total_income": None,        # এ পর্যন্ত মোট আয় (কাজ + বোনাস)
        "wd_pending": 0.0,           # উইথড্র রিকোয়েস্ট করা, কিন্তু এখনও পেমেন্ট হয়নি
        "name": "",
        "username": "",
        "completed": 0,
        "pending": 0,
        "balance": 0.0,
        "ref_count": 0,
        "ref_earnings": 0.0,
        "referred_by": None,
        "has_completed_first_task": False,
        "gmail_submitted": 0,
        "gmail_completed": 0,   # অ্যাডমিন "সম্পূর্ণ" বাটন চাপা জিমেইল সংখ্যা (রেফার বোনাসের হিসাব)
        "gmail_credit": 0,      # সম্পূর্ণ করা কিন্তু এখনও /add দেওয়া হয়নি এমন কাজ — জিমেইল/ফেসবুক/ইনস্টাগ্রাম (দ্বিগুণ গণনা ঠেকাতে)
        "ref_bonus_paid": False,
        "lang": "bn",
    }
    is_new_field = "ref_bonus_paid" not in user_data_db[key]
    for k, v in defaults.items():
        if k not in user_data_db[key]:
            user_data_db[key][k] = v
    # পুরনো সিস্টেমে যাদের রেফার বোনাস আগেই দেওয়া হয়ে গেছে, তাদের জন্য দ্বিতীয়বার দেওয়া হবে না
    if is_new_field and user_data_db[key].get("has_completed_first_task"):
        user_data_db[key]["ref_bonus_paid"] = True
    if user_data_db[key].get("total_income") is None:
        # পুরনো ইউজার: আগের আয়ের হিসাব নেই, তাই এখনকার ব্যালেন্স থেকে শুরু
        user_data_db[key]["total_income"] = float(user_data_db[key].get("balance", 0) or 0)
    if "total_withdrawn" not in user_data_db[key]:
        # আগের পেমেন্টের হিসাব: মোট আয় - ব্যালেন্স - পেন্ডিং উইথড্র
        st = user_data_db[key]
        past = float(st["total_income"]) - float(st.get("balance", 0) or 0) - float(st.get("wd_pending", 0) or 0)
        st["total_withdrawn"] = max(0.0, round(past, 2))
    # আগে কেউ "nan"/"inf" লিখে ব্যালেন্স নষ্ট করে থাকলে শূন্য করে লগে জানায়
    for f in ("balance", "wd_pending", "total_income", "total_withdrawn"):
        try:
            to_num(user_data_db[key].get(f) or 0)
        except (ValueError, TypeError):
            logging.warning("Bad %s for user %s: %r (reset to 0)", f, key, user_data_db[key].get(f))
            user_data_db[key][f] = 0.0
    st = user_data_db[key]
    due = float(st.get("debt", 0) or 0)
    bal = float(st.get("balance", 0) or 0)
    if due > 0 and bal > 0:     # আগের বকেয়া নতুন ব্যালেন্স থেকে কেটে নেয়
        paid = round(min(due, bal), 4)
        st["balance"] = round(bal - paid, 4)
        st["debt"] = round(due - paid, 4)
        save_user_stats()
        ledger_add("income", paid, f"বকেয়া আদায় ({user_id})", auto=True)
    return st


def save_user_stats():
    save_json_file(USER_STATS_FILE, user_data_db)


def get_lang(user_id):
    return get_user_stats(user_id).get("lang", "bn")


# ============ বাটনের লেখা (নম্বর ছাড়া) ============
# প্রতিটি বাটনের (বাংলা, ইংরেজি) লেখা এক জায়গায় রাখা হয়েছে।
# লেখা বদলাতে চাইলে শুধু এখানে বদলালেই সব জায়গায় ঠিক হয়ে যাবে।
BTN = {
    "tasks": ("📝 কাজ ▸", "📝 Tasks ▸", "📝 المهام ▸", "📝 काम ▸"),
    "balance": ("💵 ব্যালেন্স", "💵 Balance", "💵 الرصيد", "💵 बैलेंस"),
    "withdraw": ("💰 টাকা উত্তোলন", "💰 Withdraw", "💰 سحب الأموال", "💰 पैसे निकालें"),
    "referral": ("🎁 My Referrals", "🎁 My Referrals", "🎁 إحالاتي", "🎁 मेरे रेफरल"),
    "buy": ("🛒Buy", "🛒Buy", "🛒Buy", "🛒Buy"),
    "leaderboard": ("🏆 লিডারবোর্ড", "🏆 Leaderboard", "🏆 لوحة المتصدرين", "🏆 लीडरबोर्ड"),
    "profile": ("👤 আমার প্রোফাইল", "👤 My Profile", "👤 ملفي الشخصي", "👤 मेरी प्रोफाइल"),
    "newbie": ("🆕 আমি নতুন", "🆕 I'm New", "🆕 أنا جديد", "🆕 मैं नया हूँ"),
    "support": ("👮 এডমিন সাপোর্ট", "👮 Admin Support", "👮 دعم الإدارة", "👮 एडमिन सपोर्ट"),
    "language": (
        "🌐 Language / ভাষা",
        "🌐 Language / ভাষা",
        "🌐 Language / ভাষা",
        "🌐 Language / ভাষা",
    ),
    "gmail": ("📧 জিমেইল কাজ", "📧 Gmail Task", "📧 مهمة Gmail", "📧 Gmail काम"),
    "facebook": ("📘 ফেসবুক কাজ", "📘 Facebook Task", "📘 مهمة فيسبوك", "📘 फेसबुक काम"),
    "instagram": ("📷 ইনস্টাগ্রাম কাজ", "📷 Instagram Task", "📷 مهمة إنستغرام", "📷 इंस्टाग्राम काम"),
    "sell_usd": ("🪙 ডলার বিক্রি করুন", "🪙 Sell Dollar", "🪙 بيع الدولار", "🪙 डॉलर बेचें"),
    "old_gmail": ("📮 পুরাতন জিমেইল বিক্রি", "📮 Sell Old Gmail", "📮 بيع Gmail قديم", "📮 पुराना Gmail बेचें"),
    "cancel": ("❌ বাতিল করুন", "❌ Cancel", "❌ إلغاء", "❌ रद्द करें"),
    "submit": ("📥 জমা দিন", "📥 Submit", "📥 إرسال", "📥 जमा करें"),
    "wd_binance": ("🔶 Binance", "🔶 Binance", "🔶 Binance", "🔶 Binance"),
    "wd_recharge_b": ("📲 মোবাইল রিচার্জ", "📲 Mobile Recharge", "📲 شحن الجوال", "📲 मोबाइल रिचार्ज"),
    "wd_bkash_b": ("🩷 বিকাশ", "🩷 bKash", "🩷 بكاش", "🩷 बिकैश"),
    "wd_nagad_b": ("🧡 নগদ", "🧡 Nagad", "🧡 نقد", "🧡 नगद"),
    "back": ("🔙 ফিরে যান", "🔙 Back", "🔙 رجوع", "🔙 वापस जाएं"),
    "shop_buy_b": ("🛍️ Buy", "🛍️ Buy", "🛍️ Buy", "🛍️ Buy"),
    "shop_dep_b": ("💳 Deposit", "💳 Deposit", "💳 Deposit", "💳 Deposit"),
    "dep_bkash": ("📥 বিকাশ", "📥 bKash", "📥 بكاش", "📥 बिकैश"),
    "dep_nagad": ("📥 নগদ", "📥 Nagad", "📥 نقد", "📥 नगद"),
    "dep_binance": ("📥 Binance", "📥 Binance", "📥 Binance", "📥 Binance"),
    "dep_min": ("💵 সর্বনিম্ন ডিপোজিট (10৳)", "💵 Minimum deposit (10৳)", "💵 الحد الأدنى للإيداع (10৳)", "💵 न्यूनतम डिपॉज़िट (10৳)"),
    "dep_min_bin": ("💵 সর্বনিম্ন ডিপোজিট (0.10 USDT)", "💵 Minimum deposit (0.10 USDT)", "💵 الحد الأدنى للإيداع (0.10 USDT)", "💵 न्यूनतम डिपॉज़िट (0.10 USDT)"),
    "dep_done": ("✅ পেমেন্ট ডান", "✅ Payment Done", "✅ تم الدفع", "✅ पेमेंट हो गया"),
    "task_back": ("❌ বাতিল", "✖️ Cancel", "✖️ إلغاء", "✖️ रद्द"),
    "cancel_task": ("❌ কাজটি বাতিল করুন", "❌ Cancel Task", "❌ إلغاء المهمة", "❌ काम रद्द करें"),
    "ig_cancel": ("🚫 ক্যান্সেল", "🚫 Cancel", "🚫 إلغاء", "🚫 रद्द करें"),
    "tiktok_task": ("🎵 Tiktok কাজ", "🎵 Tiktok Task", "🎵 مهمة Tiktok", "🎵 Tiktok काम"),
    "tiktok_new": ("➕ নতুন Tiktok (3.00৳)", "➕ New Tiktok (3.00৳)", "➕ Tiktok جديد (3.00৳)", "➕ नया Tiktok (3.00৳)"),
    "tiktok_cancel": ("❌ বাতিল", "❌ Cancel", "❌ إلغاء", "❌ रद्द करें"),
    "tt_cancel_task": ("🚫 ক্যান্সেল", "🚫 Cancel", "🚫 إلغاء", "🚫 रद्द करें"),
}

# টেলিগ্রামের রঙিন বাটন: primary = নীল, success = সবুজ, danger = লাল
BLUE, GREEN, RED = "primary", "success", "danger"


def L(key, lang="bn"):
    """বাটনের লেখা ভাষা অনুযায়ী দেয়।"""
    return BTN[key][LANG_INDEX.get(lang, 0)]


def is_btn(text, key):
    return text in BTN[key]


def kb_btn(text, style=None):
    """রঙিন রিপ্লাই-কিবোর্ড বাটন।"""
    if style:
        return KeyboardButton(text, api_kwargs={"style": style})
    return KeyboardButton(text)


def ibtn(text, callback_data=None, style=None, url=None):
    """রঙিন ইনলাইন বাটন।"""
    kwargs = {"api_kwargs": {"style": style}} if style else {}
    return InlineKeyboardButton(text, callback_data=callback_data, url=url, **kwargs)


# ============ ভাষা (বাংলা, English, العربية, हिन्दी) ============
LANGS = ("bn", "en", "ar", "hi")
LANG_INDEX = {"bn": 0, "en": 1, "ar": 2, "hi": 3}

# ডলার সেল: ইউজার এই Binance UID ও USDT (BEP20) অ্যাড্রেসে ডলার পাঠাবে
BINANCE_UID = "1150427115"
USDT_BEP20_ADDRESS = "0xfd771797f51a9850c0210e04d79d679766905337"

# ইউজারকে দেখানো সব বার্তা এখানে। নতুন ভাষা যোগ করতে প্রতিটির সাথে একটা লাইন বাড়ালেই হবে।
TR = {
    "lang_set": {
        "bn": "ভাষা সেট করা হয়েছে।",
        "en": "Language set.",
        "ar": "تم تعيين اللغة.",
        "hi": "भाषा सेट कर दी गई है।",
    },
    "referral": {
        "bn": "🎁 রেফারেল প্রোগ্রাম 🚀\n\nবন্ধুদের ইনভাইট করে ইনকাম করুন!\n\n👥 লিংক:\n{link}\n\n💰 ১ জনকে রেফার করলে পাবেন: {bonus} টাকা\n\n• মোট রেফার: {count} জন\n• মোট আয়: {earn} টাকা",
        "en": "🎁 Referral & Earn Program 🚀\n\nInvite friends & earn!\n\n👥 Link:\n{link}\n\n💰 Per referral: {bonus} Taka\n\n• Referrals: {count}\n• Earnings: {earn} Taka",
        "ar": "🎁 برنامج الإحالة 🚀\n\nادعُ أصدقاءك واكسب!\n\n👥 الرابط:\n{link}\n\n💰 مكافأة كل إحالة: {bonus} تاكا\n\n• إجمالي الإحالات: {count}\n• إجمالي الأرباح: {earn} تاكا",
        "hi": "🎁 रेफरल प्रोग्राम 🚀\n\nदोस्तों को आमंत्रित करें और कमाएँ!\n\n👥 लिंक:\n{link}\n\n💰 एक रेफर पर मिलेगा: {bonus} टका\n\n• कुल रेफर: {count}\n• कुल कमाई: {earn} टका",
    },
    "tasks_cat": {
        "bn": "🛠️ কাজের ক্যাটাগরি:",
        "en": "🛠️ Task Categories:",
        "ar": "🛠️ فئات المهام:",
        "hi": "🛠️ काम की श्रेणियाँ:",
    },
    "main_menu": {
        "bn": "প্রধান মেনু:",
        "en": "Main Menu:",
        "ar": "القائمة الرئيسية:",
        "hi": "मुख्य मेनू:",
    },
    "gmail_label": {
        "bn": "একটি জিমেইল একাউন্টের দাম {price} টাকা 💸",
        "en": "One Gmail account price is {price} Taka 💸",
        "ar": "سعر حساب Gmail واحد {price} تاكا 💸",
        "hi": "एक Gmail अकाउंट की कीमत {price} टका 💸",
    },
    "gmail_info": {
        "bn": "📧 জিমেইল কাজ তথ্য:",
        "en": "📧 Gmail Task Info:",
        "ar": "📧 معلومات مهمة Gmail:",
        "hi": "📧 Gmail काम की जानकारी:",
    },
    "fb_label": {
        "bn": "একটি ফেসবুক একাউন্টের দাম {price} টাকা 💸",
        "en": "One Facebook account price is {price} Taka 💸",
        "ar": "سعر حساب فيسبوك واحد {price} تاكا 💸",
        "hi": "एक फेसबुक अकाउंट की कीमत {price} टका 💸",
    },
    "fb_info": {
        "bn": "📘 ফেসবুক কাজ তথ্য:",
        "en": "📘 Facebook Task Info:",
        "ar": "📘 معلومات مهمة فيسبوك:",
        "hi": "📘 फेसबुक काम की जानकारी:",
    },
    "ig_label": {
        "bn": "একটি ইনস্টাগ্রাম একাউন্টের দাম {price} টাকা 💸",
        "en": "One Instagram account price is {price} Taka 💸",
        "ar": "سعر حساب إنستغرام واحد {price} تاكا 💸",
        "hi": "एक इंस्टाग्राम अकाउंट की कीमत {price} टका 💸",
    },
    "ig_info": {
        "bn": "📷 ইনস্টাগ্রাম কাজ তথ্য:",
        "en": "📷 Instagram Task Info:",
        "ar": "📷 معلومات مهمة إنستغرام:",
        "hi": "📷 इंस्टाग्राम काम की जानकारी:",
    },
    "old_label": {
        "bn": "পুরাতন জিমেইলের দাম {price} টাকা 💸",
        "en": "Old Gmail price is {price} Taka 💸",
        "ar": "سعر Gmail القديم {price} تاكا 💸",
        "hi": "पुराने Gmail की कीमत {price} टका 💸",
    },
    "old_info": {
        "bn": "📮 পুরাতন জিমেইল বিক্রি:",
        "en": "📮 Sell Old Gmail:",
        "ar": "📮 بيع Gmail قديم:",
        "hi": "📮 पुराना Gmail बेचें:",
    },
    "old_gmail_contact": {
        "bn": "✅ জিমেইল বিক্রি করতে @{user}\nএই আইডিতে মেসেজ দিয়েন",
        "en": "✅ To sell Gmail, message this ID:\n@{user}",
        "ar": "✅ لبيع Gmail راسل هذا المعرف:\n@{user}",
        "hi": "✅ Gmail बेचने के लिए इस आईडी पर मैसेज करें:\n@{user}",
    },
    "usd_rate": {
        "bn": "১ ডলার = {rate} টাকা 💸",
        "en": "1 Dollar = {rate} Taka 💸",
        "ar": "1 دولار = {rate} تاكا 💸",
        "hi": "1 डॉलर = {rate} टका 💸",
    },
    "usd_service": {
        "bn": "🪙 ডলার বিক্রি সার্ভিস:",
        "en": "🪙 Dollar Sell Service:",
        "ar": "🪙 خدمة بيع الدولار:",
        "hi": "🪙 डॉलर बिक्री सेवा:",
    },
    "usd_start_btn": {
        "bn": "ডলার বিক্রি শুরু 💵",
        "en": "Start Selling Dollar 💵",
        "ar": "ابدأ بيع الدولار 💵",
        "hi": "डॉलर बेचना शुरू करें 💵",
    },
    "usd_ask_amt": {
        "bn": "কত ডলার বিক্রি করবেন লিখুন:",
        "en": "Enter how many dollars you want to sell:",
        "ar": "اكتب كم دولارًا تريد بيعه:",
        "hi": "लिखें कि आप कितने डॉलर बेचेंगे:",
    },
    "usd_bad_num": {
        "bn": "সঠিক সংখ্যায় লিখুন:",
        "en": "Enter a valid number:",
        "ar": "اكتب رقمًا صحيحًا:",
        "hi": "सही संख्या लिखें:",
    },
    "usd_send": {
        "bn": "ডলার পাঠান:\n\n🆔 Binance UID: <code>{uid}</code>\n\n📥 USDT (BEP20) অ্যাড্রেস:\n<code>{addr}</code>\n\n💰 টাকা পাবেন: {amt} BDT",
        "en": "Send dollars to:\n\n🆔 Binance UID: <code>{uid}</code>\n\n📥 USDT (BEP20) Address:\n<code>{addr}</code>\n\n💰 You will get: {amt} BDT",
        "ar": "أرسل الدولارات إلى:\n\n🆔 Binance UID: <code>{uid}</code>\n\n📥 عنوان USDT (BEP20):\n<code>{addr}</code>\n\n💰 ستحصل على: {amt} BDT",
        "hi": "डॉलर यहाँ भेजें:\n\n🆔 Binance UID: <code>{uid}</code>\n\n📥 USDT (BEP20) एड्रेस:\n<code>{addr}</code>\n\n💰 आपको मिलेगा: {amt} BDT",
    },
    "usd_ask_proof": {
        "bn": "পেমেন্টের স্ক্রিনশট দিন:",
        "en": "Send the payment screenshot:",
        "ar": "أرسل لقطة شاشة الدفع:",
        "hi": "पेमेंट का स्क्रीनशॉट भेजें:",
    },
    "usd_need_photo": {
        "bn": "স্ক্রিনশট পাঠান:",
        "en": "Send a screenshot:",
        "ar": "أرسل لقطة شاشة:",
        "hi": "स्क्रीनशॉट भेजें:",
    },
    "usd_ask_acc": {
        "bn": "আপনার বিকাশ/নগদ নাম্বার দিন:",
        "en": "Enter your bKash/Nagad number:",
        "ar": "أدخل رقم بكاش/نقد الخاص بك:",
        "hi": "अपना बिकैश/नगद नंबर दें:",
    },
    "usd_req_ok": {
        "bn": "✅ রিকোয়েস্ট জমা হয়েছে!",
        "en": "✅ Request submitted!",
        "ar": "✅ تم إرسال الطلب!",
        "hi": "✅ अनुरोध जमा हो गया!",
    },
    "wd_bkash": {"bn": "বিকাশ", "en": "bKash", "ar": "بكاش", "hi": "बिकैश"},
    "wd_nagad": {"bn": "নগদ", "en": "Nagad", "ar": "نقد", "hi": "नगद"},
    "wd_recharge": {
        "bn": "মোবাইল রিচার্জ",
        "en": "Mobile Recharge",
        "ar": "شحن الجوال",
        "hi": "मोबाइल रिचार्ज",
    },
    "wd_min_err": {
        "bn": "❌ সর্বনিম্ন {min}৳ হওয়া লাগবে।",
        "en": "❌ Minimum {min} Taka is required.",
        "ar": "❌ الحد الأدنى المطلوب {min} تاكا.",
        "hi": "❌ कम से कम {min} टका होना ज़रूरी है।",
    },
    "wd_ask_number": {
        "bn": "আপনার {method} নাম্বার দিন:",
        "en": "Enter your {method} number:",
        "ar": "أدخل رقم {method} الخاص بك:",
        "hi": "अपना {method} नंबर दें:",
    },
    "wd_ask_binance": {
        "bn": "USDT (BEP-20) অ্যাড্রেস দিন:",
        "en": "Enter your USDT (BEP-20) address:",
        "ar": "أدخل عنوان USDT (BEP-20) الخاص بك:",
        "hi": "अपना USDT (BEP-20) एड्रेस दें:",
    },
    "wd_ask_amt": {
        "bn": "কত টাকা উইথড্র করবেন লিখুন:",
        "en": "Enter how much you want to withdraw:",
        "ar": "اكتب المبلغ الذي تريد سحبه:",
        "hi": "लिखें कि आप कितना निकालना चाहते हैं:",
    },
    "wd_bad_num": {
        "bn": "সঠিক সংখ্যা লিখুন:",
        "en": "Enter a valid number:",
        "ar": "اكتب رقمًا صحيحًا:",
        "hi": "सही संख्या लिखें:",
    },
    "wd_min_again": {
        "bn": "❌ সর্বনিম্ন {min}৳ উইথড্র করতে হবে। আবার লিখুন:",
        "en": "❌ Minimum withdrawal is {min} Taka. Enter again:",
        "ar": "❌ الحد الأدنى للسحب {min} تاكا. اكتب مرة أخرى:",
        "hi": "❌ न्यूनतम निकासी {min} टका है। फिर से लिखें:",
    },
    "wd_no_balance": {
        "bn": "❌ পর্যাপ্ত ব্যালেন্স নেই।",
        "en": "❌ Insufficient balance.",
        "ar": "❌ الرصيد غير كافٍ.",
        "hi": "❌ पर्याप्त बैलेंस नहीं है।",
    },
    "wd_ok": {
        "bn": "✅ {amt} টাকার উইথড্র রিকোয়েস্ট জমা হয়েছে!",
        "en": "✅ Withdrawal request for {amt} Taka submitted!",
        "ar": "✅ تم إرسال طلب سحب {amt} تاكا!",
        "hi": "✅ {amt} टका की निकासी का अनुरोध जमा हो गया!",
    },
    "newbie_title": {
        "bn": "🤠✨ আপনি যেহেতু নতুন, তাই আগে কাজ শিখতে হবে।\n\nনিচের চ্যানেলটিতে জয়েন হয়ে পিন করা ভিডিওটি দেখে কাজ শুরু করুন: ⤵️",
        "en": "🤠✨ Since you are new, you need to learn the work first.\n\nJoin the channel below, watch the pinned video, then start working: ⤵️",
        "ar": "🤠✨ بما أنك جديد، عليك تعلّم العمل أولاً.\n\nانضم إلى القناة أدناه وشاهد الفيديو المثبّت ثم ابدأ العمل: ⤵️",
        "hi": "🤠✨ आप नए हैं, इसलिए पहले काम सीखना होगा।\n\nनीचे के चैनल से जुड़ें, पिन किया हुआ वीडियो देखें, फिर काम शुरू करें: ⤵️",
    },
    "newbie_btn": {
        "bn": "চ্যানেল 🔗",
        "en": "Channel 🔗",
        "ar": "القناة 🔗",
        "hi": "चैनल 🔗",
    },
    "support": {
        "bn": "সাপোর্ট: @{user}",
        "en": "Support: @{user}",
        "ar": "الدعم: @{user}",
        "hi": "सपोर्ट: @{user}",
    },
    "no_gmail": {
        "bn": "⚠️ জিমেইল কাজ নেই!",
        "en": "⚠️ No Gmail tasks!",
        "ar": "⚠️ لا توجد مهام Gmail!",
        "hi": "⚠️ कोई Gmail काम नहीं है!",
    },
    "no_fb": {
        "bn": "⚠️ ফেসবুক কাজ নেই!",
        "en": "⚠️ No Facebook tasks!",
        "ar": "⚠️ لا توجد مهام فيسبوك!",
        "hi": "⚠️ कोई फेसबुक काम नहीं है!",
    },
    "no_ig": {
        "bn": "⚠️ ইনস্টাগ্রাম কাজ নেই!",
        "en": "⚠️ No Instagram tasks!",
        "ar": "⚠️ لا توجد مهام إنستغرام!",
        "hi": "⚠️ कोई इंस्टाग्राम काम नहीं है!",
    },
    "gmail_task": {
        "bn": "📌 জিমেইল কাজ:\n\n{task}",
        "en": "📌 Gmail Task:\n\n{task}",
        "ar": "📌 مهمة Gmail:\n\n{task}",
        "hi": "📌 Gmail काम:\n\n{task}",
    },
    "ig_task": {
        "bn": "📷 ইনস্টাগ্রাম কাজের নির্দেশিকা:\n\n{task}\n\n⚠️ অ্যাকাউন্ট খোলার পর সেটিংস থেকে 2FA (Two-Factor Authentication) চালু করুন এবং নিচের 🔐 2FA Set বাটনে ক্লিক করে Key দিন।",
        "en": "📷 Instagram Task Instructions:\n\n{task}\n\n⚠️ After opening the account, enable 2FA (Two-Factor Authentication) in settings, then tap the 🔐 2FA Set button below and send the Key.",
        "ar": "📷 تعليمات مهمة إنستغرام:\n\n{task}\n\n⚠️ بعد فتح الحساب فعّل المصادقة الثنائية 2FA من الإعدادات، ثم اضغط زر 🔐 2FA Set بالأسفل وأرسل المفتاح.",
        "hi": "📷 इंस्टाग्राम काम के निर्देश:\n\n{task}\n\n⚠️ अकाउंट खोलने के बाद सेटिंग्स से 2FA (Two-Factor Authentication) चालू करें और नीचे 🔐 2FA Set बटन दबाकर Key दें।",
    },
    "ig_ask_2fa": {
        "bn": "🔑 2FA Key দিন:⤵️",
        "en": "🔑 Send the 2FA Key:⤵️",
        "ar": "🔑 أرسل مفتاح 2FA:⤵️",
        "hi": "🔑 2FA Key दें:⤵️",
    },
    "totp_ask": {
        "bn": "🔑 2FA Key দিন:⤵️",
        "en": "🔑 Send your 2FA Key:⤵️",
        "ar": "🔑 أرسل مفتاح 2FA:⤵️",
        "hi": "🔑 2FA Key भेजें:⤵️",
    },
    "totp_code": {
        "bn": "✅ আপনার ৬ সংখ্যার কোড:\n\n<code>{code}</code>\n\n⏳ আর {sec} সেকেন্ড কাজ করবে।",
        "en": "✅ Your 6-digit code:\n\n<code>{code}</code>\n\n⏳ Valid for {sec} more seconds.",
        "ar": "✅ رمزك المكون من 6 أرقام:\n\n<code>{code}</code>\n\n⏳ صالح لمدة {sec} ثانية.",
        "hi": "✅ आपका 6 अंकों का कोड:\n\n<code>{code}</code>\n\n⏳ {sec} सेकंड तक मान्य।",
    },
    "ig_bad_2fa": {
        "bn": "❌ আপনার দেওয়া 2FA Key টি সঠিক নয়! অনুগ্রহ করে সঠিক Key দিন:⤵️",
        "en": "❌ The 2FA Key is not valid! Please send the correct Key:⤵️",
        "ar": "❌ مفتاح 2FA غير صحيح! يرجى إرسال المفتاح الصحيح:⤵️",
        "hi": "❌ आपकी 2FA Key सही नहीं है! कृपया सही Key दें:⤵️",
    },
    "ig_2fa_code": {
        "bn": "✅ আপনার 2FA কোড তৈরি হয়েছে!\n\n🔢 আপনার 2FA কোড: <code>{code}</code>\n(কোডটির উপর টাচ করলে কপি হয়ে যাবে)\n\nএই কোডটি আপনার ইনস্টাগ্রাম আইডিতে বসিয়ে ভেরিফাই সম্পন্ন করুন। ভেরিফাই শেষ হলে নিচের <b>অ্যাকাউন্ট খোলা শেষ</b> বাটনে ক্লিক করুন।",
        "en": "✅ Your 2FA code is ready!\n\n🔢 Your 2FA code: <code>{code}</code>\n(Tap the code to copy it)\n\nEnter this code in your Instagram account to verify. When done, tap <b>Account setup finished</b> below.",
        "ar": "✅ تم إنشاء رمز 2FA الخاص بك!\n\n🔢 رمز 2FA: <code>{code}</code>\n(اضغط على الرمز لنسخه)\n\nأدخل هذا الرمز في حساب إنستغرام للتحقق. عند الانتهاء اضغط <b>انتهيت من فتح الحساب</b> بالأسفل.",
        "hi": "✅ आपका 2FA कोड तैयार है!\n\n🔢 आपका 2FA कोड: <code>{code}</code>\n(कोड पर टच करके कॉपी करें)\n\nइस कोड को अपने इंस्टाग्राम अकाउंट में डालकर वेरिफाई करें। वेरिफाई होने पर नीचे <b>अकाउंट खोलना पूरा हुआ</b> बटन दबाएँ।",
    },
    "ig_finish_btn": {
        "bn": "✅ অ্যাকাউন্ট খোলা শেষ",
        "en": "✅ Account setup finished",
        "ar": "✅ انتهيت من فتح الحساب",
        "hi": "✅ अकाउंट खोलना पूरा हुआ",
    },
    "ig_need_2fa": {
        "bn": "⚠️ আগে 🔐 2FA Set বাটনে ক্লিক করে 2FA Key দিন, তারপর কাজ শেষ করুন।",
        "en": "⚠️ First tap 🔐 2FA Set and send the 2FA Key, then finish the task.",
        "ar": "⚠️ اضغط أولاً على 🔐 2FA Set وأرسل مفتاح 2FA، ثم أنهِ المهمة.",
        "hi": "⚠️ पहले 🔐 2FA Set दबाकर 2FA Key दें, फिर काम पूरा करें।",
    },
    "ig_done": {
        "bn": "✅ আপনার কাজ সম্পন্ন হয়েছে!\n\nআপনি ২৪ ঘণ্টার ভিতরে আপনার ব্যালেন্সে টাকা পেয়ে যাবেন, যদি কাজটি সঠিকভাবে হয়ে থাকে।",
        "en": "✅ Your task is complete!\n\nIf the task was done correctly, you will receive the money in your balance within 24 hours.",
        "ar": "✅ تم إكمال مهمتك!\n\nإذا تمت المهمة بشكل صحيح ستصلك الأموال في رصيدك خلال 24 ساعة.",
        "hi": "✅ आपका काम पूरा हो गया!\n\nअगर काम सही हुआ है तो 24 घंटे के अंदर पैसे आपके बैलेंस में आ जाएँगे।",
    },
    "fb_account": {
        "bn": "📘 ফেসবুক অ্যাকাউন্টের তথ্য:\n\n👤 First Name: <code>{first}</code>\n👤 Last Name: <code>{last}</code>\n🔑 Password: <code>{pw}</code>\n\nকাজটি সম্পন্ন করতে নিচে <b>UID দিন</b> বাটনে ক্লিক করুন অথবা ফিরে যেতে <b>বাতিল করুন</b> চাপুন।",
        "en": "📘 Facebook account details:\n\n👤 First Name: <code>{first}</code>\n👤 Last Name: <code>{last}</code>\n🔑 Password: <code>{pw}</code>\n\nTo complete the task tap <b>Enter UID</b> below, or tap <b>Cancel</b> to go back.",
        "ar": "📘 بيانات حساب فيسبوك:\n\n👤 First Name: <code>{first}</code>\n👤 Last Name: <code>{last}</code>\n🔑 Password: <code>{pw}</code>\n\nلإكمال المهمة اضغط <b>أدخل UID</b> بالأسفل، أو اضغط <b>إلغاء</b> للرجوع.",
        "hi": "📘 फेसबुक अकाउंट की जानकारी:\n\n👤 First Name: <code>{first}</code>\n👤 Last Name: <code>{last}</code>\n🔑 Password: <code>{pw}</code>\n\nकाम पूरा करने के लिए नीचे <b>UID दें</b> बटन दबाएँ, या वापस जाने के लिए <b>रद्द करें</b> दबाएँ।",
    },
    "uid_btn": {
        "bn": "UID দিন",
        "en": "Enter UID",
        "ar": "أدخل UID",
        "hi": "UID दें",
    },
    "fb_no_active": {
        "bn": "⚠️ আপনার কোনো সক্রিয় ফেসবুক কাজ নেই। আগে কাজ নিন।",
        "en": "⚠️ You have no active Facebook task. Take a task first.",
        "ar": "⚠️ ليس لديك مهمة فيسبوك نشطة. ابدأ مهمة أولًا.",
        "hi": "⚠️ आपका कोई सक्रिय फेसबुक काम नहीं है। पहले काम लें।",
    },
    "fb_ask_uid": {
        "bn": "📝 আপনার ফেসবুক অ্যাকাউন্টের ১৪ থেকে ১৬ সংখ্যার UID-টি দিন:\n(বাতিল করতে /cancel)",
        "en": "📝 Enter the 14 to 16 digit UID of your Facebook account:\n(Send /cancel to cancel)",
        "ar": "📝 أدخل UID حساب فيسبوك المكوّن من 14 إلى 16 رقمًا:\n(أرسل /cancel للإلغاء)",
        "hi": "📝 अपने फेसबुक अकाउंट का 14 से 16 अंकों का UID दें:\n(रद्द करने के लिए /cancel भेजें)",
    },
    "fb_bad_uid": {
        "bn": "⚠️ UID ঠিক নেই! ১৪ থেকে ১৬ সংখ্যার UID দিন (শুধু সংখ্যা):",
        "en": "⚠️ Invalid UID! Enter a 14 to 16 digit UID (numbers only):",
        "ar": "⚠️ UID غير صحيح! أدخل UID من 14 إلى 16 رقمًا (أرقام فقط):",
        "hi": "⚠️ UID सही नहीं है! 14 से 16 अंकों का UID दें (सिर्फ़ संख्या):",
    },
    "fb_ask_cookies": {
        "bn": "🍪 এবার আপনার ফেসবুক অ্যাকাউন্টের Cookies-টি দিন:",
        "en": "🍪 Now enter the Cookies of your Facebook account:",
        "ar": "🍪 الآن أدخل Cookies حساب فيسبوك الخاص بك:",
        "hi": "🍪 अब अपने फेसबुक अकाउंट की Cookies दें:",
    },
    "fb_bad_cookies": {
        "bn": "⚠️ Cookies ঠিক নেই! পুরো Cookies কপি করে দিন:",
        "en": "⚠️ Invalid Cookies! Copy and send the full Cookies:",
        "ar": "⚠️ Cookies غير صحيحة! انسخ Cookies كاملة وأرسلها:",
        "hi": "⚠️ Cookies सही नहीं हैं! पूरी Cookies कॉपी करके भेजें:",
    },
    "fb_submitted": {
        "bn": "✅ আপনার UID এবং Cookies সফলভাবে জমা হয়েছে!\n\nএটি এডমিন প্যানেলে রিভিউতে আছে। সব ঠিক থাকলে ১২-৭২ ঘণ্টার মধ্যে পেমেন্ট আপনার ব্যালেন্সে যুক্ত করে দেওয়া হবে।",
        "en": "✅ Your UID and Cookies were submitted successfully!\n\nIt is under admin review. If everything is correct, payment will be added to your balance within 12-72 hours.",
        "ar": "✅ تم إرسال UID و Cookies بنجاح!\n\nالطلب قيد مراجعة الإدارة. إذا كان كل شيء صحيحًا سيُضاف المبلغ إلى رصيدك خلال 12-72 ساعة.",
        "hi": "✅ आपका UID और Cookies सफलतापूर्वक जमा हो गए!\n\nयह एडमिन की समीक्षा में है। सब सही होने पर 12-72 घंटे में पेमेंट आपके बैलेंस में जुड़ जाएगा।",
    },
    "fb_cancelled": {
        "bn": "❌ কাজটি বাতিল করা হয়েছে। আপনি আগের মেনুতে ফিরে এসেছেন।",
        "en": "❌ Task cancelled. You are back at the previous menu.",
        "ar": "❌ تم إلغاء المهمة. عدت إلى القائمة السابقة.",
        "hi": "❌ काम रद्द कर दिया गया। आप पिछले मेनू में लौट आए हैं।",
    },
    "no_active_task": {
        "bn": "⚠️ আপনার কোনো সক্রিয় কাজ নেই। আগে কাজ নিন।",
        "en": "⚠️ You have no active task. Take a task first.",
        "ar": "⚠️ ليس لديك مهمة نشطة. ابدأ مهمة أولًا.",
        "hi": "⚠️ आपका कोई सक्रिय काम नहीं है। पहले काम लें।",
    },
    "ask_screenshot": {
        "bn": "📸 স্ক্রিনশট জমা দিন:",
        "en": "📸 Submit your screenshot:",
        "ar": "📸 أرسل لقطة الشاشة:",
        "hi": "📸 अपना स्क्रीनशॉट जमा करें:",
    },
    "need_photo": {
        "bn": "দয়া করে স্ক্রিনশট (ছবি) পাঠান:",
        "en": "Please send a screenshot (photo):",
        "ar": "من فضلك أرسل لقطة شاشة (صورة):",
        "hi": "कृपया स्क्रीनशॉट (फ़ोटो) भेजें:",
    },
    "shot_ok": {
        "bn": "🎉 জমা সফল হয়েছে!\n\nআপনার জিমেইল ও স্ক্রিনশট পেন্ডিংয়ে আছে। সর্বোচ্চ ১২ থেকে ৭২ ঘণ্টার ভেতরেই পেমেন্ট পেয়ে যাবেন। ধন্যবাদ! ✨",
        "en": "🎉 Submitted successfully!\n\nYour Gmail and screenshot are pending. You will receive payment within 12 to 72 hours at most. Thank you! ✨",
        "ar": "🎉 تم الإرسال بنجاح!\n\nحساب Gmail ولقطة الشاشة قيد الانتظار. ستصلك الدفعة خلال 12 إلى 72 ساعة كحد أقصى. شكرًا! ✨",
        "hi": "🎉 जमा सफल हुआ!\n\nआपका Gmail और स्क्रीनशॉट पेंडिंग में है। अधिकतम 12 से 72 घंटे में पेमेंट मिल जाएगा। धन्यवाद! ✨",
    },
    "cancelled": {
        "bn": "বাতিল করা হয়েছে।",
        "en": "Cancelled.",
        "ar": "تم الإلغاء.",
        "hi": "रद्द कर दिया गया।",
    },
    "ref_joined": {
        "bn": "👥 আপনার লিংকে নতুন একজন ইউজার জয়েন করেছে! ({name})",
        "en": "👥 A new user joined using your link! ({name})",
        "ar": "👥 انضم مستخدم جديد عبر رابطك! ({name})",
        "hi": "👥 आपके लिंक से एक नया यूज़र जुड़ा है! ({name})",
    },
    "ref_bonus": {
        "bn": "🎉 আপনার সফল রেফারেলের জন্য {amt} টাকা বোনাস যোগ হয়েছে! 💸",
        "en": "🎉 {amt} Taka bonus added for your successful referral! 💸",
        "ar": "🎉 تمت إضافة مكافأة {amt} تاكا مقابل إحالتك الناجحة! 💸",
        "hi": "🎉 आपके सफल रेफरल के लिए {amt} टका बोनस जोड़ा गया! 💸",
    },
    "approved": {
        "bn": "🎉 আপনার কাজটি অনুমোদিত হয়েছে এবং অ্যাকাউন্টে {amt} টাকা যোগ করা হয়েছে!",
        "en": "🎉 Your task was approved and {amt} Taka was added to your account!",
        "ar": "🎉 تمت الموافقة على مهمتك وإضافة {amt} تاكا إلى حسابك!",
        "hi": "🎉 आपका काम मंज़ूर हो गया और आपके अकाउंट में {amt} टका जोड़े गए!",
    },
    "gmail_bad": {
        "bn": "❌😔 দুঃখিত! আপনার জিমেইল অ্যাকাউন্টটি নষ্ট হয়ে গেছে (ব্যবহারের অযোগ্য)। 🚫📧\n\n🔄 নতুন করে সঠিকভাবে কাজ করে আবার জমা দিন। 💪✨",
        "en": "❌😔 Sorry! Your Gmail account is dead (not usable). 🚫📧\n\n🔄 Please do the task again correctly and resubmit. 💪✨",
        "ar": "❌😔 عذرًا! حساب Gmail الخاص بك تالف (غير صالح للاستخدام). 🚫📧\n\n🔄 يرجى تنفيذ المهمة مرة أخرى بشكل صحيح وإعادة الإرسال. 💪✨",
        "hi": "❌😔 क्षमा करें! आपका Gmail अकाउंट खराब हो गया है (इस्तेमाल के लायक नहीं)। 🚫📧\n\n🔄 कृपया काम सही तरीके से दोबारा करके फिर से जमा करें। 💪✨",
    },
    "fb_bad": {
        "bn": "❌😔 দুঃখিত! আপনার ফেসবুক অ্যাকাউন্টটি নষ্ট হয়ে গেছে (ব্যবহারের অযোগ্য)। 🚫📘\n\n🔄 নতুন করে সঠিকভাবে কাজ করে আবার জমা দিন। 💪✨",
        "en": "❌😔 Sorry! Your Facebook account is dead (not usable). 🚫📘\n\n🔄 Please do the task again correctly and resubmit. 💪✨",
        "ar": "❌😔 عذرًا! حساب فيسبوك الخاص بك تالف (غير صالح للاستخدام). 🚫📘\n\n🔄 يرجى تنفيذ المهمة مرة أخرى بشكل صحيح وإعادة الإرسال. 💪✨",
        "hi": "❌😔 क्षमा करें! आपका फेसबुक अकाउंट खराब हो गया है (इस्तेमाल के लायक नहीं)। 🚫📘\n\n🔄 कृपया काम सही तरीके से दोबारा करके फिर से जमा करें। 💪✨",
    },
    "fb_ok": {
        "bn": "✅🎉 অভিনন্দন! আপনার ফেসবুক অ্যাকাউন্টটি সঠিক এবং এডমিনের কাছে পৌঁছে গেছে। 📘👍\n\n👨‍💼 এডমিন চেক করে আপনার ব্যালেন্সে টাকা এড করে দেবে। 💰⏳\n\nধৈর্য ধরে অপেক্ষা করুন। 😊🙏",
        "en": "✅🎉 Congratulations! Your Facebook account is correct and has reached the admin. 📘👍\n\n👨‍💼 The admin will check it and add the money to your balance. 💰⏳\n\nPlease wait patiently. 😊🙏",
        "ar": "✅🎉 تهانينا! حساب فيسبوك الخاص بك صحيح ووصل إلى المشرف. 📘👍\n\n👨‍💼 سيقوم المشرف بالتحقق وإضافة المبلغ إلى رصيدك. 💰⏳\n\nيرجى الانتظار بصبر. 😊🙏",
        "hi": "✅🎉 बधाई हो! आपका फेसबुक अकाउंट सही है और एडमिन के पास पहुँच गया है। 📘👍\n\n👨‍💼 एडमिन जाँच करके आपके बैलेंस में पैसे जोड़ देगा। 💰⏳\n\nकृपया धैर्य रखें। 😊🙏",
    },
    "ig_bad": {
        "bn": "❌😔 দুঃখিত! আপনার ইনস্টাগ্রাম অ্যাকাউন্টটি নষ্ট হয়ে গেছে (ব্যবহারের অযোগ্য)। 🚫📷\n\n🔄 নতুন করে সঠিকভাবে কাজ করে আবার জমা দিন। 💪✨",
        "en": "❌😔 Sorry! Your Instagram account is dead (not usable). 🚫📷\n\n🔄 Please do the task again correctly and resubmit. 💪✨",
        "ar": "❌😔 عذرًا! حساب إنستغرام الخاص بك تالف (غير صالح للاستخدام). 🚫📷\n\n🔄 يرجى تنفيذ المهمة مرة أخرى بشكل صحيح وإعادة الإرسال. 💪✨",
        "hi": "❌😔 क्षमा करें! आपका इंस्टाग्राम अकाउंट खराब हो गया है (इस्तेमाल के लायक नहीं)। 🚫📷\n\n🔄 कृपया काम सही तरीके से दोबारा करके फिर से जमा करें। 💪✨",
    },
    "ig_ok": {
        "bn": "✅🎉 অভিনন্দন! আপনার ইনস্টাগ্রাম অ্যাকাউন্টটি সঠিক এবং এডমিনের কাছে পৌঁছে গেছে। 📷👍\n\n👨‍💼 এডমিন চেক করে আপনার ব্যালেন্সে টাকা এড করে দেবে। 💰⏳\n\nধৈর্য ধরে অপেক্ষা করুন। 😊🙏",
        "en": "✅🎉 Congratulations! Your Instagram account is correct and has reached the admin. 📷👍\n\n👨‍💼 The admin will check it and add the money to your balance. 💰⏳\n\nPlease wait patiently. 😊🙏",
        "ar": "✅🎉 تهانينا! حساب إنستغرام الخاص بك صحيح ووصل إلى المشرف. 📷👍\n\n👨‍💼 سيقوم المشرف بالتحقق وإضافة المبلغ إلى رصيدك. 💰⏳\n\nيرجى الانتظار بصبر. 😊🙏",
        "hi": "✅🎉 बधाई हो! आपका इंस्टाग्राम अकाउंट सही है और एडमिन के पास पहुँच गया है। 📷👍\n\n👨‍💼 एडमिन जाँच करके आपके बैलेंस में पैसे जोड़ देगा। 💰⏳\n\nकृपया धैर्य रखें। 😊🙏",
    },
    "gmail_ok": {
        "bn": "✅🎉 অভিনন্দন! আপনার জিমেইল অ্যাকাউন্টটি সঠিক এবং এডমিনের কাছে পৌঁছে গেছে। 📧👍\n\n👨‍💼 এডমিন চেক করে আপনার ব্যালেন্সে টাকা এড করে দেবে। 💰⏳\n\nধৈর্য ধরে অপেক্ষা করুন। 😊🙏",
        "en": "✅🎉 Congratulations! Your Gmail account is correct and has reached the admin. 📧👍\n\n👨‍💼 The admin will check it and add the money to your balance. 💰⏳\n\nPlease wait patiently. 😊🙏",
        "ar": "✅🎉 تهانينا! حساب Gmail الخاص بك صحيح ووصل إلى المشرف. 📧👍\n\n👨‍💼 سيقوم المشرف بالتحقق وإضافة المبلغ إلى رصيدك. 💰⏳\n\nيرجى الانتظار بصبر. 😊🙏",
        "hi": "✅🎉 बधाई हो! आपका Gmail अकाउंट सही है और एडमिन के पास पहुँच गया है। 📧👍\n\n👨‍💼 एडमिन जाँच करके आपके बैलेंस में पैसे जोड़ देगा। 💰⏳\n\nकृपया धैर्य रखें। 😊🙏",
    },
    "task_approved": {
        "bn": "💎 {x} এপ্রুভ হয়েছে: +{amt} BDT😄",
        "en": "💎 {x} approved: +{amt} BDT😄",
        "ar": "💎 {x} تمت الموافقة: +{amt} BDT😄",
        "hi": "💎 {x} अप्रूव हुआ: +{amt} BDT😄",
    },
    "tasks_busy": {
        "bn": "⏳ এই মুহূর্তে সব কাজ অন্য ইউজাররা করছে। কিছুক্ষণ পর আবার চেষ্টা করুন।",
        "en": "⏳ All tasks are being worked on by other users right now. Please try again shortly.",
        "ar": "⏳ جميع المهام يعمل عليها مستخدمون آخرون حاليًا. حاول مرة أخرى بعد قليل.",
        "hi": "⏳ अभी सभी काम दूसरे यूज़र कर रहे हैं। थोड़ी देर बाद फिर कोशिश करें।",
    },
    "refund": {
        "bn": "💸✅ আপনার {amt} টাকা ফেরত দেওয়া হয়েছে! 🎉 ব্যালেন্সে যোগ হয়ে গেছে, চেক করে নিন। 😊💰",
        "en": "💸✅ Your {amt} Taka has been refunded! 🎉 It has been added to your balance, please check. 😊💰",
        "ar": "💸✅ تمت إعادة {amt} تاكا إليك! 🎉 تمت إضافتها إلى رصيدك، يرجى التحقق. 😊💰",
        "hi": "💸✅ आपके {amt} टका वापस कर दिए गए हैं! 🎉 बैलेंस में जोड़ दिए गए हैं, कृपया चेक करें। 😊💰",
    },
    "cut": {
        "bn": "⚠️ আপনার অ্যাকাউন্ট থেকে {amt} টাকা কেটে নেওয়া হয়েছে।",
        "en": "⚠️ {amt} Taka was deducted from your account.",
        "ar": "⚠️ تم خصم {amt} تاكا من حسابك.",
        "hi": "⚠️ आपके अकाउंट से {amt} टका काटे गए हैं।",
    },
    "late_bad_gmail": {
        "bn": "⚠️😔 দুঃখিত! আপনার আগে সম্পূর্ণ হওয়া জিমেইল অ্যাকাউন্টটি পরে নষ্ট হয়ে গেছে (ব্যবহারের অযোগ্য)। 🚫\n\n📉 সেই কাজটি আপনার হিসাব থেকে বাদ দেওয়া হয়েছে।",
        "en": "⚠️😔 Sorry! The Gmail account you completed earlier has since become dead (not usable). 🚫\n\n📉 That task has been removed from your count.",
        "ar": "⚠️😔 عذرًا! حساب Gmail الذي أكملته سابقًا أصبح تالفًا (غير صالح للاستخدام). 🚫\n\n📉 تمت إزالة تلك المهمة من حسابك.",
        "hi": "⚠️😔 क्षमा करें! आपका पहले पूरा हुआ Gmail अकाउंट बाद में खराब हो गया है (इस्तेमाल के लायक नहीं)। 🚫\n\n📉 वह काम आपके हिसाब से हटा दिया गया है।",
    },
    "late_bad_fb": {
        "bn": "⚠️😔 দুঃখিত! আপনার আগে সম্পূর্ণ হওয়া ফেসবুক অ্যাকাউন্টটি পরে নষ্ট হয়ে গেছে (ব্যবহারের অযোগ্য)। 🚫\n\n📉 সেই কাজটি আপনার হিসাব থেকে বাদ দেওয়া হয়েছে।",
        "en": "⚠️😔 Sorry! The Facebook account you completed earlier has since become dead (not usable). 🚫\n\n📉 That task has been removed from your count.",
        "ar": "⚠️😔 عذرًا! حساب فيسبوك الذي أكملته سابقًا أصبح تالفًا (غير صالح للاستخدام). 🚫\n\n📉 تمت إزالة تلك المهمة من حسابك.",
        "hi": "⚠️😔 क्षमा करें! आपका पहले पूरा हुआ फेसबुक अकाउंट बाद में खराब हो गया है (इस्तेमाल के लायक नहीं)। 🚫\n\n📉 वह काम आपके हिसाब से हटा दिया गया है।",
    },
    "late_bad_ig": {
        "bn": "⚠️😔 দুঃখিত! আপনার আগে সম্পূর্ণ হওয়া ইনস্টাগ্রাম অ্যাকাউন্টটি পরে নষ্ট হয়ে গেছে (ব্যবহারের অযোগ্য)। 🚫\n\n📉 সেই কাজটি আপনার হিসাব থেকে বাদ দেওয়া হয়েছে।",
        "en": "⚠️😔 Sorry! The Instagram account you completed earlier has since become dead (not usable). 🚫\n\n📉 That task has been removed from your count.",
        "ar": "⚠️😔 عذرًا! حساب إنستغرام الذي أكملته سابقًا أصبح تالفًا (غير صالح للاستخدام). 🚫\n\n📉 تمت إزالة تلك المهمة من حسابك.",
        "hi": "⚠️😔 क्षमा करें! आपका पहले पूरा हुआ इंस्टाग्राम अकाउंट बाद में खराब हो गया है (इस्तेमाल के लायक नहीं)। 🚫\n\n📉 वह काम आपके हिसाब से हटा दिया गया है।",
    },
    "late_bad_cut": {
        "bn": "💸 কাটা হয়েছে: {amt} টাকা",
        "en": "💸 Deducted: {amt} Taka",
        "ar": "💸 تم الخصم: {amt} تاكا",
        "hi": "💸 काटे गए: {amt} टका",
    },
    "bad_acc_fb": {
        "bn": "🆔 নষ্ট ফেসবুক অ্যাকাউন্টের UID: {x}",
        "en": "🆔 Dead Facebook account UID: {x}",
        "ar": "🆔 معرّف حساب فيسبوك التالف: {x}",
        "hi": "🆔 खराब फेसबुक अकाउंट का UID: {x}",
    },
    "bad_acc_gmail": {
        "bn": "📧 নষ্ট জিমেইল: {x}",
        "en": "📧 Dead Gmail: {x}",
        "ar": "📧 حساب Gmail التالف: {x}",
        "hi": "📧 खराब Gmail: {x}",
    },
    "bad_acc_ig": {
        "bn": "📷 নষ্ট ইনস্টাগ্রাম ইউজারনেম: {x}",
        "en": "📷 Dead Instagram username: {x}",
        "ar": "📷 اسم مستخدم إنستغرام التالف: {x}",
        "hi": "📷 खराब इंस्टाग्राम यूज़रनेम: {x}",
    },
    "balance": {
        "bn": "💵 আপনার ব্যালেন্স\n━━━━━━━━━━━━━━━━━━━━━━\n💵 ব্যালেন্স: {balance} BDT\n💸 পেন্ডিং (উইথড্র): {wd_pending} BDT\n💰 Total Income: {income} BDT\n━━━━━━━━━━━━━━━━━━━━━━\n✅ সম্পন্ন কাজ: {completed} টি\n⏳ রিভিউতে আছে: {pending} টি",
        "en": "💵 Your Balance\n━━━━━━━━━━━━━━━━━━━━━━\n💵 Balance: {balance} BDT\n💸 Pending (Withdraw): {wd_pending} BDT\n💰 Total Income: {income} BDT\n━━━━━━━━━━━━━━━━━━━━━━\n✅ Completed tasks: {completed}\n⏳ Under review: {pending}",
        "ar": "💵 رصيدك\n━━━━━━━━━━━━━━━━━━━━━━\n💵 الرصيد: {balance} BDT\n💸 قيد السحب: {wd_pending} BDT\n💰 إجمالي الدخل: {income} BDT\n━━━━━━━━━━━━━━━━━━━━━━\n✅ المهام المكتملة: {completed}\n⏳ قيد المراجعة: {pending}",
        "hi": "💵 आपका बैलेंस\n━━━━━━━━━━━━━━━━━━━━━━\n💵 बैलेंस: {balance} BDT\n💸 पेंडिंग (निकासी): {wd_pending} BDT\n💰 कुल आय: {income} BDT\n━━━━━━━━━━━━━━━━━━━━━━\n✅ पूरे किए गए काम: {completed}\n⏳ रिव्यू में: {pending}",
    },
    "profile": {
        "bn": "👤 আমার প্রোফাইল ও ইতিহাস\n━━━━━━━━━━━━━━━━━━━━━━\n🆔 আইডি: {uid}\n📅 জয়েন: {joined}\n━━━━━━━━━━━━━━━━━━━━━━\n📋 কাজের হিসাব\n• মোট কাজ: {total} টি\n• ✅ অনুমোদিত: {ok} টি\n• ❌ রিজেক্টেড: {bad} টি\n• ⏳ পেন্ডিং: {pend} টি\n━━━━━━━━━━━━━━━━━━━━━━\n💰 টাকার হিসাব\n• মোট আয়: {income} BDT\n• 💵 বর্তমান ব্যালেন্স: {balance} BDT\n• ✅ উইথড্র পেয়েছেন: {withdrawn} BDT\n• 💸 উইথড্র পেন্ডিং: {wd_pending} BDT\n━━━━━━━━━━━━━━━━━━━━━━\n{history}",
        "en": "👤 My Profile & History\n━━━━━━━━━━━━━━━━━━━━━━\n🆔 ID: {uid}\n📅 Joined: {joined}\n━━━━━━━━━━━━━━━━━━━━━━\n📋 Tasks\n• Total tasks: {total}\n• ✅ Approved: {ok}\n• ❌ Rejected: {bad}\n• ⏳ Pending: {pend}\n━━━━━━━━━━━━━━━━━━━━━━\n💰 Money\n• Total income: {income} BDT\n• 💵 Current balance: {balance} BDT\n• ✅ Withdrawn (paid): {withdrawn} BDT\n• 💸 Withdraw pending: {wd_pending} BDT\n━━━━━━━━━━━━━━━━━━━━━━\n{history}",
        "ar": "👤 ملفي الشخصي وسجلي\n━━━━━━━━━━━━━━━━━━━━━━\n🆔 المعرّف: {uid}\n📅 تاريخ الانضمام: {joined}\n━━━━━━━━━━━━━━━━━━━━━━\n📋 المهام\n• إجمالي المهام: {total}\n• ✅ المقبولة: {ok}\n• ❌ المرفوضة: {bad}\n• ⏳ قيد المراجعة: {pend}\n━━━━━━━━━━━━━━━━━━━━━━\n💰 الأموال\n• إجمالي الدخل: {income} BDT\n• 💵 الرصيد الحالي: {balance} BDT\n• ✅ تم سحبه: {withdrawn} BDT\n• 💸 سحب قيد الانتظار: {wd_pending} BDT\n━━━━━━━━━━━━━━━━━━━━━━\n{history}",
        "hi": "👤 मेरी प्रोफाइल और इतिहास\n━━━━━━━━━━━━━━━━━━━━━━\n🆔 आईडी: {uid}\n📅 जुड़े: {joined}\n━━━━━━━━━━━━━━━━━━━━━━\n📋 काम का हिसाब\n• कुल काम: {total}\n• ✅ मंज़ूर: {ok}\n• ❌ रिजेक्ट: {bad}\n• ⏳ पेंडिंग: {pend}\n━━━━━━━━━━━━━━━━━━━━━━\n💰 पैसे का हिसाब\n• कुल आय: {income} BDT\n• 💵 मौजूदा बैलेंस: {balance} BDT\n• ✅ निकासी मिली: {withdrawn} BDT\n• 💸 निकासी पेंडिंग: {wd_pending} BDT\n━━━━━━━━━━━━━━━━━━━━━━\n{history}",
    },
    "profile_h_tasks": {
        "bn": "🕘 সাম্প্রতিক কাজ (শেষ {n}টি)",
        "en": "🕘 Recent tasks (last {n})",
        "ar": "🕘 آخر المهام (آخر {n})",
        "hi": "🕘 हाल के काम (आखिरी {n})",
    },
    "profile_h_wd": {
        "bn": "💸 সাম্প্রতিক উইথড্র (শেষ {n}টি)",
        "en": "💸 Recent withdrawals (last {n})",
        "ar": "💸 آخر عمليات السحب (آخر {n})",
        "hi": "💸 हाल की निकासी (आखिरी {n})",
    },
    "profile_none": {
        "bn": "এখনো কিছু নেই",
        "en": "Nothing yet",
        "ar": "لا شيء بعد",
        "hi": "अभी कुछ नहीं",
    },
    "profile_legend": {
        "bn": "⏳ পেন্ডিং  ✅ অনুমোদিত/পেমেন্ট হয়েছে  ❌ রিজেক্টেড/বাতিল",
        "en": "⏳ Pending  ✅ Approved/Paid  ❌ Rejected/Cancelled",
        "ar": "⏳ قيد الانتظار  ✅ مقبول/مدفوع  ❌ مرفوض/ملغى",
        "hi": "⏳ पेंडिंग  ✅ मंज़ूर/पेमेंट हुआ  ❌ रिजेक्ट/रद्द",
    },
    "nudge_active": {
        "bn": "🌟 {name}, আপনি আমাদের একজন সক্রিয় সদস্য!\n\nআপনার পরিশ্রমের জন্য ধন্যবাদ 💚\n\nআজও আরও কাজ জমা দিন — যত বেশি কাজ, তত বেশি ইনকাম! প্রতিটি জিমেইলে এখন পাচ্ছেন {price} টাকা 💸\n\n📝 মেনু থেকে \"কাজ\" চেপে এখনই শুরু করুন। আর বন্ধুদের রেফার করে বাড়তি আয় করুন 🎁",
        "en": "🌟 {name}, you're one of our most active members!\n\nThank you for your hard work 💚\n\nSubmit even more tasks today — the more you work, the more you earn! You now get {price} Taka for every Gmail 💸\n\n📝 Tap \"Tasks\" in the menu to start right now, and refer friends for extra income 🎁",
        "ar": "🌟 {name}، أنت من أعضائنا النشطين!\n\nشكراً لجهودك 💚\n\nقدّم المزيد من المهام اليوم — كلما عملت أكثر ربحت أكثر! تحصل الآن على {price} تاكا مقابل كل Gmail 💸\n\n📝 اضغط \"المهام\" من القائمة وابدأ الآن، وادعُ أصدقاءك لتربح أكثر 🎁",
        "hi": "🌟 {name}, आप हमारे सक्रिय सदस्य हैं!\n\nआपकी मेहनत के लिए धन्यवाद 💚\n\nआज और काम जमा करें — जितना ज़्यादा काम, उतनी ज़्यादा कमाई! अब हर Gmail पर {price} टका मिल रहे हैं 💸\n\n📝 मेनू से \"काम\" दबाकर अभी शुरू करें, और दोस्तों को रेफर करके अतिरिक्त कमाएँ 🎁",
    },
    "nudge_inactive": {
        "bn": "👋 {name}, আপনাকে মিস করছি!\n\nআপনার জন্য নতুন কাজ প্রস্তুত আছে 😊\n\n💸 প্রতিটি জিমেইলের জন্য পাবেন {price} টাকা — কাজ করুন, তারপর সহজেই উইথড্র নিন।\n\n📝 মেনু থেকে \"কাজ\" চেপে আজই ফিরে আসুন!",
        "en": "👋 {name}, we miss you!\n\nNew tasks are ready for you 😊\n\n💸 Earn {price} Taka for every Gmail — do the tasks, then withdraw easily.\n\n📝 Tap \"Tasks\" in the menu and come back today!",
        "ar": "👋 {name}، اشتقنا إليك!\n\nهناك مهام جديدة بانتظارك 😊\n\n💸 اربح {price} تاكا عن كل Gmail — أنجز المهام ثم اسحب أرباحك بسهولة.\n\n📝 اضغط \"المهام\" من القائمة وعُد اليوم!",
        "hi": "👋 {name}, हमें आपकी याद आ रही है!\n\nआपके लिए नए काम तैयार हैं 😊\n\n💸 हर Gmail पर {price} टका पाएँ — काम करें, फिर आसानी से निकासी लें।\n\n📝 मेनू से \"काम\" दबाकर आज ही लौट आएँ!",
    },
    "nudge_balance": {
        "bn": "💰 আপনার ব্যালেন্সে এখন {balance} টাকা আছে।",
        "en": "💰 You currently have {balance} Taka in your balance.",
        "ar": "💰 رصيدك الحالي {balance} تاكا.",
        "hi": "💰 आपके बैलेंस में अभी {balance} टका है।",
    },
    "nudge_friend": {"bn": "বন্ধু", "en": "Friend", "ar": "صديقي", "hi": "दोस्त"},
    "wd_title": {
        "bn": "💸 টাকা উত্তোলন",
        "en": "💸 Withdraw",
        "ar": "💸 سحب الأموال",
        "hi": "💸 पैसे निकालें",
    },
    "wd_min_word": {
        "bn": "সর্বনিম্ন",
        "en": "Minimum",
        "ar": "الحد الأدنى",
        "hi": "न्यूनतम",
    },
    "wd_menu_hint": {
        "bn": "👇 নিচের বাটন থেকে মাধ্যম বেছে নিন\n(বন্ধনীর সংখ্যা = চার্জ, উত্তোলনের টাকা থেকে কাটা হবে)",
        "en": "👇 Choose a method from the buttons below\n(number in brackets = fee, deducted from the withdrawn amount)",
        "ar": "👇 اختر الطريقة من الأزرار أدناه\n(الرقم بين القوسين = الرسوم، تُخصم من المبلغ المسحوب)",
        "hi": "👇 नीचे के बटन से तरीका चुनें\n(ब्रैकेट की संख्या = चार्ज, निकासी की रकम से कटेगा)",
    },
    "wd_min_err2": {
        "bn": "❌ এই মাধ্যমে সর্বনিম্ন {min} উত্তোলন করা যায়।\n💵 আপনার ব্যালেন্স: {bal} BDT — পর্যাপ্ত নয়।",
        "en": "❌ Minimum withdrawal for this method is {min}.\n💵 Your balance: {bal} BDT — not enough.",
        "ar": "❌ الحد الأدنى للسحب بهذه الطريقة {min}.\n💵 رصيدك: {bal} BDT — غير كافٍ.",
        "hi": "❌ इस तरीके से न्यूनतम निकासी {min} है।\n💵 आपका बैलेंस: {bal} BDT — पर्याप्त नहीं।",
    },
    "wd_min_again2": {
        "bn": "❌ সর্বনিম্ন {min} উত্তোলন করতে হবে। আবার লিখুন:",
        "en": "❌ Minimum withdrawal is {min}. Enter again:",
        "ar": "❌ الحد الأدنى للسحب {min}. اكتب مرة أخرى:",
        "hi": "❌ न्यूनतम निकासी {min} है। फिर से लिखें:",
    },
    "wd_ok2": {
        "bn": "✅ উইথড্র রিকোয়েস্ট জমা হয়েছে!\n\n💸 পরিমাণ: {amt} BDT\n➖ চার্জ: {fee}\n✅ আপনি পাবেন: {net}\n\n⏳ রিভিউয়ের পর পেমেন্ট করা হবে।",
        "en": "✅ Withdrawal request submitted!\n\n💸 Amount: {amt} BDT\n➖ Fee: {fee}\n✅ You will receive: {net}\n\n⏳ Payment will be sent after review.",
        "ar": "✅ تم إرسال طلب السحب!\n\n💸 المبلغ: {amt} BDT\n➖ الرسوم: {fee}\n✅ ستستلم: {net}\n\n⏳ سيتم الدفع بعد المراجعة.",
        "hi": "✅ निकासी का अनुरोध जमा हो गया!\n\n💸 रकम: {amt} BDT\n➖ चार्ज: {fee}\n✅ आपको मिलेगा: {net}\n\n⏳ रिव्यू के बाद पेमेंट किया जाएगा।",
    },
    "wd_paid": {
        "bn": "✅ আপনার {amt} BDT উইথড্র পেমেন্ট সম্পন্ন হয়েছে! 🎉",
        "en": "✅ Your {amt} BDT withdrawal has been paid! 🎉",
        "ar": "✅ تم دفع سحبك بقيمة {amt} BDT! 🎉",
        "hi": "✅ आपकी {amt} BDT की निकासी का पेमेंट हो गया है! 🎉",
    },
    "wd_rejected": {
        "bn": "❌ আপনার {amt} BDT উইথড্র রিকোয়েস্ট বাতিল হয়েছে। টাকা আপনার ব্যালেন্সে ফেরত দেওয়া হয়েছে। 💵",
        "en": "❌ Your {amt} BDT withdrawal request was cancelled. The amount has been returned to your balance. 💵",
        "ar": "❌ تم إلغاء طلب سحبك بقيمة {amt} BDT. أُعيد المبلغ إلى رصيدك. 💵",
        "hi": "❌ आपकी {amt} BDT की निकासी का अनुरोध रद्द हो गया। रकम आपके बैलेंस में वापस कर दी गई है। 💵",
    },
    "join_title": {
        "bn": "📢 আমাদের টেলিগ্রাম চ্যানেলে জয়েন হোন",
        "en": "📢 Join our Telegram channel",
        "ar": "📢 انضم إلى قناتنا على تيليجرام",
        "hi": "📢 हमारे टेलीग्राम चैनल से जुड़ें",
    },
    "join_btn_channel": {
        "bn": "📢 চ্যানেলে জয়েন করুন",
        "en": "📢 Join Channel",
        "ar": "📢 انضم إلى القناة",
        "hi": "📢 चैनल जॉइन करें",
    },
    "join_btn_verify": {
        "bn": "✅ ভেরিফাই",
        "en": "✅ Verify",
        "ar": "✅ تحقق",
        "hi": "✅ वेरिफाई",
    },
    "left_channel": {
        "bn": "⚠️ আপনি আমাদের চ্যানেল থেকে বের হয়ে গেছেন। আবার জয়েন না করলে মেনু অপশন আসবে না।",
        "en": "⚠️ You left our channel. The menu will not be available until you join again.",
        "ar": "⚠️ لقد غادرت قناتنا. لن تظهر القائمة حتى تنضم مرة أخرى.",
        "hi": "⚠️ आपने हमारा चैनल छोड़ दिया है। दोबारा जुड़े बिना मेनू नहीं दिखेगा।",
    },
    "join_not_yet": {
        "bn": "⚠️ আগে দুইটা চ্যানেলেই জয়েন করুন, তারপর ✅ ভেরিফাই চাপুন।",
        "en": "⚠️ Please join both channels first, then tap ✅ Verify.",
        "ar": "⚠️ انضم إلى القناتين أولاً ثم اضغط ✅ تحقق.",
        "hi": "⚠️ पहले दोनों चैनल जॉइन करें, फिर ✅ वेरिफाई दबाएँ।",
    },
    "join_check_fail": {
        "bn": "⚠️ এখন জয়েন চেক করা যাচ্ছে না, একটু পরে আবার চেষ্টা করুন।",
        "en": "⚠️ Cannot check the channel right now. Please try again shortly.",
        "ar": "⚠️ لا يمكن التحقق الآن. حاول مرة أخرى بعد قليل.",
        "hi": "⚠️ अभी चैनल चेक नहीं हो पा रहा। थोड़ी देर बाद फिर कोशिश करें।",
    },
    "join_bonus": {
        "bn": "🎉 জয়েনিং বোনাস: +{amt} BDT যুক্ত হয়েছে!",
        "en": "🎉 Joining bonus: +{amt} BDT added!",
        "ar": "🎉 مكافأة الانضمام: +{amt} BDT تمت إضافتها!",
        "hi": "🎉 जॉइनिंग बोनस: +{amt} BDT जुड़ गया!",
    },
    "join_ok": {
        "bn": "✅ ধন্যবাদ! আপনি সফলভাবে জয়েন করেছেন।\nএখন নিচের মেনু ব্যবহার করুন 👇",
        "en": "✅ Thank you! You have joined successfully.\nUse the menu below 👇",
        "ar": "✅ شكرًا! لقد انضممت بنجاح.\nاستخدم القائمة أدناه 👇",
        "hi": "✅ धन्यवाद! आपने सफलतापूर्वक जॉइन कर लिया।\nअब नीचे का मेनू इस्तेमाल करें 👇",
    },
    "share_btn": {
        "bn": "📤 শেয়ার করুন",
        "en": "📤 Share",
        "ar": "📤 مشاركة",
        "hi": "📤 शेयर करें",
    },
    "share_text": {
        "bn": "🎁 এই বটে কাজ করে ঘরে বসে ইনকাম করুন! আমার লিংক দিয়ে জয়েন করুন 👇",
        "en": "🎁 Earn money from home with this bot! Join using my link 👇",
        "ar": "🎁 اربح المال من المنزل مع هذا البوت! انضم عبر رابطي 👇",
        "hi": "🎁 इस बॉट से घर बैठे कमाएँ! मेरे लिंक से जुड़ें 👇",
    },
    "rejected_gmail": {
        "bn": "❌ আপনার জিমেইল কাজটি বাতিল করা হয়েছে।",
        "en": "❌ Your Gmail task was rejected.",
        "ar": "❌ تم رفض مهمة Gmail الخاصة بك.",
        "hi": "❌ आपका Gmail काम रद्द कर दिया गया है।",
    },
    "rejected_fb": {
        "bn": "❌ আপনার ফেসবুক কাজটি বাতিল করা হয়েছে।",
        "en": "❌ Your Facebook task was rejected.",
        "ar": "❌ تم رفض مهمة فيسبوك الخاصة بك.",
        "hi": "❌ आपका फेसबुक काम रद्द कर दिया गया है।",
    },
    "rejected_ig": {
        "bn": "❌ আপনার ইনস্টাগ্রাম কাজটি বাতিল করা হয়েছে।",
        "en": "❌ Your Instagram task was rejected.",
        "ar": "❌ تم رفض مهمة إنستغرام الخاصة بك.",
        "hi": "❌ आपका इंस्टाग्राम काम रद्द कर दिया गया है।",
    },
    "blocked": {
        "bn": "🚫 আপনাকে এই বট ব্যবহার থেকে ব্লক করা হয়েছে।",
        "en": "🚫 You have been blocked from using this bot.",
        "ar": "🚫 تم حظرك من استخدام هذا البوت.",
        "hi": "🚫 आपको इस बॉट का उपयोग करने से ब्लॉक कर दिया गया है।",
    },
    "unblocked": {
        "bn": "✅ আপনাকে আনব্লক করা হয়েছে, আপনি আবার বট ব্যবহার করতে পারবেন।",
        "en": "✅ You have been unblocked. You can use the bot again.",
        "ar": "✅ تم رفع الحظر عنك. يمكنك استخدام البوت مرة أخرى.",
        "hi": "✅ आपको अनब्लॉक कर दिया गया है। आप फिर से बॉट इस्तेमाल कर सकते हैं।",
    },
    "online": {
        "bn": "🔔 বট অনলাইনে আছে! কাজ শুরু করুন।",
        "en": "🔔 The bot is online! Start working.",
        "ar": "🔔 البوت متصل الآن! ابدأ العمل.",
        "hi": "🔔 बॉट ऑनलाइन है! काम शुरू करें।",
    },
    "notice": {
        "bn": "📢 নোটিশ:\n\n{text}",
        "en": "📢 Notice:\n\n{text}",
        "ar": "📢 إشعار:\n\n{text}",
        "hi": "📢 सूचना:\n\n{text}",
    },
    "admin_msg": {
        "bn": "📩 এডমিনের মেসেজ:\n\n{text}",
        "en": "📩 Message from admin:\n\n{text}",
        "ar": "📩 رسالة من الإدارة:\n\n{text}",
        "hi": "📩 एडमिन का संदेश:\n\n{text}",
    },
    "ai_msg": {
        "bn": "Ai মেসেজ ⚡\n\n{text}",
        "en": "Ai Message ⚡\n\n{text}",
        "ar": "رسالة Ai ⚡\n\n{text}",
        "hi": "Ai संदेश ⚡\n\n{text}",
    },
    "choose_lang": {
        "bn": "ভাষা নির্বাচন করুন / Select language:",
        "en": "ভাষা নির্বাচন করুন / Select language:",
        "ar": "ভাষা নির্বাচন করুন / Select language:",
        "hi": "ভাষা নির্বাচন করুন / Select language:",
    },
}

TR.update({
    "og_ask_email": {
        "bn": "📧 পুরাতন Gmail  কাজ ({price}৳)\n\n👉 আপনার জিমেইল এড্রেস দিন:",
        "en": "📧 Old Gmail Task ({price}৳)\n\n👉 Enter your Gmail address:",
    },
    "og_bad_email": {
        "bn": "⚠️ সঠিক জিমেইল এড্রেস দিন (যেমন: example@gmail.com):",
        "en": "⚠️ Please enter a valid Gmail address (e.g. example@gmail.com):",
    },
    "og_dup": {
        "bn": "⚠️ এই জিমেইলটি আপনি আগেই জমা দিয়েছেন। অন্য একটি জিমেইল দিন:",
        "en": "⚠️ You have already submitted this Gmail. Please enter a different one:",
    },
    "og_ask_pass": {
        "bn": "📧 {email}\n\n🔑 জিমেইল পাসওয়ার্ড দিন:",
        "en": "📧 {email}\n\n🔑 Enter the Gmail password:",
    },
    "og_ready": {
        "bn": "📧 জিমেইল: {email}\n🔑 পাসওয়ার্ড: {pw}\n\n👇 সব ঠিক থাকলে নিচের 📥 জমা দিন বাটনে চাপ দিন।",
        "en": "📧 Gmail: {email}\n🔑 Password: {pw}\n\n👇 If everything is correct, tap 📥 Submit below.",
    },
    "og_submitted": {
        "bn": "🎉 আপনার জিমেইলটি সফলভাবে সাবমিট হয়েছে!\n\n💸 ৫০% টাকা ➜ ৩ দিন পর\n💰 বাকি ৫০% টাকা ➜ ৬ দিন পর\n\n✅ যাচাইয়ে সব ঠিক থাকলে ব্যালেন্সে যোগ হবে।\n🙏 ধন্যবাদ! ✨",
        "en": "🎉 Your Gmail has been submitted!\n\n💸 50% of the payment ➜ after 3 days\n💰 Remaining 50% ➜ after 6 days\n\n✅ It will be added to your balance if the check passes.\n🙏 Thank you! ✨",
    },
    "og_remove_warn": {
        "bn": "⚠️🚨 <b>গুরুত্বপূর্ণ নির্দেশনা</b> 🚨⚠️\n\n📱 আপনার ফোন থেকে এই জিমেইল অ্যাকাউন্টটি <b>এখনই রিমুভ করে দিন</b> ❗\n\n📧 জিমেইল: {email}\n\n❌ রিমুভ না করলে আপনি <b>কোনো টাকা পাবেন না</b> 💸🚫\n\n✅ রিমুভ করার নিয়ম:\n⚙️ ফোনের Settings → 👤 Accounts / Passwords & accounts\n📧 জিমেইলটি বেছে নিন → 🗑️ Remove account\n\n🙏 নিয়ম মেনে চলুন, দ্রুত টাকা বুঝে নিন 😊✨",
        "en": "⚠️🚨 <b>Important Notice</b> 🚨⚠️\n\n📱 <b>Remove this Gmail account from your phone right now</b> ❗\n\n📧 Gmail: {email}\n\n❌ If you do not remove it, you will <b>not get paid</b> 💸🚫\n\n✅ How to remove:\n⚙️ Phone Settings → 👤 Accounts / Passwords & accounts\n📧 Select the Gmail → 🗑️ Remove account\n\n🙏 Please follow the rule and get your payment quickly 😊✨",
    },
    "og_advance": {
        "bn": "💸🎉 অভিনন্দন! আপনার পুরাতন জিমেইল কাজটি সম্পন্ন হয়েছে! ✅\n\n📧 জিমেইল: {email}\n\n💰 তাই এখন 50% টাকা ({amt} টাকা) আপনার ব্যালেন্সে এড করা হয়েছে 😍\n\n🔎 বাকি টাকা এডমিন জিমেইলটি পরীক্ষা করে ঠিক থাকলে অ্যাড করে দিবে ✔️\n⏳ বাকি টাকা জমার ৬ দিন পর\n\n🙏 একটু ধৈর্য ধরুন, ধন্যবাদ! ✨",
        "en": "💸🎉 Congratulations! Your old Gmail task is done! ✅\n\n📧 Gmail: {email}\n\n💰 50% of the payment ({amt} Taka) has been added to your balance 😍\n\n🔎 The admin will check the Gmail and add the rest if everything is fine ✔️\n⏳ The rest comes 6 days after submission\n\n🙏 Please be patient, thank you! ✨",
    },
    "og_final": {
        "bn": "🎊🥳 অভিনন্দন!\n\n✅ এডমিনের পরীক্ষায় আপনার জিমেইলটি পাস করেছে 📧🏆\n\n📧 জিমেইল: {email}\n💰 তাই আপনাকে বাকি টাকা ({amt} টাকা) দেওয়া হল 🎁\n\n💵 এই কাজ থেকে মোট পেয়েছেন {total} টাকা 😍\n\n🙏 আপনার সাথে কাজ করে ভালো লাগলো, আবার কাজ করুন! ✨",
        "en": "🎊🥳 Congratulations!\n\n✅ Your Gmail passed the admin's check 📧🏆\n\n📧 Gmail: {email}\n💰 So the remaining payment ({amt} Taka) has been given to you 🎁\n\n💵 Total received for this task: {total} Taka 😍\n\n🙏 It was great working with you, come back for more! ✨",
    },
})


TR.update({
    "tt_bad": {"bn": "❌😔 দুঃখিত! আপনার TikTok অ্যাকাউন্টটি নষ্ট হয়ে গেছে (ব্যবহারের অযোগ্য)। 🚫\n\n🔄 «নতুন Tiktok» চেপে নতুন করে সঠিকভাবে কাজ করে আবার জমা দিন। 💪"},
    "rejected_tt": {"bn": "❌ আপনার TikTok কাজটি বাতিল করা হয়েছে।"},
    "bad_acc_tt": {"bn": "🎵 নষ্ট TikTok ইউজার নেম: {x}"},
    "late_bad_tt": {"bn": "⚠️😔 দুঃখিত! আপনার আগে সম্পূর্ণ হওয়া TikTok অ্যাকাউন্টটি পরে নষ্ট হয়ে গেছে (ব্যবহারের অযোগ্য)। 🚫\n\n📉 সেই কাজটি আপনার হিসাব থেকে বাদ দেওয়া হয়েছে।"},
})


def tr(lang, key, **kw):
    """ইউজারের ভাষা অনুযায়ী বার্তা দেয়; ভাষা না থাকলে বাংলা।"""
    entry = TR[key]
    text = entry.get(lang) or entry["bn"]
    return text.format(**kw) if kw else text


def lang_keyboard():
    return InlineKeyboardMarkup(
        [
            [ibtn("🇧🇩 বাংলা", "lang_bn", BLUE), ibtn("🇬🇧 English", "lang_en", GREEN)],
            [ibtn("🇸🇦 العربية", "lang_ar", GREEN), ibtn("🇮🇳 हिन्दी", "lang_hi", BLUE)],
        ]
    )


# ============ কিবোর্ড ============
def get_main_keyboard(lang="bn"):
    rows = [
        [kb_btn(L("tasks", lang), BLUE), kb_btn(L("balance", lang), GREEN)],
        [kb_btn(L("withdraw", lang), GREEN), kb_btn(L("referral", lang), BLUE)],
        [kb_btn(L("buy", lang), GREEN), kb_btn(L("profile", lang), GREEN)],
        [kb_btn(L("newbie", lang), BLUE), kb_btn(L("support", lang), GREEN)],
    ]
    return ReplyKeyboardMarkup(rows, resize_keyboard=True)


def get_buy_menu_keyboard(lang="bn"):
    return ReplyKeyboardMarkup([
        [kb_btn(L("shop_buy_b", lang), GREEN), kb_btn(L("shop_dep_b", lang), BLUE)],
        [kb_btn(L("back", lang))],
    ], resize_keyboard=True)


def get_deposit_keyboard(lang="bn"):
    return ReplyKeyboardMarkup([
        [kb_btn(L("dep_bkash", lang), GREEN), kb_btn(L("dep_nagad", lang), GREEN)],
        [kb_btn(L("dep_binance", lang), BLUE), kb_btn(L("back", lang))],
    ], resize_keyboard=True)


def get_dep_method_keyboard(lang="bn", method="bkash"):
    return ReplyKeyboardMarkup([
        [kb_btn(L("dep_min_bin" if method == "binance" else "dep_min", lang), GREEN)],
        [kb_btn(L("back", lang))],
    ], resize_keyboard=True)


def get_dep_pay_keyboard(lang="bn"):
    return ReplyKeyboardMarkup([
        [kb_btn(L("dep_done", lang), GREEN)],
        [kb_btn(L("back", lang))],
    ], resize_keyboard=True)


TOTP_TEXT = "🔐2FA"


def get_totp_keyboard(lang="bn"):
    return ReplyKeyboardMarkup(
        [[kb_btn(TOTP_TEXT, RED)], [kb_btn(L("back", lang), RED)]], resize_keyboard=True
    )


def task_btn_style(kind):
    """বন্ধ → লাল, চালু কিন্তু স্টক শেষ → নীল, চালু → সবুজ।"""
    if "_tt_load" not in globals():   # বট লোড হওয়ার সময় শুধু বাটনের লেখা দরকার
        return GREEN
    if not work_on(kind):
        return RED
    if kind == "tt":
        tt = _tt_load()
        empty = not (tt["names"] and tt["passwords"])
    else:
        stock = {"gmail": gmail_tasks, "fb": fb_accounts, "ig": instagram_tasks}.get(kind)
        empty = stock is not None and not stock
    return BLUE if empty else GREEN


def get_task_sub_keyboard(lang="bn"):
    def b(kind):
        key = {"gmail": "gmail", "fb": "facebook", "ig": "instagram", "tt": "tiktok_task",
               "old": "old_gmail", "usd": "sell_usd"}[kind]
        return kb_btn(L(key, lang), task_btn_style(kind))
    rows = [
        [b("gmail"), b("fb")],
        [b("ig"), b("tt")],
        [b("old"), b("usd")],
        [kb_btn(TOTP_TEXT, BLUE), kb_btn(L("back", lang), RED)],
    ]
    return ReplyKeyboardMarkup(rows, resize_keyboard=True)


def get_tiktok_keyboard(lang="bn"):
    """Tiktok কাজের মেনু: নতুন Tiktok + বাতিল (প্রধান মেনুতে ফেরে)।"""
    rows = [
        [kb_btn(L("tiktok_new", lang), GREEN)],
        [kb_btn(L("tiktok_cancel", lang), RED)],
    ]
    return ReplyKeyboardMarkup(rows, resize_keyboard=True)


def get_task_keyboard(lang="bn"):
    rows = [[kb_btn(L("submit", lang), GREEN), kb_btn(L("cancel_task", lang), RED)]]
    return ReplyKeyboardMarkup(rows, resize_keyboard=True)


WD_CODES = ("binance", "recharge", "bkash", "nagad")
WD_BTN_KEY = {"binance": "wd_binance", "recharge": "wd_recharge_b", "bkash": "wd_bkash_b", "nagad": "wd_nagad_b"}
WD_TR_NAME = {"recharge": "wd_recharge", "bkash": "wd_bkash", "nagad": "wd_nagad"}
WD_ADMIN_NAME = {"binance": "Binance", "recharge": "মোবাইল রিচার্জ", "bkash": "বিকাশ", "nagad": "নগদ"}


# বাটনের লেখা: "আইকন নাম -> সর্বনিম্ন: ২৫৳(-৫)"
WD_ICON = {"binance": "🔶", "recharge": "📲", "bkash": "🩷", "nagad": "🧡"}


def wd_label(code, lang="bn"):
    if code == "binance":
        return "USDT (BEP-20)"
    return TR[WD_TR_NAME[code]][lang]


def wd_button_text(code, lang="bn", with_icon=True):
    mn = format(float(sget(f"wd_{code}_min")), "g")
    fee = format(float(sget(f"wd_{code}_fee")), "g")
    if code == "binance":
        value = f"{mn}(-{fee})"
    else:
        value = f"{mn}৳(-{fee})"
        if lang == "bn":
            value = value.translate(str.maketrans("0123456789", "০১২৩৪৫৬৭৮৯"))
    text = f"{wd_label(code, lang)} -> {TR['wd_min_word'][lang]}: {value}"
    return f"{WD_ICON[code]} {text}" if with_icon else text


def _wd_pattern(code):
    """দাম বদলালেও, আইকন থাকুক বা না থাকুক, বাটন চেনার রেজেক্স। পুরনো ছোট বাটনও চেনে।"""
    icon = re.escape(WD_ICON[code])
    labels = "|".join(re.escape(wd_label(code, lg)) for lg in LANGS)
    old = "|".join(re.escape(t) for t in BTN[WD_BTN_KEY[code]])
    return rf"(?:(?:{icon} )?(?:{labels}) -> [^\n]+|{old})"


WD_BTN_PATTERNS = {code: re.compile(f"^{_wd_pattern(code)}$") for code in WD_CODES}
WD_BTN_REGEX = "^(?:" + "|".join(_wd_pattern(code) for code in WD_CODES) + ")$"


def get_withdraw_keyboard(lang="bn", use_custom_icons=True):
    """টাকা উত্তোলনের মাধ্যম: সব বাটন নীল, শুধু "ফিরে যান" লাল।
    /wdicon দিয়ে লোগো (কাস্টম ইমোজি) বসানো থাকলে সাধারণ ইমোজির বদলে লোগো দেখাবে।"""
    icons = settings.get("wd_icons", {}) if use_custom_icons else {}
    rows = []
    for code in WD_CODES:
        extra = {"style": BLUE}
        if icons.get(code):
            extra["icon_custom_emoji_id"] = icons[code]
        text = wd_button_text(code, lang, with_icon=not icons.get(code))
        rows.append([KeyboardButton(text, api_kwargs=extra)])
    rows.append([kb_btn(L("back", lang), RED)])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True)


async def send_wd_keyboard(message, text, lang):
    """লোগো টেলিগ্রাম গ্রহণ না করলে সাধারণ ইমোজি দিয়ে পাঠায়, যাতে মেনু বন্ধ না হয়।"""
    try:
        await message.reply_text(text, reply_markup=get_withdraw_keyboard(lang))
    except BadRequest as e:
        logging.warning("Withdraw button icons rejected: %s", e)
        await message.reply_text(text, reply_markup=get_withdraw_keyboard(lang, use_custom_icons=False))


# "নতুন জিমেইল (১৫.০০৳)" ধরনের বাটন; দাম সেটিং থেকে আসে
NEW_TASK_LABEL = {
    "gmail": {"bn": "নতুন জিমেইল", "en": "New Gmail", "ar": "Gmail جديد", "hi": "नया Gmail"},
    "fb": {"bn": "নতুন ফেসবুক", "en": "New Facebook", "ar": "فيسبوك جديد", "hi": "नया फेसबुक"},
    "ig": {"bn": "নতুন ইনস্টাগ্রাম", "en": "New Instagram", "ar": "إنستغرام جديد", "hi": "नया इंस्टाग्राम"},
    "old": {"bn": "পুরাতন জিমেইল", "en": "Old Gmail", "ar": "Gmail قديم", "hi": "पुराना Gmail"},
}
NEW_TASK_PRICE_KEY = {"gmail": "gmail_price", "fb": "fb_price", "ig": "ig_price", "old": "old_gmail_price"}


def new_task_text(kind, lang="bn"):
    price = f"{float(sget(NEW_TASK_PRICE_KEY[kind])):.2f}"
    if lang == "bn":
        price = price.translate(str.maketrans("0123456789", "০১২৩৪৫৬৭৮৯"))
    return f"{NEW_TASK_LABEL[kind][lang]} ({price}৳)"


def _new_task_pattern(kind):
    labels = "|".join(re.escape(t) for t in NEW_TASK_LABEL[kind].values())
    return rf"(?:{labels}) \([0-9০-৯.]+৳\)"


NEW_TASK_PATTERNS = {k: re.compile(f"^{_new_task_pattern(k)}$") for k in NEW_TASK_LABEL}
NEW_TASK_REGEX = "^(?:" + "|".join(_new_task_pattern(k) for k in NEW_TASK_LABEL) + ")$"


def get_new_task_keyboard(kind, lang="bn"):
    rows = [
        [kb_btn(new_task_text(kind, lang), GREEN)],
        [kb_btn(L("task_back", lang), RED)],
    ]
    return ReplyKeyboardMarkup(rows, resize_keyboard=True)


IG_2FA_TEXT = "🔐 2FA Set"


def get_ig_task_keyboard(lang="bn"):
    """ইনস্টাগ্রাম কাজের বিবরণের নিচে: 🔐 2FA Set + ফিরে যান।"""
    return ReplyKeyboardMarkup(
        [
            [kb_btn(IG_2FA_TEXT, GREEN)],
            [kb_btn(L("back", lang), RED)],
        ],
        resize_keyboard=True,
    )


def get_ig_finish_keyboard(lang="bn"):
    """2FA কোড আসার পর: অ্যাকাউন্ট খোলা শেষ + ফিরে যান।"""
    return ReplyKeyboardMarkup(
        [[kb_btn(tr(lang, "ig_finish_btn"), GREEN)], [kb_btn(L("back", lang), RED)]], resize_keyboard=True
    )


IG_FINISH_TEXTS = tuple(TR["ig_finish_btn"].values())


def get_fb_task_keyboard(lang="bn"):
    """ফেসবুক অ্যাকাউন্ট পাওয়ার পর: UID দিন + বাতিল (জিমেইলের মতো নিচের মেনুতে)।"""
    rows = [[kb_btn(tr(lang, "uid_btn"), GREEN), kb_btn(L("cancel", lang), RED)]]
    return ReplyKeyboardMarkup(rows, resize_keyboard=True)


UID_BTN_TEXTS = tuple(TR["uid_btn"].values())


def _collect_menu_texts():
    texts = set()
    for lang in LANGS:
        for kb in (
            get_main_keyboard(lang),
            get_buy_menu_keyboard(lang),
            get_deposit_keyboard(lang),
            get_dep_method_keyboard(lang),
            get_dep_method_keyboard(lang, "binance"),
            get_dep_pay_keyboard(lang),
            get_task_sub_keyboard(lang),
            get_task_keyboard(lang),
            get_fb_task_keyboard(lang),
            get_ig_task_keyboard(lang),
            get_ig_finish_keyboard(lang),
            get_tiktok_keyboard(lang),
        ):
            for row in kb.keyboard:
                for btn in row:
                    texts.add(btn.text if hasattr(btn, "text") else str(btn))
    texts.update(BTN["back"])
    texts.update(BTN["task_back"])
    return texts


MENU_TEXTS = _collect_menu_texts()
MENU_REGEX = "^(" + "|".join(re.escape(t) for t in MENU_TEXTS) + ")$"
MENU_FILTER = filters.Regex(MENU_REGEX) | filters.Regex(WD_BTN_REGEX) | filters.Regex(NEW_TASK_REGEX)
SUBMIT_TEXTS = BTN["submit"]
TEXT_INPUT = filters.TEXT & ~filters.COMMAND & ~MENU_FILTER


def is_menu_text(text):
    """লেখাটা কোনো মেনু বাটনের লেখা কি না।"""
    text = text or ""
    return bool(text in MENU_TEXTS or re.match(WD_BTN_REGEX, text) or re.match(NEW_TASK_REGEX, text))


# ============ হেল্পার ============
def esc(value):
    return html.escape(str(value))


def totp_now(secret, at=None, step=30, digits=6):
    """2FA Key থেকে ৬ সংখ্যার কোড (pyotp এর মতোই, কিন্তু বাড়তি প্যাকেজ ছাড়া)।
    Key ঠিক না হলে ValueError দেয়।"""
    key = re.sub(r"[\s-]", "", secret or "").upper()
    if len(key) < 16:
        raise ValueError("key too short")
    try:
        raw = base64.b32decode(key + "=" * (-len(key) % 8))
    except Exception:
        raise ValueError("bad key")
    counter = int((time.time() if at is None else at) // step)
    digest = hmac.new(raw, struct.pack(">Q", counter), hashlib.sha1).digest()
    off = digest[-1] & 0x0F
    num = (struct.unpack(">I", digest[off:off + 4])[0] & 0x7FFFFFFF) % (10 ** digits)
    return str(num).zfill(digits)


# ---- কাজ বরাদ্দ: একই কাজ একসাথে একাধিক ইউজারকে দেওয়া হবে না ----
# জিমেইল/ইনস্টাগ্রামের কাজ ইউজার নিলে সেই ইউজারের নামে "বরাদ্দ" থাকে, জমা বা বাতিল না হওয়া পর্যন্ত
# অন্য কেউ সেটা পায় না। কেউ কাজ নিয়ে ফেলে রাখলে নির্দিষ্ট সময় পর কাজটি আবার সবার জন্য খুলে যায়।
TASK_CLAIM_SECONDS = int(os.getenv("TASK_CLAIM_SECONDS") or 1800)
_task_claims = {"gmail": {}, "instagram": {}}   # কাজের লেখা -> (ইউজার আইডি, সময়)


def claim_task(kind, tasks, uid):
    """uid ইউজারের জন্য একটা কাজ বেছে দেয়: তার আগের বরাদ্দ কাজ থাকলে সেটাই, নইলে অন্য কারও বরাদ্দ নয় এমন প্রথমটা।
    সব কাজ ব্যস্ত বা লিস্ট ফাঁকা হলে None।"""
    claims = _task_claims[kind]
    now = time.time()
    for text in [t for t, (_u, ts) in claims.items() if t not in tasks or now - ts > TASK_CLAIM_SECONDS]:
        claims.pop(text, None)
    for text, (u, _ts) in claims.items():
        if u == uid:
            claims[text] = (uid, now)
            return text
    for text in tasks:
        if text not in claims:
            claims[text] = (uid, now)
            return text
    return None


def release_task_claim(kind, text):
    _task_claims.get(kind, {}).pop(text, None)


def rotate_current_task(context):
    """ইউজার কাজ বাতিল করলে সেই কাজ লিস্টের শেষে চলে যায়, তাই পরেরবার অন্য কাজ আসে।"""
    text = context.user_data.get("current_task_text")
    kind = context.user_data.get("current_task_type")
    release_task_claim(kind, text)
    if kind == "gmail" and text in gmail_tasks:
        gmail_tasks.remove(text)
        gmail_tasks.append(text)
        save_json_file(GMAIL_FILE, gmail_tasks)
    elif kind == "instagram" and text in instagram_tasks:
        instagram_tasks.remove(text)
        instagram_tasks.append(text)
        save_json_file(INSTAGRAM_FILE, instagram_tasks)


async def cancel_fb_task_clean(update, context, lang):
    """ফেসবুক কাজ বাতিল: জিমেইলের মতো অ্যাকাউন্টের মেসেজ ও বাতিল বাটনের মেসেজ মুছে প্রধান মেনুতে ফেরে।"""
    for mid in (update.message.message_id, context.user_data.get("last_task_msg_id")):
        if mid:
            try:
                await context.bot.delete_message(chat_id=update.effective_user.id, message_id=mid)
            except Exception:
                pass
    release_fb_account(context)
    clear_task_state(context)
    await update.message.reply_text(tr(lang, "main_menu"), reply_markup=get_main_keyboard(lang))


def clear_task_state(context):
    for k in (
        "current_task_text",
        "last_task_msg_id",
        "current_assigned_task_idx",
        "current_task_type",
        "ig_2fa_key",
        "ig_screen",
        "og",
    ):
        context.user_data.pop(k, None)


def _plain_text(text):
    return html.unescape(re.sub(r"</?(?:b|i|u|s|a|code|pre|blockquote)(?: [^<>]*)?>", "", text))


async def notify_admin(context, text, photo=None, reply_markup=None):
    """অ্যাডমিনকে মেসেজ। লেখা বেশি বড় বা HTML ভাঙা হলেও সাধারণ লেখা হিসেবে পৌঁছে দেয়।"""
    plain = _plain_text(text)
    limit = 1000 if photo else 4000

    async def send(body, mode):
        if photo:
            return await context.bot.send_photo(
                chat_id=ADMIN_ID, photo=photo, caption=body, parse_mode=mode, reply_markup=reply_markup)
        return await context.bot.send_message(
            chat_id=ADMIN_ID, text=body, parse_mode=mode, reply_markup=reply_markup)

    try:
        if len(plain) <= limit:
            try:
                return await send(text, "HTML")
            except BadRequest as e:
                logging.warning("Admin HTML message rejected, sending plain: %s", e)
        sent = await send(plain[:limit], None)
        if len(plain) > limit:
            await context.bot.send_message(chat_id=ADMIN_ID, text=plain[limit:limit + 4000])
        return sent
    except Exception as e:
        logging.error("Admin notify failed: %s", e)
        return None


async def safe_send(context, chat_id, text, **kwargs):
    try:
        await context.bot.send_message(chat_id=chat_id, text=text, **kwargs)
        return True
    except Exception:
        return False


# ============ কাস্টম ইমোজি (ইনস্টাগ্রাম এপ্রুভ/রিজেক্ট মেসেজে) ============
# আইডি সেট না থাকলে বা টেলিগ্রাম না নিলে সাধারণ ইমোজি দিয়ে একই মেসেজ যায়।
CUSTOM_EMOJI_FILE = "custom_emoji.json"
custom_emoji = load_json_file(CUSTOM_EMOJI_FILE, {})
CE_NAMES = {
    "check": ("✅", "এপ্রুভের শুরুর টিক"),
    "troll": ("😏", "এপ্রুভের শেষের ইমোজি"),
    "siren": ("🔴", "রিজেক্টের শুরুর সাইরেন"),
    "cry": ("😭", "রিজেক্টের শেষের কান্নার ইমোজি"),
}


def ce(name, html_mode=True):
    fallback = CE_NAMES[name][0]
    cid = custom_emoji.get(name)
    if html_mode and cid:
        return f'<tg-emoji emoji-id="{cid}">{fallback}</tg-emoji>'
    return fallback


def ig_approved_text(username, amt, html_mode=True):
    return f"{ce('check', html_mode)} {esc(username) if html_mode else username} এপ্রুভ হয়েছে: +{amt} BDT {ce('troll', html_mode)}"


def ig_rejected_text(username, pw, key, html_mode=True):
    f = esc if html_mode else (lambda v: v)
    return f"{ce('siren', html_mode)} {f(username)} | {f(pw)} | {f(key)} (লগইন হচ্ছে না{ce('cry', html_mode)})"


async def send_ig_custom(context, chat_id, html_text, plain_text):
    """কাস্টম ইমোজিসহ পাঠায়; আইডি না থাকলে বা টেলিগ্রাম ফেরত দিলে সাধারণ ইমোজিতে পাঠায়।"""
    if any(custom_emoji.get(k) for k in CE_NAMES):
        try:
            await context.bot.send_message(chat_id=chat_id, text=html_text, parse_mode="HTML")
            return True
        except Exception as ex:
            logging.warning("Custom emoji send failed, using plain emoji: %s", ex)
    return await safe_send(context, chat_id, plain_text)


def _custom_emoji_ids(msg):
    """মেসেজ (এবং রিপ্লাই করা মেসেজ) থেকে কাস্টম ইমোজির আইডিগুলো বের করে।"""
    out = []
    for m in (msg, getattr(msg, "reply_to_message", None)):
        if m is None:
            continue
        text = m.text or m.caption or ""
        for en in (m.entities or m.caption_entities or []):
            if en.type == "custom_emoji" and en.custom_emoji_id:
                out.append((en.custom_emoji_id, text[en.offset:en.offset + en.length]))
    return out


async def emoji_id_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/emojiid — কাস্টম ইমোজিসহ মেসেজ পাঠান বা তাতে রিপ্লাই দিন; আইডি দেখাবে।"""
    if update.effective_user.id != ADMIN_ID:
        return
    ids = _custom_emoji_ids(update.message)
    if not ids:
        await update.message.reply_text(
            "কাস্টম ইমোজির আইডি দেখতে: /emojiid লিখে সাথে কাস্টম ইমোজি দিন, অথবা কাস্টম ইমোজিসহ কোনো মেসেজে রিপ্লাই দিয়ে /emojiid লিখুন।"
        )
        return
    await update.message.reply_text("\n".join(f"{ch}  <code>{cid}</code>" for cid, ch in ids), parse_mode="HTML")


async def set_emoji_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/setemoji [নাম] [কাস্টম ইমোজি বা আইডি] — নাম: check, troll, siren, cry। বন্ধ করতে: /setemoji [নাম] off"""
    if update.effective_user.id != ADMIN_ID:
        return
    parts = (update.message.text or "").split()
    names_help = "\n".join(f"• <code>{k}</code> — {v[1]}" for k, v in CE_NAMES.items())
    if len(parts) < 2 or parts[1].lower() not in CE_NAMES:
        cur = "\n".join(f"• {k}: {custom_emoji.get(k) or 'সেট নেই (সাধারণ ইমোজি)'}" for k in CE_NAMES)
        await update.message.reply_text(
            "ব্যবহার: <code>/setemoji check</code> লিখে স্পেস দিয়ে কাস্টম ইমোজিটা বসান "
            "(বা আইডি লিখুন, বা কাস্টম ইমোজিসহ মেসেজে রিপ্লাই দিন)।\n"
            "বন্ধ করতে: <code>/setemoji check off</code>\n\n"
            f"নামগুলো:\n{names_help}\n\nএখনকার অবস্থা:\n{cur}",
            parse_mode="HTML",
        )
        return
    name = parts[1].lower()
    if len(parts) > 2 and parts[2].lower() == "off":
        custom_emoji.pop(name, None)
        save_json_file(CUSTOM_EMOJI_FILE, custom_emoji)
        await update.message.reply_text(f"✅ {name}: কাস্টম ইমোজি বন্ধ করা হয়েছে।")
        return
    cid = next((t for t in parts[2:] if t.isdigit() and len(t) >= 10), None)
    if cid is None:
        found = _custom_emoji_ids(update.message)
        cid = found[0][0] if found else None
    if cid is None:
        await update.message.reply_text("❌ কাস্টম ইমোজি বা আইডি পাওয়া যায়নি। কাস্টম ইমোজিটা কমান্ডের সাথে বসিয়ে আবার পাঠান।")
        return
    custom_emoji[name] = cid
    save_json_file(CUSTOM_EMOJI_FILE, custom_emoji)
    await update.message.reply_text(
        f"✅ {name} সেট হয়েছে: <code>{cid}</code>\nনিচে নমুনা:", parse_mode="HTML"
    )
    try:
        await update.message.reply_text(
            ig_approved_text("username123", "4.00") + "\n" + ig_rejected_text("username123", "pass@07", "ABCD1234EFGH5678"),
            parse_mode="HTML",
        )
    except Exception:
        await update.message.reply_text(
            "⚠️ টেলিগ্রাম এই কাস্টম ইমোজি নিচ্ছে না (বটের জন্য শর্ত থাকতে পারে)। ইউজারদের কাছে সাধারণ ইমোজিতে যাবে।"
        )


# ============ বাধ্যতামূলক চ্যানেল জয়েন ============
# জরুরি: বটকে অবশ্যই FORCE_CHANNEL চ্যানেলের **অ্যাডমিন** বানাতে হবে,
# নইলে টেলিগ্রাম ইউজার জয়েন করেছে কি না বটকে জানতে দেয় না।
_joined_cache = {}
JOIN_CACHE_SECONDS = 300
_admin_warned = {"channel": False}


async def _member_of(bot, channel, user_id):
    try:
        m = await bot.get_chat_member(channel, user_id)
        if m.status in ("member", "administrator", "creator"):
            return True
        if m.status == "restricted":
            return bool(getattr(m, "is_member", True))
        return False
    except Exception as e:
        logging.warning("Channel check failed (%s): %s", channel, e)
        return None


async def is_channel_member(bot, user_id):
    """True = সব চ্যানেলে জয়েন আছে, False = কোনো একটায় নেই,
    None = চেক করা যায়নি (বট চ্যানেলের অ্যাডমিন নয় ইত্যাদি)।"""
    results = [await _member_of(bot, ch, user_id) for ch in REQUIRED_CHANNELS]
    if False in results:
        return False
    if None in results:
        return None
    return True


def join_keyboard():
    return ReplyKeyboardMarkup([[kb_btn(JOIN_BTN, GREEN)]], resize_keyboard=True)


def join_inline_keyboard(lang="bn"):
    return InlineKeyboardMarkup([
        [ibtn(tr(lang, "join_btn_channel") + " ১", url=FORCE_URL, style=BLUE)],
        [ibtn(tr(lang, "join_btn_channel") + " ২", url=SECOND_URL, style=BLUE)],
        [ibtn(tr(lang, "join_btn_verify"), callback_data="join_verify", style=GREEN)],
    ])


async def send_join_prompt(message, lang=None):
    """বাটনের উপরে \"চ্যানেলে জয়েন হোন\" লেখা, নিচে দুটি বাটন: চ্যানেলে জয়েন + ভেরিফাই।"""
    lang = lang or get_lang(message.chat_id)
    await message.reply_text(tr(lang, "join_title"), reply_markup=join_inline_keyboard(lang))


async def join_verify_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """✅ ভেরিফাই: চ্যানেলে জয়েন থাকলে মেনু খোলে। নতুন ইউজার একবারই জয়েনিং বোনাস পায়।"""
    query = update.callback_query
    user = update.effective_user
    st = get_user_stats(user.id)
    lang = st.get("lang", "bn")

    status = None if user.id == ADMIN_ID else await is_channel_member(context.bot, user.id)
    if status is False:
        await query.answer(tr(lang, "join_not_yet"), show_alert=True)
        return
    if status is None and user.id != ADMIN_ID:
        if not _admin_warned["channel"]:
            _admin_warned["channel"] = True
            await safe_send(
                context, ADMIN_ID,
                f"⚠️ জয়েন চেক কাজ করছে না!\nবটকে {FORCE_CHANNEL} ও {SECOND_CHANNEL} দুই চ্যানেলের অ্যাডমিন বানান। "
                "যতক্ষণ না হচ্ছে, ভেরিফাই করলে কেউ বোনাস পাবে না।",
            )
        await query.answer(tr(lang, "join_check_fail"), show_alert=True)
        return

    await query.answer()
    _joined_cache[user.id] = time.time()
    try:
        await query.message.delete()
    except Exception:
        pass

    # চেক ও সেট মাঝে কোনো await ছাড়া — তাই দুবার চাপলেও বোনাস একবারই যায়
    if not st.get("join_bonus_given"):
        st["join_bonus_given"] = True
        amt = float(sget("join_bonus") or 0)
        if amt > 0:
            st["balance"] = float(st.get("balance", 0)) + amt
            st["total_income"] = float(st.get("total_income", 0)) + amt
            ledger_add("expense", amt, "জয়েনিং বোনাস", auto=True)
        save_user_stats()
        if amt > 0:
            await context.bot.send_message(
                chat_id=user.id,
                text=tr(lang, "join_bonus", amt=f"{amt:.2f}"),
                reply_markup=get_main_keyboard(lang),
            )
            return
    await context.bot.send_message(
        chat_id=user.id, text=tr(lang, "join_ok"), reply_markup=get_main_keyboard(lang)
    )


async def join_gate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """সব হ্যান্ডলারের আগে চলে। চ্যানেলে জয়েন না থাকলে ইউজারকে মেনুতে ঢুকতে দেয় না।"""
    user = update.effective_user
    if not user or user.id == ADMIN_ID:
        return
    msg = update.message
    text = (msg.text or "") if msg else ""
    if text.startswith("/start"):
        return  # /start নিজেই চেক করে

    # ভাষা বাছাই ও ভেরিফাই বাটন জয়েনের আগেই চলতে দিই (নতুন ইউজারের ফ্লো: ভাষা → জয়েন → ভেরিফাই)
    _cq = update.callback_query
    if _cq is not None and (_cq.data == "join_verify" or (_cq.data or "").startswith("lang_")):
        return

    # "✅ জয়েন করেছি" বাটন: সরাসরি নতুন করে চেক
    if msg and text == JOIN_BTN:
        status = await is_channel_member(context.bot, user.id)
        if status is False:
            await send_join_prompt(msg)
            raise ApplicationHandlerStop
        _joined_cache[user.id] = time.time()
        await msg.reply_text(
            "✅ ধন্যবাদ! আপনি সফলভাবে জয়েন করেছেন।\nএখন নিচের মেনু ব্যবহার করুন 👇",
            reply_markup=get_main_keyboard(get_lang(user.id)),
        )
        raise ApplicationHandlerStop

    if time.time() - _joined_cache.get(user.id, 0) < JOIN_CACHE_SECONDS:
        return

    status = await is_channel_member(context.bot, user.id)
    if status is True:
        _joined_cache[user.id] = time.time()
        return
    if status is None:
        # চেক করা যাচ্ছে না: সবাইকে আটকে না দিয়ে ছেড়ে দিই, আর অ্যাডমিনকে জানাই
        if not _admin_warned["channel"]:
            _admin_warned["channel"] = True
            await safe_send(
                context,
                ADMIN_ID,
                f"⚠️ জয়েন চেক কাজ করছে না!\nবটকে {FORCE_CHANNEL} ও {SECOND_CHANNEL} দুই চ্যানেলের অ্যাডমিন বানান, "
                "তারপর আবার চেষ্টা করুন। ততক্ষণ সবাই বট ব্যবহার করতে পারছে।",
            )
        return

    _joined_cache.pop(user.id, None)
    if update.callback_query:
        await update.callback_query.answer(
            "⚠️ আগে দুইটা চ্যানেলেই জয়েন করুন, তারপর ✅ ভেরিফাই চাপুন।", show_alert=True
        )
        raise ApplicationHandlerStop
    if msg:
        await send_join_prompt(msg)
        raise ApplicationHandlerStop


# ============ চ্যানেল থেকে বের হয়ে গেলে ============
_left_notified = {}
_IN_CHANNEL = ("member", "administrator", "creator")


def _in_channel(member):
    if member.status == "restricted":
        return bool(getattr(member, "is_member", True))
    return member.status in _IN_CHANNEL


async def channel_leave_watch(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """কেউ বাধ্যতামূলক চ্যানেল থেকে বের হলে সাথে সাথে মেনু সরিয়ে আবার জয়েন করতে বলে।
    (বটকে চ্যানেলের অ্যাডমিন থাকতে হবে, নইলে টেলিগ্রাম এই খবর পাঠায় না)"""
    change = update.chat_member
    chat = change.chat
    names = {c.lstrip("@").lower() for c in REQUIRED_CHANNELS}
    if (chat.username or "").lower() not in names and str(chat.id) not in names:
        return
    if not _in_channel(change.old_chat_member) or _in_channel(change.new_chat_member):
        return

    uid = change.new_chat_member.user.id
    _joined_cache.pop(uid, None)  # পুরনো "জয়েন আছে" তথ্য বাতিল
    if uid == ADMIN_ID or uid in blocked_users or uid not in load_registered_users():
        return
    # দুই চ্যানেল একসাথে ছাড়লে যেন দুবার মেসেজ না যায়
    if time.time() - _left_notified.get(uid, 0) < 60:
        return
    _left_notified[uid] = time.time()

    lang = get_lang(uid)
    await safe_send(context, uid, tr(lang, "left_channel"), reply_markup=ReplyKeyboardRemove())
    await safe_send(context, uid, tr(lang, "join_title"), reply_markup=join_inline_keyboard(lang))


# ============ পাওয়ারফুল অটো ব্যাকআপ / অটো রিস্টোর (MongoDB ছাড়া) ============
# টেলিগ্রামই স্টোরেজ:
#  • সব ডাটা একটি ফাইলে (.json.gz) পিন করা থাকে; ডাটা বদলালে কয়েক সেকেন্ডে সেই ফাইল আপডেট হয়।
#  • প্রতি ৬ ঘণ্টায় আলাদা একটি কপি থাকে, যেটা বট কখনো মোছে না।
#  • বট চালু হওয়ার সময় আগে ডাটা ফেরত আনে, তারপর মেসেজ নেওয়া শুরু করে।
#  • রিস্টার্ট/ডিপ্লয়ে বন্ধ হওয়ার ঠিক আগে শেষ ব্যাকআপ নেয়।
BACKUP_CHAT_ID = int(os.getenv("BACKUP_CHAT_ID") or ADMIN_ID)
BACKUP_GAP = 5              # দুই ব্যাকআপের মাঝে কমপক্ষে এত সেকেন্ড
BACKUP_SWEEP = 60           # সেভ না হওয়া পরিবর্তন ধরতে প্রতি মিনিটে যাচাই
SNAPSHOT_EVERY = 3 * 3600   # স্থায়ী কপি
BOOT_ID = int(time.time())
# দ্বিতীয় নিরাপদ কপির জন্য আলাদা প্রাইভেট চ্যানেল (ঐচ্ছিক, তবে খুব দরকারি)
BACKUP_CHAT_ID_2 = int(os.getenv("BACKUP_CHAT_ID_2") or 0)
BACKUP_CHATS = [c for c in (BACKUP_CHAT_ID, BACKUP_CHAT_ID_2) if c]


def build_backup_dict():
    return {
        "users.json": sorted(load_registered_users()),
        "user_stats.json": user_data_db,
        "blocked_users.json": sorted(blocked_users),
        "settings.json": settings,
        "gmail_tasks.json": gmail_tasks,
        "facebook_tasks.json": facebook_tasks,
        "fb_accounts.json": fb_accounts,
        "instagram_tasks.json": instagram_tasks,
        "activity_log.json": activity_log,
        "withdraw_log.json": withdraw_log,
        "profit_ledger.json": profit_ledger,
        "old_gmail.json": old_gmail_db,
        "review_details.json": review_details,
        "custom_emoji.json": custom_emoji,
        "active_tasks.json": sessions,
        "account_vault.json": account_vault,
        "shop.json": shop_db,
        "tiktok_stock.json": _tt_load(),
    }


def _data_hash():
    raw = json.dumps(build_backup_dict(), sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _backup_sha(data):
    body = {k: v for k, v in data.items() if not k.startswith("_")}
    # ফাইলে সেভ হয়ে ফিরে আসার পরের রূপের ওপর হিসাব, যাতে দুই দিকে একই ফল হয়
    body = json.loads(json.dumps(body, ensure_ascii=False))
    raw = json.dumps(body, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def build_backup_bytes():
    data = build_backup_dict()
    data["_sha"] = _backup_sha(data)   # ফাইল অক্ষত আছে কি না যাচাইয়ের জন্য
    data["_created"] = datetime.now(timezone(timedelta(hours=6))).isoformat(timespec="seconds")
    data["_ts"] = time.time()
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return gzip.compress(raw)


def parse_backup(raw):
    """নতুন (.json.gz) ও পুরনো (.json) দুই ধরনের ব্যাকআপই পড়ে।"""
    if raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("user_stats.json"), dict):
        raise ValueError("not a backup file")
    if data.get("_sha") and data["_sha"] != _backup_sha(data):
        raise ValueError("backup file is damaged (checksum mismatch)")
    return data


def apply_backup(data):
    """ব্যাকআপের ডাটা বটের মেমরি ও স্টোরেজে বসায়। ব্যাকআপে যা নেই তা আগের মতোই থাকে।"""
    for name, target, fname in (
        ("user_stats.json", user_data_db, USER_STATS_FILE),
        ("settings.json", settings, SETTINGS_FILE),
        ("review_details.json", review_details, REVIEW_FILE),
        ("custom_emoji.json", custom_emoji, CUSTOM_EMOJI_FILE),
        ("active_tasks.json", sessions, SESSION_FILE),
        ("account_vault.json", account_vault, VAULT_FILE),
        ("shop.json", shop_db, SHOP_FILE),
    ):
        if name in data:
            if target is not settings:
                target.clear()
            target.update(data[name])
            save_json_file(fname, target)

    for name, target, fname in (
        ("gmail_tasks.json", gmail_tasks, GMAIL_FILE),
        ("facebook_tasks.json", facebook_tasks, FACEBOOK_FILE),
        ("fb_accounts.json", fb_accounts, FB_ACCOUNTS_FILE),
        ("instagram_tasks.json", instagram_tasks, INSTAGRAM_FILE),
        ("activity_log.json", activity_log, ACTIVITY_FILE),
        ("withdraw_log.json", withdraw_log, WITHDRAW_FILE),
        ("profit_ledger.json", profit_ledger, PROFIT_FILE),
        ("old_gmail.json", old_gmail_db, OLD_GMAIL_FILE),
    ):
        if name in data:
            target[:] = data[name]
            save_json_file(fname, target)

    if "tiktok_stock.json" in data:
        save_json_file(TIKTOK_STOCK_FILE, data["tiktok_stock.json"])

    if "active_tasks.json" in data:
        _restored_users.clear()      # ব্যাকআপ ফেরানোর পর অসমাপ্ত কাজ আবার বসবে

    if "blocked_users.json" in data:
        blocked_users.clear()
        blocked_users.update(int(x) for x in data["blocked_users.json"])
        save_blocked_users()
    if "users.json" in data:
        save_json_file(USERS_FILE, [int(x) for x in data["users.json"]])


_backup = {
    "hash": None, "users": 0, "last_push": 0.0, "last_ok": "", "snapshot": 0.0,
    "restored_ts": 0.0, "count_at_restore": 0, "warned": set(), "task": None,
}
_backup_lock = asyncio.Lock()


async def _warn_once(bot, key, text):
    logging.warning("%s", text)
    if key in _backup["warned"]:
        return
    try:
        await bot.send_message(ADMIN_ID, text)
        _backup["warned"].add(key)
    except Exception as e:
        logging.warning("Warn failed: %s", e)


async def _pinned_backup(bot, chat_id=None):
    chat = await bot.get_chat(chat_id or BACKUP_CHAT_ID)
    msg = chat.pinned_message
    doc = getattr(msg, "document", None)
    if doc and (doc.file_name or "").startswith("bot_backup_"):
        return msg
    return None


async def _download_backup(bot, msg):
    tg_file = await bot.get_file(msg.document.file_id)
    return parse_backup(bytes(await tg_file.download_as_bytearray()))


def _boot_of(msg):
    m = re.search(r"boot:(\d+)", getattr(msg, "caption", "") or "")
    return int(m.group(1)) if m else 0


async def _best_backup(bot, strict=True):
    """সব ব্যাকআপ জায়গা দেখে সবচেয়ে নতুন অক্ষত কপি নেয়।
    strict থাকলে কোনো জায়গা পড়তে না পারলে এরর দেয়, যাতে আবার চেষ্টা হয়।"""
    found, errors = [], []
    for chat_id in BACKUP_CHATS:
        try:
            msg = await _pinned_backup(bot, chat_id)
            if msg is None:
                continue
            data = await _download_backup(bot, msg)
            found.append((float(data.get("_ts") or msg.date.timestamp()), data))
        except Exception as e:
            logging.error("Backup read failed (%s): %s", chat_id, e)
            errors.append(e)
    if errors and (strict or not found):
        raise errors[0]
    return max(found, key=lambda x: x[0]) if found else None


async def _mirror_backup(bot, raw, caption):
    if not BACKUP_CHAT_ID_2:
        return
    try:
        msg = await _pinned_backup(bot, BACKUP_CHAT_ID_2)
        if msg is not None:
            try:
                await bot.edit_message_media(
                    chat_id=BACKUP_CHAT_ID_2, message_id=msg.message_id,
                    media=InputMediaDocument(media=raw, filename="bot_backup_live.json.gz", caption=caption),
                )
                return
            except Exception as e:
                logging.warning("Mirror edit failed, sending new: %s", e)
        sent = await bot.send_document(
            chat_id=BACKUP_CHAT_ID_2, document=raw, filename="bot_backup_live.json.gz",
            caption=caption, disable_notification=True,
        )
        await bot.pin_chat_message(BACKUP_CHAT_ID_2, sent.message_id, disable_notification=True)
    except Exception as e:
        await _warn_once(bot, "mirror", f"⚠️ দ্বিতীয় ব্যাকআপ চ্যানেলে কপি যাচ্ছে না: {e}")


def _remember_restore(data, ts):
    apply_backup(data)
    _backup.update(
        hash=_data_hash(), users=len(user_data_db), restored_ts=ts,
        count_at_restore=_save_info["count"],
    )
    _save_info["dirty"] = True  # নতুন ফরম্যাটে সাথে সাথে একবার ব্যাকআপ
    state = _read_local(STATE_FILE, {})
    state["saved_at"] = ts
    _write_atomic(STATE_FILE, state)


async def restore_on_start(application):
    """মেসেজ নেওয়া শুরুর আগেই চলে। ব্যাকআপ পড়তে না পারলে বট থেমে যায়, ফাঁকা ডাটা নিয়ে চলে না।"""
    bot = application.bot
    local_ts = float(_read_local(STATE_FILE, {}).get("saved_at", 0))
    have_local = bool(user_data_db) and not _save_info.get("damaged")
    if _mongo_col is not None and have_local:
        return
    for attempt in range(1, 7):
        try:
            best = await _best_backup(bot, strict=attempt < 6)
            if best is None:
                if have_local:
                    _backup["users"] = len(user_data_db)
                    _save_info["dirty"] = True
                    return
                await _warn_once(
                    bot, "nobackup",
                    "⚠️ কোনো পিন করা ব্যাকআপ পাওয়া যায়নি, তাই বট ফাঁকা ডাটা নিয়ে চালু হলো। "
                    "আগে ডাটা থাকলে পুরনো ব্যাকআপ ফাইলটা পাঠিয়ে ক্যাপশনে /restore লিখুন।",
                )
                return
            ts, data = best
            if have_local and local_ts >= ts:
                _backup["users"] = len(user_data_db)
                _save_info["dirty"] = True
                return
            _remember_restore(data, ts)
            try:
                await bot.send_message(
                    ADMIN_ID,
                    f"✅ অটো রিস্টোর সম্পন্ন!\n👥 ইউজার: {len(user_data_db)} জন\n"
                    f"🕒 ব্যাকআপের সময়: {data.get('_created', 'অজানা')}",
                )
            except Exception as e:
                logging.warning("Restore notice failed: %s", e)
            return
        except Exception as e:
            logging.error("Restore attempt %s failed: %s", attempt, e)
            await asyncio.sleep(attempt * 5)
    if have_local or os.getenv("ALLOW_EMPTY_START") == "1":
        _backup["users"] = len(user_data_db)
        return
    raise RuntimeError(
        "ব্যাকআপ পড়া যায়নি, ডাটা বাঁচাতে বট থামানো হলো। অ্যাডমিন বটে /start দিয়েছে কি না দেখুন। "
        "একদম নতুন বট হলে ALLOW_EMPTY_START=1 দিন।"
    )


async def push_backup(application, force=False):
    """ডাটা বদলালে পিন করা ব্যাকআপ ফাইল আপডেট করে।"""
    bot = application.bot
    async with _backup_lock:
        if not user_data_db and not force:
            return  # ফাঁকা ডাটা দিয়ে ভালো ব্যাকআপ চাপা দেব না
        current = _data_hash()
        if not force and current == _backup["hash"]:
            _save_info["dirty"] = False
            return
        users = len(user_data_db)
        if not force and _backup["users"] >= 10 and users < _backup["users"] * 0.5:
            await _warn_once(
                bot, "shrink",
                f"🚨 ইউজার {_backup['users']} থেকে কমে {users} হয়ে গেছে! ভালো ব্যাকআপ বাঁচাতে "
                "অটো ব্যাকআপ থামানো আছে। পুরনো ব্যাকআপ পাঠিয়ে /restore দিন।",
            )
            return

        msg = await _pinned_backup(bot)
        if msg is not None and _boot_of(msg) > BOOT_ID:
            await _warn_once(
                bot, "twin",
                "⚠️ বটের আরেকটি নতুন কপি চালু আছে, তাই এই পুরনো কপি আর ব্যাকআপ লিখছে না। "
                "একসাথে দুই জায়গায় বট চালাবেন না।",
            )
            return

        _save_info["dirty"] = False
        try:
            raw = build_backup_bytes()
            caption = f"💾 লাইভ ব্যাকআপ | 👥 {users} জন | boot:{BOOT_ID}"
            done = False
            if msg is not None:
                try:
                    await bot.edit_message_media(
                        chat_id=BACKUP_CHAT_ID,
                        message_id=msg.message_id,
                        media=InputMediaDocument(
                            media=raw, filename="bot_backup_live.json.gz", caption=caption
                        ),
                    )
                    done = True
                except Exception as e:
                    logging.warning("Backup edit failed, sending new: %s", e)
            if not done:
                sent = await bot.send_document(
                    chat_id=BACKUP_CHAT_ID, document=raw, filename="bot_backup_live.json.gz",
                    caption=caption, disable_notification=True,
                )
                await bot.pin_chat_message(BACKUP_CHAT_ID, sent.message_id, disable_notification=True)
            await _mirror_backup(bot, raw, caption)
        except Exception:
            _save_info["dirty"] = True
            raise

        _backup.update(
            hash=current, users=users, last_push=time.time(),
            last_ok=datetime.now(timezone(timedelta(hours=6))).strftime("%Y-%m-%d %H:%M:%S"),
        )
        _backup["warned"].discard("fail")
        if len(raw) > 18 * 1024 * 1024:
            await _warn_once(bot, "size", "🚨 ব্যাকআপ ফাইল ২০MB সীমার কাছে! পুরনো ডাটা কমাতে হবে।")

        if time.time() - _backup["snapshot"] >= SNAPSHOT_EVERY:
            try:
                await bot.send_document(
                    chat_id=BACKUP_CHAT_ID, document=raw,
                    filename="bot_backup_" + datetime.now(timezone(timedelta(hours=6))).strftime("%Y%m%d_%H%M") + ".json.gz",
                    caption=f"🗄️ স্থায়ী কপি | 👥 {users} জন (মুছবেন না)",
                    disable_notification=True,
                )
                _backup["snapshot"] = time.time()
            except Exception as e:
                logging.warning("Snapshot failed: %s", e)


async def _sync_if_newer(application):
    """ডিপ্লয়ের সময় পুরনো কপি বন্ধ হওয়ার আগে যে শেষ ডাটা লিখে যায়, সেটা তুলে নেয়।"""
    msg = await _pinned_backup(application.bot)
    if msg is None or _boot_of(msg) >= BOOT_ID or not msg.edit_date:
        return
    if msg.edit_date.timestamp() <= _backup["restored_ts"] + 1:
        return
    data = await _download_backup(application.bot, msg)
    ts = float(data.get("_ts", 0))
    # নিজের কোনো পরিবর্তন থাকলে ওপরে চাপাব না
    if ts > _backup["restored_ts"] and _save_info["count"] == _backup["count_at_restore"]:
        _remember_restore(data, ts)


async def db_retry_loop(application):
    warned = False
    while True:
        await asyncio.sleep(30)
        for name, data in list(_db_failed.items()):
            save_json_file(name, data)
        if _db_failed and not warned:
            try:
                await application.bot.send_message(ADMIN_ID, "🚨 ডাটাবেসে সেভ হচ্ছে না! ঠিক না হওয়া পর্যন্ত বট রিস্টার্ট করবেন না।")
                warned = True
            except Exception as e:
                logging.warning("DB warn failed: %s", e)
        elif not _db_failed:
            warned = False


async def og_reminder_loop(application):
    """৩ ও ৬ দিন পূর্ণ হলে অ্যাডমিনকে বাটনসহ মনে করিয়ে দেয়।"""
    while True:
        await asyncio.sleep(600)
        for r in list(old_gmail_db):
            try:
                for state, days, flag in (("pending", OG_HOLD_DAYS, "rem1"), ("adv", OG_FINAL_DAYS, "rem2")):
                    if r.get("s") != state or r.get(flag):
                        continue
                    if bd_now() < datetime.fromisoformat(r["t"]) + timedelta(days=days):
                        continue
                    await application.bot.send_message(
                        ADMIN_ID, "⏰ <b>পেমেন্টের সময় হয়েছে</b>\n\n" + og_text(r),
                        parse_mode="HTML", reply_markup=og_markup(r))
                    r[flag] = 1
                    og_save()
            except Exception as e:
                logging.warning("OG reminder failed: %s", e)


async def auto_backup_loop(application):
    last_sweep = last_sync = 0.0
    while True:
        await asyncio.sleep(2)
        now = time.time()
        try:
            fresh = now - BOOT_ID < 300 and _save_info["count"] == _backup["count_at_restore"]
            if fresh and now - last_sync >= 15:
                last_sync = now
                await _sync_if_newer(application)
            changed = _save_info["dirty"] and now - _backup["last_push"] >= BACKUP_GAP
            if changed or now - last_sweep >= BACKUP_SWEEP:
                last_sweep = _backup["last_push"] = now
                await push_backup(application)
                _backup["error"] = False
        except asyncio.CancelledError:
            raise
        except Exception as e:
            _backup["error"] = True
            await _warn_once(application.bot, "fail", f"⚠️ অটো ব্যাকআপ হচ্ছে না: {e}")


async def on_startup(application):
    await restore_on_start(application)
    await setup_menu_commands(application)
    application.bot_data["hold_task"] = asyncio.get_running_loop().create_task(fb_hold_loop(application))
    _backup["task"] = asyncio.get_running_loop().create_task(auto_backup_loop(application))
    application.bot_data["og_task"] = asyncio.get_running_loop().create_task(og_reminder_loop(application))
    application.bot_data["db_task"] = asyncio.get_running_loop().create_task(db_retry_loop(application))
    application.bot_data["stock_task"] = asyncio.get_running_loop().create_task(stock_watch_loop(application))


async def on_stop(application):
    """রিস্টার্ট/ডিপ্লয়ে বন্ধ হওয়ার ঠিক আগে শেষ ব্যাকআপ।"""
    if _backup["task"]:
        # চলমান আপলোড মাঝপথে না কাটতে আগে লক নিই
        async with _backup_lock:
            _backup["task"].cancel()
    try:
        await push_backup(application)
    except Exception as e:
        logging.error("Final backup failed: %s", e)


async def backup_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/backup : সব ডাটা এক ফাইলে অ্যাডমিনকে পাঠায়।"""
    if update.effective_user.id != ADMIN_ID:
        return
    await update.message.reply_document(
        document=build_backup_bytes(),
        filename="bot_backup_" + datetime.now(timezone(timedelta(hours=6))).strftime("%Y%m%d_%H%M") + ".json.gz",
        caption=(
            f"💾 ব্যাকআপ ফাইল\n👥 ইউজার: {len(user_data_db)} জন\n"
            f"🔄 শেষ অটো ব্যাকআপ: {_backup['last_ok'] or 'এখনও হয়নি'}\n"
            "ফিরিয়ে আনতে: এই ফাইলটা বটে পাঠিয়ে ক্যাপশনে /restore লিখুন।"
        ),
    )


async def restore_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """ব্যাকআপ ফাইল পাঠিয়ে ক্যাপশনে /restore লিখলে সব ডাটা ফিরে আসে।"""
    if update.effective_user.id != ADMIN_ID:
        return
    try:
        tg_file = await update.message.document.get_file()
        data = parse_backup(bytes(await tg_file.download_as_bytearray()))
    except Exception:
        await update.message.reply_text("⚠️ ফাইলটা ঠিক নেই। ব্যাকআপ ফাইলই পাঠান।")
        return

    # ভুল ফাইল দিলে ফেরার পথ: রিস্টোরের আগের ডাটার একটা কপি পাঠিয়ে রাখা
    try:
        await update.message.reply_document(
            document=build_backup_bytes(), filename="bot_backup_before_restore.json.gz",
            caption="🛟 রিস্টোরের আগের ডাটার কপি। দরকার হলে এটা দিয়ে আগের অবস্থায় ফিরতে পারবেন।",
        )
    except Exception as e:
        logging.warning("Pre-restore copy failed: %s", e)
        await update.message.reply_text("⚠️ আগের ডাটার কপি রাখা যায়নি, তাই রিস্টোর করা হয়নি। আবার চেষ্টা করুন।")
        return

    apply_backup(data)
    _backup.update(users=len(user_data_db), hash=None)
    _backup["warned"].clear()
    await update.message.reply_text(
        f"✅ রিস্টোর সম্পন্ন!\n👥 ইউজার: {len(user_data_db)} জন\n"
        f"🕒 ব্যাকআপের সময়: {data.get('_created', 'অজানা')}"
    )


async def backupcheck_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/backupcheck : পিন করা ব্যাকআপ সত্যিই নামিয়ে পড়া যায় কি না যাচাই করে।"""
    if update.effective_user.id != ADMIN_ID:
        return
    lines = ["🩺 ব্যাকআপ পরীক্ষা"]
    for n, chat_id in enumerate(BACKUP_CHATS, 1):
        try:
            msg = await _pinned_backup(context.bot, chat_id)
            if msg is None:
                lines.append(f"\n{n}. ❌ পিন করা ব্যাকআপ নেই")
                continue
            data = await _download_backup(context.bot, msg)
            tt = data.get("tiktok_stock.json") or {}
            lines.append(
                f"\n{n}. ✅ ফাইল ঠিক আছে\n🕒 {data.get('_created', 'অজানা')}\n"
                f"👥 ইউজার: {len(data.get('user_stats.json', {}))}\n"
                f"🎵 টিকটক নাম: {len(tt.get('names', []))}, পাসওয়ার্ড: {len(tt.get('passwords', []))}\n"
                f"📦 সাইজ: {msg.document.file_size / 1024 / 1024:.2f} MB / 20 MB"
            )
        except Exception as e:
            lines.append(f"\n{n}. ❌ পড়া যাচ্ছে না: {e}")
    if not BACKUP_CHAT_ID_2:
        lines.append("\n⚠️ দ্বিতীয় কপি বন্ধ। BACKUP_CHAT_ID_2 সেট করলে চালু হবে।")
    await update.message.reply_text("\n".join(lines))


# ============ /start ============
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    stats = get_user_stats(user.id)
    is_new = not stats.get("join_bonus_given")  # ভেরিফাই করা হয়নি = নতুন ইউজার
    save_user_id(user.id)
    stats["name"] = user.full_name or user.first_name or ""
    stats["username"] = user.username or ""

    if context.args and is_new and not stats["referred_by"] and not stats.get("completed", 0):
        try:
            ref_id = int(context.args[0])
            if ref_id != user.id and str(ref_id) in user_data_db:
                ref_stats = get_user_stats(ref_id)
                stats["referred_by"] = ref_id
                ref_stats["ref_count"] += 1
                save_user_stats()
                await safe_send(
                    context,
                    ref_id,
                    tr(get_lang(ref_id), "ref_joined", name=user.first_name),
                )
        except Exception:
            pass

    if user.id != ADMIN_ID and stats.get("join_bonus_given", True):
        # নতুন ইউজার আগে ভাষা বাছাই করবে, তারপর জয়েন+ভেরিফাই; এই চেক শুধু আগের ইউজারদের জন্য
        status = await is_channel_member(context.bot, user.id)
        if status is False:
            _joined_cache.pop(user.id, None)
            await send_join_prompt(update.message)
            return
        if status is True:
            _joined_cache[user.id] = time.time()

    welcome_text = (
        f"🎉 স্বাগতম, {user.first_name}!\n"
        "💰 জিমেইল, ফেসবুক ও ইনস্টাগ্রামের কাজ করে ঘরে বসে ইনকাম করুন। 📲\n"
        "🌍 Welcome / مرحبًا / स्वागत है 🙏"
    )
    if not is_new:
        # পুরনো ইউজার: শুধু ওয়েলকাম, ভাষা বাছাই নয়
        await update.message.reply_text(
            welcome_text, reply_markup=get_main_keyboard(stats.get("lang", "bn"))
        )
        return
    await update.message.reply_text(welcome_text)
    await update.message.reply_text(
        "ভাষা নির্বাচন করুন / Select your language\n"
        "اختر لغتك / अपनी भाषा चुनें",
        reply_markup=lang_keyboard(),
    )


# ============ দৈনিক রিপোর্ট: কে কয়টি অ্যাকাউন্ট জমা দিয়েছে ============
BD_TZ = timezone(timedelta(hours=6))   # বাংলাদেশ সময়; রাত ১২টায় নতুন দিন শুরু
KIND_ICON = {"gmail": "📧", "fb": "📘", "ig": "📷", "tt": "🎵"}
KIND_NAME = {"gmail": "জিমেইল", "fb": "ফেসবুক", "ig": "ইনস্টাগ্রাম", "tt": "টিকটক"}
STATUS_ICON = {"pending": "⏳", "ok": "✅", "bad": "❌", "late": "⚠️"}


def bd_now():
    return datetime.now(BD_TZ)


def log_submission(user, kind, ident, label=None, dup=False, pw=None):
    """ইউজার একটি অ্যাকাউন্ট জমা দিলে রেকর্ডে তোলে। dup=True হলে ডুপ্লিকেট সন্দেহের চিহ্ন বসে।"""
    n = bd_now()
    _ent = {
        "t": n.isoformat(timespec="seconds"),
        "d": n.strftime("%Y-%m-%d"),
        "u": user.id,
        "n": getattr(user, "full_name", None) or getattr(user, "first_name", None) or "",
        "un": getattr(user, "username", None) or "",
        "k": kind,
        "i": ident or "",
        "f": label or "",   # ফেসবুকের ক্ষেত্রে অ্যাকাউন্টের ফার্স্ট নেম
        "s": "pending",
        **({"x": 1} if dup else {}),
        **({"pw": pw} if pw else {}),   # রিভিউ প্যানেলে পাসওয়ার্ড অনুযায়ী ভাগ করতে
    }
    activity_log.append(_ent)
    save_json_file(ACTIVITY_FILE, activity_log)
    # অ্যাডমিন লগ থেকে এন্ট্রি মুছলেও সক্রিয়তার হিসাব ঠিক থাকতে ইউজারের নিজের রেকর্ডে তারিখ রাখি
    get_user_stats(user.id)["last_work"] = n.strftime("%Y-%m-%d")
    save_user_stats()
    return _ent


def update_log_status(uid, kind, ident, status):
    """এডমিন সম্পূর্ণ/রিজেক্ট/পরে-নষ্ট করলে রেকর্ডের চিহ্ন বদলায়।"""
    want = ("ok",) if status == "late" else ("pending",)
    for e in reversed(activity_log):
        if e["u"] == uid and e["k"] == kind and e["s"] in want and (not ident or not e["i"] or e["i"] == ident):
            e["s"] = status
            if status in ("ok", "bad"):
                e["rd"] = bd_now().strftime("%Y-%m-%d")   # কোন দিন নিষ্পত্তি হয়েছে (ডেইলি রিপোর্টের জন্য)
            if status == "ok":
                e["pr"] = float(sget(TASK_PRICE_KEY.get(kind, "gmail_price")))
                e["sp"] = float(sget(SELL_PRICE_KEY.get(kind, "sell_gmail_price")) or 0)   # বিক্রির দাম (আয়)
            if status == "late":
                e["ld"] = bd_now().strftime("%Y-%m-%d")   # কোন দিন নষ্ট ধরা হলো (লাভ-ক্ষতির হিসাবের জন্য)
            save_json_file(ACTIVITY_FILE, activity_log)
            return e
    return None


def parse_report_date(text):
    text = (text or "").strip()
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d-%m", "%d/%m"):
        try:
            d = datetime.strptime(text, fmt)
            if "%Y" not in fmt:
                d = d.replace(year=bd_now().year)
            return d.date()
        except ValueError:
            continue
    return None


def report_range(spec):
    """spec: today | yest | 7 | all | YYYY-MM-DD  →  (শুরুর তারিখ, শেষ তারিখ, শিরোনাম)"""
    today = bd_now().date()
    if spec == "today":
        return today, today, f"আজ ({today:%d-%m-%Y})"
    if spec == "yest":
        y = today - timedelta(days=1)
        return y, y, f"গতকাল ({y:%d-%m-%Y})"
    if spec == "7":
        a = today - timedelta(days=6)
        return a, today, f"শেষ ৭ দিন ({a:%d-%m} থেকে {today:%d-%m-%Y})"
    if spec == "all":
        return datetime(2000, 1, 1).date(), today, "সব সময়"
    d = parse_report_date(spec)
    if d is None:
        return None
    return d, d, f"{d:%d-%m-%Y}"


def report_entries(a, b):
    sa, sb = a.strftime("%Y-%m-%d"), b.strftime("%Y-%m-%d")
    return [e for e in activity_log if sa <= e["d"] <= sb and e.get("k") in KIND_ICON and not e.get("hid")]


def _user_title(e):
    t = esc(e["n"] or "অজানা")
    if e.get("un"):
        t += f" (@{esc(e['un'])})"
    return t


def report_summary_text(spec):
    r = report_range(spec)
    if r is None:
        return None
    a, b, label = r
    entries = report_entries(a, b)
    users = {}
    for e in entries:
        u = users.setdefault(e["u"], {"e": e, "gmail": 0, "fb": 0, "ig": 0, "tt": 0})
        u[e["k"]] += 1
        u["e"] = e
    tot = {k: sum(1 for e in entries if e["k"] == k) for k in KIND_ICON}
    out = (
        f"📊 <b>রিপোর্ট: {label}</b>\n━━━━━━━━━━━━━━━━━━\n"
        f"👥 ইউজার: <b>{len(users)}</b> জন\n"
        f"📧 জিমেইল: <b>{tot['gmail']}</b> টি\n"
        f"📘 ফেসবুক: <b>{tot['fb']}</b> টি\n"
        f"📷 ইনস্টাগ্রাম: <b>{tot['ig']}</b> টি\n"
        f"🎵 টিকটক: <b>{tot['tt']}</b> টি\n"
        f"🧮 মোট: <b>{len(entries)}</b> টি\n━━━━━━━━━━━━━━━━━━"
    )
    if not entries:
        return out + "\n\n📭 এই সময়ে কেউ কোনো অ্যাকাউন্ট জমা দেয়নি।"
    ranked = sorted(users.items(), key=lambda kv: -sum(kv[1][k] for k in KIND_ICON))
    lines = []
    for i, (uid, u) in enumerate(ranked[:40], 1):
        parts = " ".join(f"{KIND_ICON[k]}{u[k]}" for k in KIND_ICON if u[k])
        lines.append(f"{i}. {_user_title(u['e'])} <code>{uid}</code> — {parts}")
    more = f"\n... আরও {len(ranked) - 40} জন (বিস্তারিতে দেখুন)" if len(ranked) > 40 else ""
    return out + "\n\n" + "\n".join(lines) + more + "\n\n⏳ অপেক্ষায়  ✅ সম্পূর্ণ  ❌ রিজেক্ট  ⚠️ পরে নষ্ট"


def report_detail_chunks(spec):
    """ইউজার ধরে ধরে প্রতিটি অ্যাকাউন্টের ইউজারনেম/জিমেইল/UID সহ তালিকা।"""
    r = report_range(spec)
    a, b, label = r
    entries = report_entries(a, b)
    multi = a != b
    by_user = {}
    for e in entries:
        by_user.setdefault(e["u"], []).append(e)
    blocks = []
    for uid, es in sorted(by_user.items(), key=lambda kv: -len(kv[1])):
        lines = [f"👤 <b>{_user_title(es[-1])}</b> <code>{uid}</code> — মোট {len(es)} টি"]
        for e in es:
            when = (e["d"][5:] + " " if multi else "") + e["t"][11:16]
            lines.append(f"  {KIND_ICON[e['k']]} <code>{esc(e['i'] or 'অজানা')}</code> {STATUS_ICON.get(e['s'], '')}{'🚩' if e.get('x') else ''} {when}")
        blocks.append("\n".join(lines))
    chunks, cur = [], f"📋 <b>বিস্তারিত: {label}</b>\n"
    for blk in blocks:
        if len(cur) + len(blk) > 3600:
            chunks.append(cur)
            cur = ""
        cur += "\n" + blk + "\n"
    chunks.append(cur)
    return chunks


def report_markup(spec):
    return InlineKeyboardMarkup([
        [
            ibtn("📅 আজ", callback_data="rep:today", style=BLUE if spec == "today" else None),
            ibtn("গতকাল", callback_data="rep:yest", style=BLUE if spec == "yest" else None),
            ibtn("৭ দিন", callback_data="rep:7", style=BLUE if spec == "7" else None),
            ibtn("সব", callback_data="rep:all", style=BLUE if spec == "all" else None),
        ],
        [ibtn("📋 ইউজারনেমসহ বিস্তারিত", callback_data=f"repdet:{spec}", style=GREEN)],
        [ibtn("🗑️ এই তালিকা মুছুন", callback_data=f"repdel:{spec}", style=RED)],
    ])


async def report_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/report — আজকের রিপোর্ট। /report 2026-12-02 বা /report 02-12 — নির্দিষ্ট তারিখ।
    /report yest, /report 7, /report all"""
    if update.effective_user.id != ADMIN_ID:
        return
    spec = (context.args[0].strip() if context.args else "today")
    spec = {"gotokal": "yest", "yesterday": "yest", "week": "7"}.get(spec.lower(), spec.lower())
    if spec not in ("today", "yest", "7", "all"):
        d = parse_report_date(spec)
        if d is None:
            await update.message.reply_text(
                "ব্যবহার: /report — আজ\n/report yest — গতকাল\n/report 7 — শেষ ৭ দিন\n"
                "/report 02-12 বা /report 2026-12-02 — নির্দিষ্ট তারিখ\n/report all — সব"
            )
            return
        spec = d.strftime("%Y-%m-%d")
    await update.message.reply_text(
        report_summary_text(spec), parse_mode="HTML", reply_markup=report_markup(spec)
    )


async def report_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if update.effective_user.id != ADMIN_ID:
        await query.answer()
        return
    action, _, spec = query.data.partition(":")
    await query.answer()
    r = report_range(spec)
    if r is None:
        return

    async def show(text, markup):
        try:
            await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
        except Exception:
            pass

    if action == "rep":
        await show(report_summary_text(spec), report_markup(spec))
    elif action == "repdet":
        for chunk in report_detail_chunks(spec):
            await query.message.reply_text(chunk, parse_mode="HTML")
    elif action == "repdel":
        n = len(report_entries(r[0], r[1]))
        await show(
            f"⚠️ <b>{r[2]}</b> এর <b>{n}</b> টি রেকর্ড মুছে ফেলবেন? এটা আর ফেরানো যাবে না।",
            InlineKeyboardMarkup([[
                ibtn("⚠️ হ্যাঁ, মুছুন", callback_data=f"repdelyes:{spec}", style=RED),
                ibtn("↩️ না", callback_data=f"rep:{spec}", style=GREEN),
            ]]),
        )
    elif action == "repdelyes":
        # রেকর্ড আসলে মোছা হয় না, শুধু রিপোর্ট থেকে লুকানো হয়, যাতে লাভ-ক্ষতি ও "পরে নষ্ট" বাটন ঠিক থাকে।
        # অপেক্ষমাণ কাজ তালিকায় থেকে যায়।
        removed = 0
        for e in report_entries(r[0], r[1]):
            if e.get("s") != "pending":
                e["hid"] = 1
                removed += 1
        save_json_file(ACTIVITY_FILE, activity_log)
        await show(f"🗑️ {removed} টি রেকর্ড মুছে ফেলা হয়েছে।\n\n" + report_summary_text(spec), report_markup(spec))


# ============ অ্যাডমিন কমান্ড ============
async def online_notice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    for uid in load_registered_users():
        await safe_send(context, uid, tr(get_lang(uid), "online"))
    await update.message.reply_text("✅ অনলাইন নোটিশ পাঠানো হয়েছে!")


async def notice_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    txt = update.message.text.replace("/notice", "", 1).strip()
    if not txt:
        await update.message.reply_text("ব্যবহার: /notice [লেখা]")
        return
    for uid in load_registered_users():
        await safe_send(context, uid, tr(get_lang(uid), "notice", text=txt))
    await update.message.reply_text("✅ নোটিশ পাঠানো হয়েছে!")


async def add_task(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    txt = update.message.text.replace("/addtask", "", 1).strip()
    if not txt:
        await update.message.reply_text("ব্যবহার: /addtask [কাজের বিবরণ]")
        return
    gmail_tasks.append(txt)
    save_json_file(GMAIL_FILE, gmail_tasks)
    await update.message.reply_text(
        f"✅ জিমেইল কাজ যোগ করা হয়েছে! মোট: {len(gmail_tasks)} টি।"
    )


async def clear_tasks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    gmail_tasks.clear()
    save_json_file(GMAIL_FILE, gmail_tasks)
    await update.message.reply_text("🗑️ সমস্ত জিমেইল কাজ মুছে ফেলা হয়েছে!")


# ---------- ফেসবুক স্টক: সহজে একটা/দুইটা বা অনেকগুলো একসাথে যোগ ----------
def parse_fb_lines(body):
    """প্রতি লাইনে: প্রথম নাম | শেষ নাম | পাসওয়ার্ড   ( | । ট্যাব দিয়ে আলাদা; নাম এক শব্দের হলে স্পেস দিয়েও চলে )"""
    ok, bad = [], []
    for raw in (body or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        line = re.sub(r"^\d+\s*[.)]\s+", "", line)  # "1. " / "2) " নম্বর থাকলে বাদ
        if re.search(r"[|।｜\t]", line):
            parts = [x.strip() for x in re.split(r"[|।｜\t]", line)]
        else:
            parts = line.split()
        if len(parts) != 3 or not all(parts):
            bad.append(raw.strip())
            continue
        ok.append({"first_name": parts[0], "last_name": parts[1], "password": parts[2]})
    return ok, bad


def add_fb_accounts(accs):
    """স্টকে যোগ করে। একই (নাম+পাসওয়ার্ড) আগে থেকে থাকলে বাদ। return: (যোগ হয়েছে, ডুপ্লিকেট)"""
    seen = {(a["first_name"], a["last_name"], a["password"]) for a in fb_accounts}
    added = dups = 0
    for a in accs:
        k = (a["first_name"], a["last_name"], a["password"])
        if k in seen:
            dups += 1
            continue
        seen.add(k)
        fb_accounts.append(a)
        added += 1
    if added:
        save_json_file(FB_ACCOUNTS_FILE, fb_accounts)
    return added, dups


def fb_panel_text():
    return (
        "📘 <b>ফেসবুক অ্যাকাউন্ট স্টক</b>\n\n"
        f"📦 স্টকে আছে: <b>{len(fb_accounts)}</b> টি\n\n"
        "নিচের বাটন দিয়ে যোগ করুন 👇"
    )


def fb_panel_markup():
    return InlineKeyboardMarkup([
        [ibtn("➕ ১-২টা যোগ করুন", callback_data="fbadm_one", style=BLUE)],
        [ibtn("📥 অনেকগুলো একসাথে", callback_data="fbadm_many", style=GREEN)],
        [ibtn("🧩 নাম → পদবি → পাসওয়ার্ড দিয়ে বানান", callback_data="fbadm_bulk3", style=BLUE)],
        [ibtn("🔑 পাসওয়ার্ড বদলান", callback_data="fbadm_pw", style=BLUE)],
        [
            ibtn("📋 স্টক দেখুন", callback_data="fbadm_list"),
            ibtn("🗑️ সব মুছুন", callback_data="fbadm_clear", style=RED),
        ],
    ])


def fb_mode_markup():
    return InlineKeyboardMarkup([[ibtn("✅ শেষ করুন", callback_data="fbadm_done", style=GREEN)]])


FB_ONE_PROMPTS = (
    "১️⃣ প্রথম নাম (First Name) লিখুন:",
    "২️⃣ শেষ নাম (Last Name) লিখুন:",
    "3️⃣ পাসওয়ার্ড লিখুন:",
)

FB_MANY_HELP = (
    "📥 <b>অনেকগুলো একসাথে যোগ</b>\n\n"
    "প্রতি লাইনে একটা করে লিখে পাঠান:\n"
    "<code>রাকিব | হাসান | Pass@123\n"
    "তানভীর | আহমেদ | Fb@98765</code>\n\n"
    "• আলাদা করতে <code>|</code> অথবা <code>।</code> চলবে\n"
    "• নাম এক শব্দের হলে স্পেস দিয়েও চলবে: <code>রাকিব হাসান Pass@123</code>\n"
    "• একটা <b>.txt ফাইল</b> পাঠালেও সব লাইন যোগ হবে\n"
    "• একাধিকবার মেসেজ পাঠাতে পারেন। শেষে ✅ চাপুন।"
)


async def read_doc_text(doc):
    """.txt ফাইলের লেখা পড়ে (ব্যর্থ হলে None)।"""
    if (doc.file_size or 0) > 1_000_000:
        return None
    try:
        raw = bytes(await (await doc.get_file()).download_as_bytearray())
        try:
            return raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            return raw.decode("latin-1")
    except Exception:
        return None


def name_lines(text):
    """প্রতি লাইনে একটা নাম; "1. " নম্বর থাকলে বাদ।"""
    return [re.sub(r"^\d+\s*[.)]\s+", "", l.strip()) for l in (text or "").splitlines() if l.strip()]


async def fb_bulk_input(msg, context, mode, text):
    ud = context.user_data
    if mode == "b_first":
        names = name_lines(text)
        if not names:
            await msg.reply_text("❌ কোনো নাম পাওয়া যায়নি। প্রতি লাইনে একটা প্রথম নাম পাঠান:", reply_markup=fb_mode_markup())
            return
        ud["fb_bulk_first"] = names
        ud["fb_add_mode"] = "b_last"
        await msg.reply_text(
            f"✅ {len(names)} টি প্রথম নাম পেয়েছি।\n\n২️⃣ এবার <b>শেষ নাম (Last Name)</b> পাঠান — "
            f"প্রতি লাইনে একটা, ঠিক <b>{len(names)}</b> টি, একই ক্রমে:",
            parse_mode="HTML", reply_markup=fb_mode_markup(),
        )
    elif mode == "b_last":
        firsts = ud.get("fb_bulk_first", [])
        lasts = name_lines(text)
        if len(lasts) != len(firsts):
            await msg.reply_text(
                f"❌ প্রথম নাম {len(firsts)} টি, কিন্তু আপনি শেষ নাম দিয়েছেন {len(lasts)} টি। "
                f"ঠিক {len(firsts)} টি পাঠান:",
                reply_markup=fb_mode_markup(),
            )
            return
        ud["fb_bulk_last"] = lasts
        ud["fb_add_mode"] = "b_pw"
        await msg.reply_text(
            "3️⃣ এবার সব অ্যাকাউন্টের জন্য <b>একটাই পাসওয়ার্ড</b> পাঠান (কমপক্ষে ৬ অক্ষর, স্পেস ছাড়া):",
            parse_mode="HTML", reply_markup=fb_mode_markup(),
        )
    else:
        pw = (text or "").strip()
        if len(pw) < 6 or re.search(r"\s", pw):
            await msg.reply_text("❌ পাসওয়ার্ড কমপক্ষে ৬ অক্ষরের, স্পেস ছাড়া। আবার লিখুন:", reply_markup=fb_mode_markup())
            return
        firsts, lasts = ud.pop("fb_bulk_first", []), ud.pop("fb_bulk_last", [])
        ud.pop("fb_add_mode", None)
        accs = [{"first_name": f, "last_name": l, "password": pw} for f, l in zip(firsts, lasts)]
        added, dups = add_fb_accounts(accs)
        out = f"✅ {added} টি ফেসবুক কাজ তৈরি হয়েছে! 📦 স্টকে মোট: {len(fb_accounts)} টি।\n🔑 সবার পাসওয়ার্ড: <code>{esc(pw)}</code>"
        if dups:
            out += f"\n♻️ {dups} টি আগে থেকেই ছিল (বাদ দেওয়া হয়েছে)।"
        await msg.reply_text(out, parse_mode="HTML", reply_markup=fb_panel_markup())


async def fb_panel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    context.user_data.pop("fb_add_mode", None)
    context.user_data.pop("fb_add_vals", None)
    await update.message.reply_text(
        fb_panel_text(), parse_mode="HTML", reply_markup=fb_panel_markup()
    )


async def add_fb_account(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/addfb → প্যানেল। /addfb নাম | পদবি | পাসওয়ার্ড (একাধিক লাইনেও চলে) → সরাসরি যোগ।"""
    if update.effective_user.id != ADMIN_ID:
        return
    parts_msg = (update.message.text or "").split(None, 1)
    body = parts_msg[1] if len(parts_msg) > 1 else ""
    if not body.strip():
        await fb_panel_cmd(update, context)
        return
    ok, bad = parse_fb_lines(body)
    added, dups = add_fb_accounts(ok)
    msg = f"✅ {added} টি ফেসবুক অ্যাকাউন্ট যোগ হয়েছে! 📦 স্টকে মোট: {len(fb_accounts)} টি।"
    if dups:
        msg += f"\n♻️ {dups} টি আগে থেকেই ছিল (বাদ দেওয়া হয়েছে)।"
    if bad:
        msg += "\n\n⚠️ ভুল ফরম্যাটের লাইন (যোগ হয়নি):\n" + "\n".join(bad[:10])
    await update.message.reply_text(msg)


async def fb_add_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """অ্যাডমিন যোগ-মোডে থাকলে (বা .txt ফাইলে ক্যাপশন /addfb দিলে) পাঠানো লেখা/ফাইল থেকে অ্যাকাউন্ট যোগ করে।"""
    msg = update.message
    if msg is None or update.effective_user.id != ADMIN_ID:
        return
    ig_mode = context.user_data.get("ig_pw_mode")
    cap = (msg.caption or "").strip().lower().split()
    if msg.document is not None and cap and cap[0].split("@")[0] == "/addig":
        ig_mode = "add"
    if ig_mode:
        if msg.document is not None and ig_mode == "add":
            try:
                raw = bytes(await (await msg.document.get_file()).download_as_bytearray())
                try:
                    file_text = raw.decode("utf-8-sig")
                except UnicodeDecodeError:
                    file_text = raw.decode("latin-1")
            except Exception:
                await msg.reply_text("❌ ফাইলটি পড়া যায়নি।", reply_markup=ig_mode_markup())
                raise ApplicationHandlerStop
            names, bad = ig_parse_usernames(file_text)
            added, dups = ig_add_usernames(names)
            await msg.reply_text(
                ig_add_report(added, dups, bad) + "\n\nআরও পাঠান, অথবা শেষ হলে ✅ চাপুন।",
                reply_markup=ig_mode_markup(),
            )
        elif msg.document is not None:
            await msg.reply_text("✍️ লেখা পাঠান (ফাইল নয়)।", reply_markup=ig_mode_markup())
        else:
            await ig_pw_input(msg, context, ig_mode)
        raise ApplicationHandlerStop
    mode = context.user_data.get("fb_add_mode")
    doc = msg.document
    is_file_cmd = doc is not None and (msg.caption or "").strip().lower().startswith("/addfb")
    if not mode and not is_file_cmd:
        if msg.text and not msg.text.startswith("/"):
            await tiktok_flow_router(update, context)   # একই গ্রুপে থাকায় এখান থেকেই পাঠাতে হয়
        return  # সাধারণ মেসেজ, অন্য হ্যান্ডলার দেখবে

    if mode in ("b_first", "b_last", "b_pw"):
        text = msg.text or ""
        if doc is not None:
            text = await read_doc_text(doc)
            if text is None:
                await msg.reply_text("❌ ফাইলটি পড়া যায়নি।", reply_markup=fb_mode_markup())
                raise ApplicationHandlerStop
        await fb_bulk_input(msg, context, mode, text)
        raise ApplicationHandlerStop

    if mode in ("pw_same", "pw_lines"):
        if doc is not None:
            await msg.reply_text("✍️ লেখা পাঠান (ফাইল নয়)।", reply_markup=fb_mode_markup())
        else:
            await fb_pw_input(msg, context, mode)
        raise ApplicationHandlerStop

    if doc is not None:
        if (doc.file_size or 0) > 1_000_000:
            await msg.reply_text("❌ ফাইল অনেক বড় (১ MB এর বেশি)।")
            raise ApplicationHandlerStop
        try:
            f = await doc.get_file()
            raw = bytes(await f.download_as_bytearray())
            try:
                text = raw.decode("utf-8-sig")
            except UnicodeDecodeError:
                text = raw.decode("latin-1")
        except Exception:
            await msg.reply_text("❌ ফাইলটি পড়া যায়নি।")
            raise ApplicationHandlerStop
        bulk = True
    else:
        text = msg.text or ""
        # একটা-একটা মোডে: সাধারণ লেখা হলে ধাপে ধাপে নেয়, লাইন/দাগ থাকলে পুরো লাইন ধরে
        bulk = mode == "many" or "\n" in text.strip() or re.search(r"[|।｜\t]", text)

    if bulk:
        ok, bad = parse_fb_lines(text)
        added, dups = add_fb_accounts(ok)
        out = f"✅ {added} টি যোগ হয়েছে! 📦 স্টকে মোট: {len(fb_accounts)} টি।"
        if dups:
            out += f"\n♻️ {dups} টি আগে থেকেই ছিল (বাদ)।"
        if bad:
            out += f"\n\n⚠️ {len(bad)} লাইন ভুল ফরম্যাট (যোগ হয়নি):\n" + "\n".join(bad[:10])
        out += "\n\nআরও পাঠান, অথবা শেষ হলে ✅ চাপুন।"
        await msg.reply_text(out, reply_markup=fb_mode_markup())
        raise ApplicationHandlerStop

    # ধাপে ধাপে (১টা অ্যাকাউন্ট)
    vals = context.user_data.setdefault("fb_add_vals", [])
    value = text.strip()
    if not value:
        raise ApplicationHandlerStop
    vals.append(value)
    if len(vals) < 3:
        await msg.reply_text(FB_ONE_PROMPTS[len(vals)], reply_markup=fb_mode_markup())
        raise ApplicationHandlerStop
    acc = {"first_name": vals[0], "last_name": vals[1], "password": vals[2]}
    context.user_data["fb_add_vals"] = []
    added, dups = add_fb_accounts([acc])
    if added:
        out = (
            f"✅ যোগ হয়েছে: <code>{esc(acc['first_name'])} | {esc(acc['last_name'])} | {esc(acc['password'])}</code>\n"
            f"📦 স্টকে মোট: {len(fb_accounts)} টি"
        )
    else:
        out = "♻️ এই অ্যাকাউন্ট আগে থেকেই স্টকে আছে।"
    out += "\n\n" + FB_ONE_PROMPTS[0] + "\n(শেষ হলে ✅ চাপুন)"
    await msg.reply_text(out, parse_mode="HTML", reply_markup=fb_mode_markup())
    raise ApplicationHandlerStop


def gen_fb_password():
    """১০ অক্ষরের র‍্যান্ডম পাসওয়ার্ড (বড়/ছোট হাতের অক্ষর + সংখ্যা)।"""
    import secrets
    import string
    while True:
        pw = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(10))
        if any(c.islower() for c in pw) and any(c.isupper() for c in pw) and any(c.isdigit() for c in pw):
            return pw


async def send_pw_report(message, indexes):
    """বদলানো অ্যাকাউন্টের তালিকা (নাম | নতুন পাসওয়ার্ড) পাঠায়; বেশি হলে .txt ফাইলে।"""
    idx = list(indexes)
    lines = [
        f"{i + 1}. {fb_accounts[i]['first_name']} {fb_accounts[i]['last_name']} | {fb_accounts[i]['password']}"
        for i in idx
    ]
    if len(lines) <= 30:
        await message.reply_text(
            "🔑 নতুন পাসওয়ার্ড:\n\n" + "\n".join(esc(l) for l in lines), parse_mode="HTML"
        )
    else:
        await message.reply_document(
            document=io.BytesIO("\n".join(lines).encode("utf-8")),
            filename="fb_new_passwords.txt",
            caption=f"🔑 {len(lines)} টি অ্যাকাউন্টের নতুন পাসওয়ার্ড",
        )


async def fb_pw_input(msg, context, mode):
    """পাসওয়ার্ড বদলানোর মোডে অ্যাডমিনের পাঠানো লেখা প্রক্রিয়া করে।"""
    text = (msg.text or "").strip()
    if not fb_accounts:
        context.user_data.pop("fb_add_mode", None)
        await msg.reply_text("📭 স্টকে কোনো অ্যাকাউন্ট নেই।")
        return
    if mode == "pw_same":
        if len(text) < 6:
            await msg.reply_text("❌ পাসওয়ার্ড কমপক্ষে ৬ অক্ষরের হতে হবে। আবার লিখুন:", reply_markup=fb_mode_markup())
            return
        context.user_data["fb_pw_pending"] = text
        context.user_data.pop("fb_add_mode", None)
        await msg.reply_text(
            f"🔑 স্টকের <b>{len(fb_accounts)}</b> টি অ্যাকাউন্টের পাসওয়ার্ড বদলে "
            f"<code>{esc(text)}</code> করবেন? নাম অপরিবর্তিত থাকবে।",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([[
                ibtn("✅ হ্যাঁ, বদলান", callback_data="fbadm_pwsameyes", style=GREEN),
                ibtn("↩️ না", callback_data="fbadm_back", style=RED),
            ]]),
        )
        return
    pws = [l.strip() for l in text.splitlines() if l.strip()]
    short = [p for p in pws if len(p) < 6]
    if not pws or short or len(pws) > len(fb_accounts):
        err = "❌ "
        if len(pws) > len(fb_accounts):
            err += f"স্টকে মাত্র {len(fb_accounts)} টি অ্যাকাউন্ট, আপনি {len(pws)} টি দিয়েছেন। "
        if short:
            err += "কিছু পাসওয়ার্ড ৬ অক্ষরের কম। "
        await msg.reply_text(err + "ঠিক করে আবার পাঠান:", reply_markup=fb_mode_markup())
        return
    for i, p in enumerate(pws):
        fb_accounts[i]["password"] = p
    save_json_file(FB_ACCOUNTS_FILE, fb_accounts)
    context.user_data.pop("fb_add_mode", None)
    await msg.reply_text(
        f"✅ প্রথম {len(pws)} টি অ্যাকাউন্টের পাসওয়ার্ড বদলানো হয়েছে।", reply_markup=fb_panel_markup()
    )
    await send_pw_report(msg, range(len(pws)))


async def change_fb_pass_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/fbpass all নতুনপাস  — সবার; /fbpass 3 নতুনপাস — ৩ নম্বরের (নাম একই থাকে)"""
    if update.effective_user.id != ADMIN_ID:
        return
    parts = (update.message.text or "").split(None, 2)
    if len(parts) < 3 or len(parts[2].strip()) < 6:
        await update.message.reply_text(
            "ব্যবহার:\n/fbpass all নতুনপাস — স্টকের সবার পাসওয়ার্ড\n"
            "/fbpass 3 নতুনপাস — শুধু ৩ নম্বরের (/fblist এর নম্বর)\n"
            "পাসওয়ার্ড কমপক্ষে ৬ অক্ষর। সহজ বাটন প্যানেলের জন্য /addfb"
        )
        return
    target, pw = parts[1].lower(), parts[2].strip()
    if target == "all":
        for a in fb_accounts:
            a["password"] = pw
        n = len(fb_accounts)
    else:
        try:
            i = int(target)
            assert 1 <= i <= len(fb_accounts)
        except Exception:
            await update.message.reply_text("❌ নম্বর ঠিক নেই। /fblist দেখে সঠিক নম্বর দিন।")
            return
        fb_accounts[i - 1]["password"] = pw
        n = 1
    save_json_file(FB_ACCOUNTS_FILE, fb_accounts)
    await update.message.reply_text(f"✅ {n} টি অ্যাকাউন্টের পাসওয়ার্ড বদলানো হয়েছে।")


async def fb_admin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if update.effective_user.id != ADMIN_ID:
        await query.answer()
        return
    action = query.data[len("fbadm_"):]
    await query.answer()

    async def show(text, markup=None):
        try:
            await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
        except Exception:
            await query.message.reply_text(text, parse_mode="HTML", reply_markup=markup)

    if action == "one":
        context.user_data["fb_add_mode"] = "one"
        context.user_data["fb_add_vals"] = []
        await show(
            "➕ <b>১-২টা অ্যাকাউন্ট যোগ</b>\n\n" + FB_ONE_PROMPTS[0]
            + "\n\n💡 চাইলে একবারেই লিখতে পারেন: <code>রাকিব | হাসান | Pass@123</code>",
            fb_mode_markup(),
        )
    elif action == "many":
        context.user_data["fb_add_mode"] = "many"
        await show(FB_MANY_HELP, fb_mode_markup())
    elif action == "bulk3":
        context.user_data["fb_add_mode"] = "b_first"
        context.user_data.pop("fb_bulk_first", None)
        context.user_data.pop("fb_bulk_last", None)
        await show(
            "🧩 <b>ধাপে ধাপে ফেসবুক কাজ বানান</b>\n\n১️⃣ প্রথমে সবগুলো <b>প্রথম নাম (First Name)</b> পাঠান — "
            "প্রতি লাইনে একটা (.txt ফাইলও চলবে)।\n\nতারপর শেষ নামের তালিকা, শেষে একটা পাসওয়ার্ড। "
            "n-তম প্রথম নামের সাথে n-তম শেষ নাম জোড়া লাগবে।",
            fb_mode_markup(),
        )
    elif action in ("done", "back"):
        context.user_data.pop("fb_add_mode", None)
        context.user_data.pop("fb_add_vals", None)
        context.user_data.pop("fb_bulk_first", None)
        context.user_data.pop("fb_bulk_last", None)
        await show(fb_panel_text(), fb_panel_markup())
    elif action == "list":
        if not fb_accounts:
            await show("📭 স্টকে কোনো ফেসবুক অ্যাকাউন্ট নেই।", fb_panel_markup())
            return
        lines = [
            f"{i}. {esc(a['first_name'])} {esc(a['last_name'])} | {esc(a['password'])}"
            for i, a in enumerate(fb_accounts[:30], 1)
        ]
        more = f"\n... আরও {len(fb_accounts) - 30} টি" if len(fb_accounts) > 30 else ""
        await show(
            f"📘 স্টকে: {len(fb_accounts)} টি\n\n" + "\n".join(lines) + more
            + "\n\n🗑️ একটা মুছতে: <code>/delfb নম্বর</code>",
            fb_panel_markup(),
        )
    elif action == "pw":
        if not fb_accounts:
            await show("📭 স্টকে কোনো অ্যাকাউন্ট নেই।", fb_panel_markup())
            return
        await show(
            f"🔑 <b>পাসওয়ার্ড বদলান</b>\n\n📦 স্টকে {len(fb_accounts)} টি অ্যাকাউন্ট। "
            "নাম/ইউজারনেম যেমন আছে তেমনই থাকবে, শুধু পাসওয়ার্ড বদলাবে।\n\n"
            "কীভাবে বদলাবেন?",
            InlineKeyboardMarkup([
                [ibtn("🔁 সবার একই পাসওয়ার্ড", callback_data="fbadm_pwsame", style=BLUE)],
                [ibtn("🎲 সবার আলাদা র‍্যান্ডম", callback_data="fbadm_pwrand", style=GREEN)],
                [ibtn("📝 লাইন ধরে নিজের দেওয়া", callback_data="fbadm_pwlines")],
                [ibtn("↩️ ফিরে যান", callback_data="fbadm_back")],
            ]),
        )
    elif action == "pwsame":
        context.user_data["fb_add_mode"] = "pw_same"
        await show(
            "🔁 <b>সবার একই পাসওয়ার্ড</b>\n\nনতুন পাসওয়ার্ডটি লিখে পাঠান (কমপক্ষে ৬ অক্ষর):",
            fb_mode_markup(),
        )
    elif action == "pwlines":
        context.user_data["fb_add_mode"] = "pw_lines"
        await show(
            "📝 <b>লাইন ধরে পাসওয়ার্ড</b>\n\nপ্রতি লাইনে একটা করে নতুন পাসওয়ার্ড পাঠান। "
            "স্টকের ১ নম্বর থেকে ক্রমানুসারে বসবে (/fblist এর সিরিয়াল)। "
            f"সর্বোচ্চ {len(fb_accounts)} টি দিতে পারবেন।",
            fb_mode_markup(),
        )
    elif action == "pwrand":
        await show(
            f"🎲 স্টকের <b>{len(fb_accounts)}</b> টি অ্যাকাউন্টের প্রত্যেকের জন্য আলাদা র‍্যান্ডম পাসওয়ার্ড বসাবেন?\n"
            "নাম অপরিবর্তিত থাকবে।",
            InlineKeyboardMarkup([[
                ibtn("✅ হ্যাঁ, বদলান", callback_data="fbadm_pwrandyes", style=GREEN),
                ibtn("↩️ না", callback_data="fbadm_back", style=RED),
            ]]),
        )
    elif action == "pwrandyes":
        for a in fb_accounts:
            a["password"] = gen_fb_password()
        save_json_file(FB_ACCOUNTS_FILE, fb_accounts)
        await show(f"✅ {len(fb_accounts)} টি অ্যাকাউন্টের পাসওয়ার্ড বদলানো হয়েছে।", fb_panel_markup())
        await send_pw_report(query.message, range(len(fb_accounts)))
    elif action == "pwsameyes":
        pw = context.user_data.pop("fb_pw_pending", None)
        if not pw:
            await show("⚠️ পাসওয়ার্ড পাওয়া যায়নি, আবার চেষ্টা করুন।", fb_panel_markup())
            return
        for a in fb_accounts:
            a["password"] = pw
        save_json_file(FB_ACCOUNTS_FILE, fb_accounts)
        await show(
            f"✅ {len(fb_accounts)} টি অ্যাকাউন্টের পাসওয়ার্ড বদলে <code>{esc(pw)}</code> করা হয়েছে।",
            fb_panel_markup(),
        )
    elif action == "clear":
        await show(
            f"⚠️ স্টকের সব <b>{len(fb_accounts)}</b> টি অ্যাকাউন্ট মুছে ফেলবেন?",
            InlineKeyboardMarkup([[
                ibtn("⚠️ হ্যাঁ, মুছুন", callback_data="fbadm_clearyes", style=RED),
                ibtn("↩️ না", callback_data="fbadm_back", style=GREEN),
            ]]),
        )
    elif action == "clearyes":
        fb_accounts.clear()
        save_json_file(FB_ACCOUNTS_FILE, fb_accounts)
        await show("🗑️ স্টকের সব ফেসবুক অ্যাকাউন্ট মুছে ফেলা হয়েছে।\n\n" + fb_panel_text(), fb_panel_markup())


async def del_fb_account(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/delfb 3  অথবা  /delfb 1 4 7 — /fblist এর নম্বর ধরে মুছে ফেলে।"""
    if update.effective_user.id != ADMIN_ID:
        return
    try:
        nums = sorted({int(x) for x in context.args}, reverse=True)
        if not nums:
            raise ValueError
    except ValueError:
        await update.message.reply_text("ব্যবহার: /delfb [নম্বর]  (একাধিক হলে স্পেস দিয়ে: /delfb 1 4 7)")
        return
    removed = 0
    for n in nums:
        if 1 <= n <= len(fb_accounts):
            fb_accounts.pop(n - 1)
            removed += 1
    if removed:
        save_json_file(FB_ACCOUNTS_FILE, fb_accounts)
    await update.message.reply_text(f"🗑️ {removed} টি মুছে ফেলা হয়েছে। 📦 স্টকে আছে: {len(fb_accounts)} টি।")


async def list_fb_accounts(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    if not fb_accounts:
        await update.message.reply_text("📭 স্টকে কোনো ফেসবুক অ্যাকাউন্ট নেই। /addfb দিয়ে যোগ করুন।")
        return
    lines = [
        f"{i}. {a['first_name']} {a['last_name']} | {a['password']}"
        for i, a in enumerate(fb_accounts[:30], 1)
    ]
    more = f"\n... আরও {len(fb_accounts) - 30} টি" if len(fb_accounts) > 30 else ""
    await update.message.reply_text(
        f"📘 স্টকে ফেসবুক অ্যাকাউন্ট: {len(fb_accounts)} টি\n\n" + "\n".join(lines) + more
    )


async def clear_fb_accounts(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    fb_accounts.clear()
    save_json_file(FB_ACCOUNTS_FILE, fb_accounts)
    await update.message.reply_text("🗑️ স্টকের সব ফেসবুক অ্যাকাউন্ট মুছে ফেলা হয়েছে!")


# ফেসবুক কাজের সময় ইউজারকে দেওয়া অ্যাকাউন্ট বাতিল হলে আবার স্টকে ফেরত যায়
def release_fb_account(context):
    acc = context.user_data.pop("fb_account", None)
    context.user_data.pop("fb_uid", None)
    if acc:
        fb_accounts.append(acc)
        save_json_file(FB_ACCOUNTS_FILE, fb_accounts)


def fb_account_text(acc, lang="bn"):
    return tr(
        lang,
        "fb_account",
        first=esc(acc["first_name"]),
        last=esc(acc["last_name"]),
        pw=esc(acc["password"]),
    )


# ---------- ইনস্টাগ্রাম কাজের পাসওয়ার্ড বদলানো ----------
IG_PW_RE = re.compile(r"(?i)((?<![A-Za-z])(?:password|pass|পাসওয়ার্ড)\s*[:：=]\s*)(\S+)")


def ig_task_password(text):
    m = IG_PW_RE.search(text or "")
    return m.group(2) if m else None


def ig_apply_passwords(mapping):
    """mapping: {কাজের সূচক: নতুন পাসওয়ার্ড}। শুধু "Password: ..." এর মানটা বদলায়, বাকি লেখা একই থাকে।
    return: (বদলানো সূচকের তালিকা, বাদ পড়া সংখ্যা — যেগুলোতে Password লাইন নেই)"""
    changed, skipped = [], 0
    for i, pw in mapping.items():
        new, n = IG_PW_RE.subn(lambda m: m.group(1) + pw, instagram_tasks[i], count=1)
        if n:
            instagram_tasks[i] = new
            changed.append(i)
        else:
            skipped += 1
    if changed:
        save_json_file(INSTAGRAM_FILE, instagram_tasks)
    return changed, skipped


IG_TEMPLATE = (
    "👤Username: {username}\n"
    "🔓Password: {password}\n\n"
    "📱উপরের ইউজারনেম এবং পাসওয়ার্ড দিয়ে অ্যাকাউন্ট খুলুন। তারপর নিচে 2FA Set বাটনে ক্লিক করুন😄"
)
IG_USERNAME_RE = re.compile(r"[A-Za-z0-9._]{2,30}")


def ig_clean(text):
    """কপি-পেস্টে ঢুকে পড়া অদৃশ্য অক্ষর (zero-width, BOM, দিক-চিহ্ন ইত্যাদি) সরায়।"""
    return "".join(
        c for c in (text or "")
        if unicodedata.category(c) != "Cf" and c not in "\u034f\ufe0e\ufe0f\u115f\u1160\u3164\uffa0\u2800"
    )


def ig_parse_usernames(text):
    """ইউজারনেম আলাদা করে। চলে: এক/একাধিক নাম, @নাম, প্রোফাইল লিংক,
    "নাম|পাসওয়ার্ড", "নাম:পাসওয়ার্ড", অথবা "Username: .. / Password: .." লেখা।
    return: ([(নাম, পাসওয়ার্ড বা None)], ভুল তালিকা)"""
    names, bad = [], []
    for line in ig_clean(text).splitlines():
        line = line.strip()
        m = re.match(r"(?i)^\W*(?:password|pass|পাসওয়ার্ড)\s*[:：=]\s*(\S+)$", line)
        if m:   # আগের ইউজারনেমটার পাসওয়ার্ড
            if names:
                names[-1] = (names[-1][0], m.group(1))
            continue
        line = re.sub(r"(?i)^\W*user\s*name\s*[:：=\-]?\s*", "", line)
        line = re.sub(r"(?i)(?:https?://)?(?:www\.)?instagram\.com/([A-Za-z0-9._]+)/?(?:\?[^\s,;]*)?", r"\1", line)
        pair = re.fullmatch(r"@?([A-Za-z0-9._]{2,30})\s*[|:]\s*(\S{6,})", line)
        if pair:
            names.append((pair.group(1), pair.group(2)))
            continue
        # নির্দেশনার বাংলা লাইন (টেমপ্লেট পেস্ট করলে) বাদ
        if line.startswith("📱"):
            continue
        for tok in re.split(r"[\s,;|]+", line):
            # ফ্যান্সি/ফুল-উইড্থ অক্ষরকে সাধারণ অক্ষরে আনে
            tok = unicodedata.normalize("NFKC", tok).strip().lstrip("@")
            if not tok:
                continue
            if IG_USERNAME_RE.fullmatch(tok):
                names.append((tok, None))
            else:
                bad.append(tok)
    return names, bad


def ig_add_usernames(names):
    """প্রতিটি (ইউজারনেম, পাসওয়ার্ড) থেকে একটা কাজ বানায়। আগে থেকে থাকলে বাদ।
    return: (যোগ হয়েছে, ডুপ্লিকেট বাদ)"""
    seen = {(extract_ident_from_text("ig", t) or "").lstrip("@").strip(".").lower() for t in instagram_tasks}
    default_pw = str(sget("ig_default_password"))
    added = dups = 0
    for n, pw in names:
        k = n.strip(".").lower()
        if k in seen:
            dups += 1
            continue
        seen.add(k)
        instagram_tasks.append(IG_TEMPLATE.format(username=n, password=pw or default_pw))
        added += 1
    if added:
        save_json_file(INSTAGRAM_FILE, instagram_tasks)
    return added, dups


def ig_add_report(added, dups, bad):
    out = f"✅ {added} টি ইনস্টাগ্রাম কাজ যোগ হয়েছে! 📦 মোট কাজ: {len(instagram_tasks)} টি।"
    if dups:
        out += f"\n♻️ {dups} টি ইউজারনেম আগে থেকেই ছিল (বাদ দেওয়া হয়েছে)।"
    if bad:
        out += f"\n⚠️ {len(bad)} টি ভুল ইউজারনেম (যোগ হয়নি): " + ", ".join(bad[:10])
        odd = sorted({f"U+{ord(c):04X}" for t in bad for c in t if ord(c) > 127})
        if odd:   # চোখে না দেখা অক্ষর থাকলে কোডটা দেখায়
            out += "\n🔍 অস্বাভাবিক অক্ষর: " + ", ".join(odd[:10])
    return out


def ig_panel_text():
    with_pw = sum(1 for t in instagram_tasks if ig_task_password(t))
    return (
        "📷 <b>ইনস্টাগ্রাম কাজের পাসওয়ার্ড</b>\n\n"
        f"📦 মোট কাজ: <b>{len(instagram_tasks)}</b> টি (পাসওয়ার্ড লাইন আছে: {with_pw} টি)\n"
        f"🔓 নতুন কাজের পাসওয়ার্ড: <code>{esc(sget('ig_default_password'))}</code>\n\n"
        "কাজের লেখায় <code>Password: ...</code> লাইনটাই বদলাবে, ইউজারনেম ও বাকি লেখা একই থাকবে 👇"
    )


def ig_panel_markup():
    return InlineKeyboardMarkup([
        [ibtn("➕ ইউজারনেম যোগ করুন", callback_data="igadm_add", style=GREEN)],
        [ibtn("🔁 সবার একই পাসওয়ার্ড", callback_data="igadm_pwsame", style=BLUE)],
        [ibtn("🎲 সবার আলাদা র‍্যান্ডম", callback_data="igadm_pwrand", style=GREEN)],
        [ibtn("📝 লাইন ধরে নিজের দেওয়া", callback_data="igadm_pwlines", style=BLUE)],
        [
            ibtn("📋 তালিকা দেখুন", callback_data="igadm_list"),
            ibtn("🗑️ সব মুছুন", callback_data="igadm_clear", style=RED),
        ],
    ])


def ig_mode_markup():
    return InlineKeyboardMarkup([[ibtn("✅ শেষ করুন", callback_data="igadm_done", style=GREEN)]])


async def send_ig_pw_report(message, indexes):
    lines = []
    for i in indexes:
        who = extract_ident_from_text("ig", instagram_tasks[i]) or f"#{i + 1}"
        lines.append(f"{i + 1}. {who} | {ig_task_password(instagram_tasks[i])}")
    if len(lines) <= 30:
        await message.reply_text("🔑 নতুন পাসওয়ার্ড:\n\n" + "\n".join(esc(l) for l in lines), parse_mode="HTML")
    else:
        await message.reply_document(
            document=io.BytesIO("\n".join(lines).encode("utf-8")),
            filename="ig_new_passwords.txt",
            caption=f"🔑 {len(lines)} টি কাজের নতুন পাসওয়ার্ড",
        )


async def ig_pw_input(msg, context, mode):
    """অ্যাডমিন পাসওয়ার্ড বদলানোর মোডে লেখা পাঠালে।"""
    text = (msg.text or "").strip()
    if mode == "add":
        names, bad = ig_parse_usernames(msg.text or "")
        added, dups = ig_add_usernames(names)
        out = ig_add_report(added, dups, bad)
        await msg.reply_text(out + "\n\nআরও পাঠান, অথবা শেষ হলে ✅ চাপুন।", reply_markup=ig_mode_markup())
        return
    if not instagram_tasks and mode != "pw_same":
        context.user_data.pop("ig_pw_mode", None)
        await msg.reply_text("📭 কোনো ইনস্টাগ্রাম কাজ নেই।")
        return
    if mode == "pw_same":
        if len(text) < 6 or " " in text:
            await msg.reply_text("❌ পাসওয়ার্ড কমপক্ষে ৬ অক্ষরের হতে হবে, স্পেস ছাড়া। আবার লিখুন:", reply_markup=ig_mode_markup())
            return
        context.user_data["ig_pw_pending"] = text
        context.user_data.pop("ig_pw_mode", None)
        await msg.reply_text(
            f"🔑 <b>{len(instagram_tasks)}</b> টি কাজের পাসওয়ার্ড বদলে <code>{esc(text)}</code> করবেন?",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([[
                ibtn("✅ হ্যাঁ, বদলান", callback_data="igadm_pwsameyes", style=GREEN),
                ibtn("↩️ না", callback_data="igadm_back", style=RED),
            ]]),
        )
        return
    pws = [l.strip() for l in text.splitlines() if l.strip()]
    if not pws or any(len(p) < 6 or " " in p for p in pws) or len(pws) > len(instagram_tasks):
        await msg.reply_text(
            f"❌ প্রতি লাইনে একটা পাসওয়ার্ড (৬+ অক্ষর, স্পেস ছাড়া), সর্বোচ্চ {len(instagram_tasks)} টি। ঠিক করে আবার পাঠান:",
            reply_markup=ig_mode_markup(),
        )
        return
    changed, skipped = ig_apply_passwords({i: p for i, p in enumerate(pws)})
    context.user_data.pop("ig_pw_mode", None)
    out = f"✅ {len(changed)} টি কাজের পাসওয়ার্ড বদলানো হয়েছে।"
    if skipped:
        out += f"\n⚠️ {skipped} টিতে Password লাইন না পাওয়ায় বাদ গেছে।"
    await msg.reply_text(out, reply_markup=ig_panel_markup())
    if changed:
        await send_ig_pw_report(msg, changed)


async def add_ig_usernames_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/addig → যোগ-মোড। /addig user1 user2 ... → সরাসরি যোগ।"""
    if update.effective_user.id != ADMIN_ID:
        return
    adm_clear(context)
    context.user_data.pop("fb_add_mode", None)
    parts = (update.message.text or "").split(None, 1)
    if len(parts) < 2:
        context.user_data["ig_pw_mode"] = "add"
        await update.message.reply_text(
            "➕ ইউজারনেমগুলো পাঠান (প্রতি লাইনে একটা, বা .txt ফাইল)। শেষ হলে ✅ চাপুন।\n"
            f"পাসওয়ার্ড বসবে: {sget('ig_default_password')}",
            reply_markup=ig_mode_markup(),
        )
        return
    names, bad = ig_parse_usernames(parts[1])
    added, dups = ig_add_usernames(names)
    await update.message.reply_text(ig_add_report(added, dups, bad))


async def ig_panel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    context.user_data.pop("ig_pw_mode", None)
    await update.message.reply_text(ig_panel_text(), parse_mode="HTML", reply_markup=ig_panel_markup())


async def change_ig_pass_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/igpass → প্যানেল; /igpass all নতুনপাস; /igpass 3 নতুনপাস"""
    if update.effective_user.id != ADMIN_ID:
        return
    parts = (update.message.text or "").split(None, 2)
    if len(parts) == 1:
        await ig_panel_cmd(update, context)
        return
    if len(parts) < 3 or len(parts[2].strip()) < 6 or " " in parts[2].strip():
        await update.message.reply_text(
            "ব্যবহার:\n/igpass all নতুনপাস — সব কাজের পাসওয়ার্ড\n"
            "/igpass 3 নতুনপাস — শুধু ৩ নম্বরের\n/igpass — বাটন প্যানেল\n"
            "পাসওয়ার্ড কমপক্ষে ৬ অক্ষর, স্পেস ছাড়া।"
        )
        return
    target, pw = parts[1].lower(), parts[2].strip()
    if target == "all":
        settings["ig_default_password"] = pw
        save_settings()
        mapping = {i: pw for i in range(len(instagram_tasks))}
    else:
        try:
            i = int(target)
            assert 1 <= i <= len(instagram_tasks)
        except Exception:
            await update.message.reply_text("❌ নম্বর ঠিক নেই। /igpass দিয়ে প্যানেলে তালিকা দেখুন।")
            return
        mapping = {i - 1: pw}
    changed, skipped = ig_apply_passwords(mapping)
    msg = f"✅ {len(changed)} টি কাজের পাসওয়ার্ড বদলানো হয়েছে।"
    if skipped:
        msg += f"\n⚠️ {skipped} টিতে Password লাইন না পাওয়ায় বাদ গেছে।"
    await update.message.reply_text(msg)


async def ig_admin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if update.effective_user.id != ADMIN_ID:
        await query.answer()
        return
    action = query.data[len("igadm_"):]
    await query.answer()
    adm_clear(context)   # পুরনো "খুঁজুন/ব্রডকাস্ট" অপেক্ষা যেন ইউজারনেম গিলে না ফেলে
    context.user_data.pop("fb_add_mode", None)

    async def show(text, markup=None):
        try:
            await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
        except Exception:
            await query.message.reply_text(text, parse_mode="HTML", reply_markup=markup)

    if action in ("done", "back"):
        context.user_data.pop("ig_pw_mode", None)
        await show(ig_panel_text(), ig_panel_markup())
        return
    if action == "add":
        context.user_data["ig_pw_mode"] = "add"
        await show(
            "➕ <b>ইউজারনেম যোগ</b>\n\nঅনেকগুলো ইউজারনেম একসাথে পাঠান, প্রতি লাইনে একটা "
            "(স্পেস বা কমা দিয়েও চলবে, <code>.txt</code> ফাইলও চলবে)।\n"
            "প্রতিটির জন্য আলাদা কাজ বানানো হবে, পাসওয়ার্ড বসবে: "
            f"<code>{esc(sget('ig_default_password'))}</code>\n"
            "একই ইউজারনেম আগে থাকলে বাদ যাবে। একাধিকবার পাঠাতে পারেন, শেষে ✅ চাপুন।",
            ig_mode_markup(),
        )
        return
    if not instagram_tasks and action not in ("list", "pwsame", "pwsameyes"):
        await show("📭 কোনো ইনস্টাগ্রাম কাজ নেই। /addigtask দিয়ে যোগ করুন।")
        return
    if action == "pwsame":
        context.user_data["ig_pw_mode"] = "pw_same"
        await show("🔁 <b>সবার একই পাসওয়ার্ড</b>\n\nনতুন পাসওয়ার্ডটি লিখে পাঠান (কমপক্ষে ৬ অক্ষর):", ig_mode_markup())
    elif action == "pwlines":
        context.user_data["ig_pw_mode"] = "pw_lines"
        await show(
            "📝 <b>লাইন ধরে পাসওয়ার্ড</b>\n\nপ্রতি লাইনে একটা করে নতুন পাসওয়ার্ড পাঠান। "
            f"১ নম্বর কাজ থেকে ক্রমানুসারে বসবে। সর্বোচ্চ {len(instagram_tasks)} টি।",
            ig_mode_markup(),
        )
    elif action == "pwrand":
        await show(
            f"🎲 <b>{len(instagram_tasks)}</b> টি কাজের প্রত্যেকের জন্য আলাদা র‍্যান্ডম পাসওয়ার্ড বসাবেন?",
            InlineKeyboardMarkup([[
                ibtn("✅ হ্যাঁ, বদলান", callback_data="igadm_pwrandyes", style=GREEN),
                ibtn("↩️ না", callback_data="igadm_back", style=RED),
            ]]),
        )
    elif action == "pwrandyes":
        changed, skipped = ig_apply_passwords({i: gen_fb_password() for i in range(len(instagram_tasks))})
        out = f"✅ {len(changed)} টি কাজের পাসওয়ার্ড বদলানো হয়েছে।"
        if skipped:
            out += f"\n⚠️ {skipped} টিতে Password লাইন না পাওয়ায় বাদ গেছে।"
        await show(out + "\n\n" + ig_panel_text(), ig_panel_markup())
        if changed:
            await send_ig_pw_report(query.message, changed)
    elif action == "pwsameyes":
        pw = context.user_data.pop("ig_pw_pending", None)
        if not pw:
            await show("⚠️ পাসওয়ার্ড পাওয়া যায়নি, আবার চেষ্টা করুন।", ig_panel_markup())
            return
        settings["ig_default_password"] = pw
        save_settings()
        changed, skipped = ig_apply_passwords({i: pw for i in range(len(instagram_tasks))})
        out = f"✅ {len(changed)} টি কাজের পাসওয়ার্ড বদলে <code>{esc(pw)}</code> করা হয়েছে। নতুন কাজেও এই পাসওয়ার্ড বসবে।"
        if skipped:
            out += f"\n⚠️ {skipped} টিতে Password লাইন না পাওয়ায় বাদ গেছে।"
        await show(out, ig_panel_markup())
    elif action == "list":
        if not instagram_tasks:
            await show("📭 কোনো ইনস্টাগ্রাম কাজ নেই।", ig_panel_markup())
            return
        lines = ig_list_lines()
        more = f"\n... আরও {len(lines) - 30} টি (সবগুলো নিচের ফাইলে)" if len(lines) > 30 else ""
        await show(
            f"📷 ইনস্টাগ্রাম কাজ: {len(lines)} টি\n\n" + "\n".join(esc(l) for l in lines[:30]) + more
            + "\n\n🗑️ একটা মুছতে: <code>/delig নম্বর</code>",
            ig_panel_markup(),
        )
        if len(lines) > 30:
            await query.message.reply_document(
                document=io.BytesIO("\n".join(lines).encode("utf-8")), filename="ig_tasks.txt",
                caption=f"📷 মোট {len(lines)} টি",
            )
    elif action == "clear":
        await show(
            f"⚠️ সব <b>{len(instagram_tasks)}</b> টি ইনস্টাগ্রাম কাজ মুছে ফেলবেন?",
            InlineKeyboardMarkup([[
                ibtn("⚠️ হ্যাঁ, মুছুন", callback_data="igadm_clearyes", style=RED),
                ibtn("↩️ না", callback_data="igadm_back", style=GREEN),
            ]]),
        )
    elif action == "clearyes":
        instagram_tasks.clear()
        save_json_file(INSTAGRAM_FILE, instagram_tasks)
        await show("🗑️ সব ইনস্টাগ্রাম কাজ মুছে ফেলা হয়েছে।\n\n" + ig_panel_text(), ig_panel_markup())


def ig_list_lines():
    lines = []
    for i, t in enumerate(instagram_tasks, 1):
        who = extract_ident_from_text("ig", t) or "?"
        lines.append(f"{i}. {who} | {ig_task_password(t) or 'পাসওয়ার্ড নেই'}")
    return lines


async def list_ig_tasks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/iglist — স্টকের ইনস্টাগ্রাম কাজের তালিকা (ফেসবুকের /fblist এর মতো)।"""
    if update.effective_user.id != ADMIN_ID:
        return
    if not instagram_tasks:
        await update.message.reply_text("📭 কোনো ইনস্টাগ্রাম কাজ নেই। /addig দিয়ে ইউজারনেম যোগ করুন।")
        return
    lines = ig_list_lines()
    head = f"📷 ইনস্টাগ্রাম কাজ: {len(instagram_tasks)} টি\n\n"
    if len(lines) <= 30:
        await update.message.reply_text(head + "\n".join(lines) + "\n\n🗑️ একটা মুছতে: /delig নম্বর")
    else:
        await update.message.reply_text(head + "\n".join(lines[:30]) + f"\n... আরও {len(lines) - 30} টি (সবগুলো নিচের ফাইলে)")
        await update.message.reply_document(
            document=io.BytesIO("\n".join(lines).encode("utf-8")), filename="ig_tasks.txt",
            caption=f"📷 মোট {len(lines)} টি",
        )


async def del_ig_task(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/delig 3  অথবা  /delig 1 4 7 — /iglist এর নম্বর ধরে মুছে ফেলে।"""
    if update.effective_user.id != ADMIN_ID:
        return
    try:
        nums = sorted({int(x) for x in context.args}, reverse=True)
        if not nums:
            raise ValueError
    except ValueError:
        await update.message.reply_text("ব্যবহার: /delig [নম্বর]  (একাধিক হলে স্পেস দিয়ে: /delig 1 4 7)")
        return
    removed = 0
    for n in nums:
        if 1 <= n <= len(instagram_tasks):
            instagram_tasks.pop(n - 1)
            removed += 1
    if removed:
        save_json_file(INSTAGRAM_FILE, instagram_tasks)
    await update.message.reply_text(f"🗑️ {removed} টি মুছে ফেলা হয়েছে। 📦 বাকি আছে: {len(instagram_tasks)} টি।")


async def add_ig_task(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    parts = (update.message.text or "").split(None, 1)   # /addigtask@botname ও চলে
    txt = parts[1].strip() if len(parts) > 1 else ""
    lines = [l.strip() for l in ig_clean(txt).splitlines() if l.strip()]
    if lines and all(IG_USERNAME_RE.fullmatch(l.lstrip("@")) for l in lines):
        # শুধু ইউজারনেম দিলে পাসওয়ার্ড ও নির্দেশনাসহ পূর্ণ কাজ বানায়
        added, dups = ig_add_usernames([(l.lstrip("@"), None) for l in lines])
        await update.message.reply_text(ig_add_report(added, dups, []))
        return
    if not txt:
        await update.message.reply_text("ব্যবহার: /addigtask [কাজের বিবরণ]")
        return
    instagram_tasks.append(txt)
    save_json_file(INSTAGRAM_FILE, instagram_tasks)
    await update.message.reply_text(
        f"✅ ইনস্টাগ্রাম কাজ যোগ করা হয়েছে! মোট: {len(instagram_tasks)} টি।"
    )


async def clear_ig_tasks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    instagram_tasks.clear()
    save_json_file(INSTAGRAM_FILE, instagram_tasks)
    await update.message.reply_text("🗑️ সমস্ত ইনস্টাগ্রাম কাজ মুছে ফেলা হয়েছে!")










async def set_support_username(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """ব্যবহার: /setsupportuser username (@ ছাড়া বা সহ, দুটোই চলবে)"""
    if update.effective_user.id != ADMIN_ID:
        return
    if not context.args:
        await update.message.reply_text("ব্যবহার: /setsupportuser username")
        return
    uname = context.args[0].lstrip("@").strip()
    settings["support_username"] = uname
    save_settings()
    await update.message.reply_text(f"✅ সাপোর্ট ইউজারনেম এখন @{uname}")


async def set_support_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """ব্যবহার: /setsupportmsg পুরো বার্তা (ইউজার সাপোর্ট বাটনে চাপলে এটাই দেখবে)"""
    if update.effective_user.id != ADMIN_ID:
        return
    text = update.message.text.replace("/setsupportmsg", "", 1).strip()
    if not text:
        await update.message.reply_text("ব্যবহার: /setsupportmsg পুরো বার্তা")
        return
    settings["support_message"] = text
    save_settings()
    await update.message.reply_text("✅ সাপোর্ট বার্তা আপডেট করা হয়েছে।\n\nপ্রিভিউ:\n" + text)


async def reset_support_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    settings["support_message"] = ""
    save_settings()
    await update.message.reply_text(
        "✅ কাস্টম বার্তা সরানো হয়েছে। এখন থেকে শুধু ইউজারনেম দিয়ে ডিফল্ট বার্তা দেখাবে:\n\n"
        + get_support_message()
    )


async def set_referral_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """ব্যবহার: /setreferraltext টেক্সট (রেফারেল বার্তার নিচে এটা যোগ হবে)"""
    if update.effective_user.id != ADMIN_ID:
        return
    text = update.message.text.replace("/setreferraltext", "", 1).strip()
    if not text:
        await update.message.reply_text("ব্যবহার: /setreferraltext টেক্সট")
        return
    settings["referral_extra"] = text
    save_settings()
    await update.message.reply_text("✅ রেফারেল মেসেজে এই লেখা যোগ হবে:\n\n" + text)


async def clear_referral_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    settings["referral_extra"] = ""
    save_settings()
    await update.message.reply_text("✅ রেফারেল মেসেজের অতিরিক্ত লেখা মুছে ফেলা হয়েছে।")


async def set_wd_icon(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/wdicon bkash [কাস্টম ইমোজি] — উইথড্র বাটনে লোগো বসায়; /wdicon bkash off — সরায়।"""
    if update.effective_user.id != ADMIN_ID:
        return
    msg = update.message
    args = context.args or []
    code = args[0].lower() if args else ""
    emoji_id = next((e.custom_emoji_id for e in msg.entities if e.type == "custom_emoji"), None)
    turn_off = len(args) > 1 and args[1].lower() == "off"
    if code not in WD_CODES or not (emoji_id or turn_off):
        await msg.reply_text(
            "ব্যবহার: /wdicon [binance|recharge|bkash|nagad] [কাস্টম ইমোজি]\n"
            "সরাতে: /wdicon bkash off"
        )
        return
    icons = dict(settings.get("wd_icons", {}))
    if turn_off:
        icons.pop(code, None)
    else:
        icons[code] = emoji_id
    settings["wd_icons"] = icons
    save_settings()
    await send_wd_keyboard(msg, "✅ আপডেট হয়েছে। নিচে বাটনগুলো দেখুন:", get_lang(ADMIN_ID))


# ---- দাম পরিবর্তনের সিস্টেম ----
# settings.json এর কোন key টা কোন সার্ভিসের দাম, আর বাটনে কী নামে দেখাবে
PRICE_LABELS = {
    "gmail_price": "📧 জিমেইল কাজ",
    "fb_price": "📘 ফেসবুক কাজ",
    "ig_price": "📷 ইনস্টাগ্রাম কাজ",
    "usd_rate": "🪙 ১ ডলার বিক্রি",
    "old_gmail_price": "📮 পুরাতন জিমেইল",
    "sell_gmail_price": "💹 জিমেইল বিক্রির দাম (আপনার আয়)",
    "sell_fb_price": "💹 ফেসবুক বিক্রির দাম (আপনার আয়)",
    "sell_ig_price": "💹 ইনস্টাগ্রাম বিক্রির দাম (আপনার আয়)",
    "tt_price": "🎵 টিকটক কাজ",
    "sell_tt_price": "💹 টিকটক বিক্রির দাম (আপনার আয়)",
    "sell_old_price": "💹 পুরাতন জিমেইল বিক্রির দাম (আপনার আয়)",
    "join_bonus": "🎉 জয়েনিং বোনাস (নতুন ইউজার, একবার)",
    "wd_binance_min": "🔶 Binance সর্বনিম্ন উত্তোলন",
    "wd_binance_fee": "🔶 Binance চার্জ",
    "wd_binance_rate": "🔶 ১ USDT = কত টাকা (হিসাবের জন্য)",
    "wd_recharge_min": "📲 রিচার্জ সর্বনিম্ন উত্তোলন",
    "wd_recharge_fee": "📲 রিচার্জ চার্জ",
    "wd_bkash_min": "🩷 বিকাশ সর্বনিম্ন উত্তোলন",
    "wd_bkash_fee": "🩷 বিকাশ চার্জ",
    "wd_nagad_min": "🧡 নগদ সর্বনিম্ন উত্তোলন",
    "wd_nagad_fee": "🧡 নগদ চার্জ",
    "referral_bonus": "🎁 রেফারেল বোনাস (১ জন রেফারে)",
    **{"shop_price_" + p: "🛒 " + n for p, (_c, n) in SHOP_PRODUCTS.items()},
}
COUNT_LABELS = {}  # (সংখ্যা ধরনের সেটিং এখন নেই)
# টেক্সট ধরনের সেটিং (সংখ্যা নয়)
TEXT_LABELS = {
    "support_username": "👮 সাপোর্ট আইডি",
}
PRICE_ALIASES = {
    **{p: "shop_price_" + p for p in SHOP_PRODUCTS},
    "binance": "wd_binance_min",
    "binancefee": "wd_binance_fee",
    "binancerate": "wd_binance_rate",
    "recharge": "wd_recharge_min",
    "rechargefee": "wd_recharge_fee",
    "bkash": "wd_bkash_min",
    "bkashfee": "wd_bkash_fee",
    "nagad": "wd_nagad_min",
    "nagadfee": "wd_nagad_fee",
    "join": "join_bonus",
    "joinbonus": "join_bonus",
    "gmail": "gmail_price",
    "fb": "fb_price",
    "facebook": "fb_price",
    "ig": "ig_price",
    "instagram": "ig_price",
    "tt": "tt_price",
    "tiktok": "tt_price",
    "stt": "sell_tt_price",
    "usd": "usd_rate",
    "dollar": "usd_rate",
    "old": "old_gmail_price",
    "oldgmail": "old_gmail_price",
    "sgmail": "sell_gmail_price",
    "sfb": "sell_fb_price",
    "sig": "sell_ig_price",
    "ref": "referral_bonus",
    "referral": "referral_bonus",
    "bonus": "referral_bonus",
}


# Binance এর সর্বনিম্ন ও চার্জ USDT তে, বাকি সব টাকায়
PRICE_UNITS = {"wd_binance_min": "USDT", "wd_binance_fee": "USDT"}


def price_unit(key):
    return PRICE_UNITS.get(key, "টাকা")


def format_amount(amount):
    return int(amount) if amount == int(amount) else amount


def price_panel_text():
    lines = ["⚙️ বর্তমান সেটিং:\n"]
    for key, label in PRICE_LABELS.items():
        lines.append(f"{label}: {sget(key)} {price_unit(key)}")
    for key, label in COUNT_LABELS.items():
        lines.append(f"{label}: {settings.get(key, 0)}")
    for key, label in TEXT_LABELS.items():
        lines.append(f"{label}: @{settings[key]}")
    lines.append("\n👇 যেটা বদলাতে চান সেটার বাটনে চাপ দিন")
    return "\n".join(lines)


def price_panel_markup():
    buttons = [
        ibtn(label, f"setprice_{key}", BLUE if i % 2 == 0 else GREEN)
        for i, (key, label) in enumerate({**PRICE_LABELS, **COUNT_LABELS, **TEXT_LABELS}.items())
    ]
    rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
    return InlineKeyboardMarkup(rows)


async def prices_panel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/prices বা /showprices: বাটন দিয়ে সহজে সব দাম বদলানোর প্যানেল।"""
    if update.effective_user.id != ADMIN_ID:
        return
    await update.message.reply_text(price_panel_text(), reply_markup=price_panel_markup())


async def set_price(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """ব্যবহার: /setprice [gmail|fb|ig|usd|old] [সংখ্যা]"""
    if update.effective_user.id != ADMIN_ID:
        return
    try:
        service = context.args[0].lower()
        amount = to_num(context.args[1])
        if amount < 0:
            raise ValueError
    except Exception:
        await update.message.reply_text(
            "ব্যবহার: /setprice [নাম] [সংখ্যা]\n"
            "উদাহরণ: /setprice gmail 16\n"
            "রেফারেল বোনাস: /setprice ref 7 | জয়েনিং বোনাস: /setprice join 1.30\n"
            "উইথড্র সর্বনিম্ন: /setprice bkash 40, nagad, recharge, binance 0.30 (USDT)\n"
            "উইথড্র চার্জ: /setprice bkashfee 5, nagadfee, rechargefee, binancefee 0.05\n"
            "১ USDT = কত টাকা: /setprice binancerate 120\n\n"
            "অথবা বাটন দিয়ে বদলাতে: /prices"
        )
        return
    if service not in PRICE_ALIASES:
        await update.message.reply_text("⚠️ নাম ঠিক নেই। বাটন দিয়ে বদলাতে /prices দিন, অথবা /setprice লিখে ব্যবহার দেখুন।")
        return
    key = PRICE_ALIASES[service]
    amount = format_amount(amount)
    settings[key] = amount
    save_settings()
    await update.message.reply_text(f"✅ {PRICE_LABELS[key]} এখন {amount} {price_unit(key)}।")


async def receive_price_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """প্যানেলের বাটন চাপার পর অ্যাডমিন নতুন দাম লিখলে এখানে আসে।"""
    if update.effective_user.id != ADMIN_ID:
        return ConversationHandler.END
    key = context.user_data.get("price_key")
    if key in TEXT_LABELS:
        value = (update.message.text or "").strip().lstrip("@")
        if not re.fullmatch(r"[A-Za-z0-9_]{4,32}", value):
            await update.message.reply_text(
                "⚠️ সঠিক ইউজারনেম লিখুন (ইংরেজি অক্ষর, সংখ্যা বা _; কমপক্ষে ৪ অক্ষর)।\n"
                "বাতিল করতে /cancel:"
            )
            return PRICE_INPUT
        settings[key] = value
        if key == "support_username":
            settings["support_message"] = ""  # নইলে পুরনো কাস্টম বার্তাই দেখাত
        save_settings()
        context.user_data.pop("price_key", None)
        await update.message.reply_text(
            f"✅ {TEXT_LABELS[key]} এখন @{value}\n\n" + price_panel_text(),
            reply_markup=price_panel_markup(),
        )
        return ConversationHandler.END
    if key not in PRICE_LABELS:
        return ConversationHandler.END
    try:
        amount = to_num((update.message.text or "").strip())
        if amount < 0:
            raise ValueError
    except ValueError:
        await update.message.reply_text("⚠️ শুধু সংখ্যা লিখুন (বাতিল করতে /cancel):")
        return PRICE_INPUT
    amount = format_amount(amount)
    settings[key] = amount
    save_settings()
    context.user_data.pop("price_key", None)
    await update.message.reply_text(
        f"✅ {PRICE_LABELS[key]} এখন {amount} {price_unit(key)}।\n\n" + price_panel_text(),
        reply_markup=price_panel_markup(),
    )
    return ConversationHandler.END


async def _do_reject(context, tid, kind, note, src_msg=None, ident=None):
    """কাজ রিজেক্ট করে ইউজারকে ডিফল্ট মেসেজের সাথে অ্যাডমিনের লেখা (এবং ছবি/ভিডিও থাকলে সেটিও) পাঠায়।"""
    text = tr(get_lang(tid), "rejected_" + kind)
    if ident:
        text += "\n" + acc_line(get_lang(tid), kind, ident)
    if note:
        text += f"\n\n📝 এডমিনের বার্তা:\n{note}"
    if src_msg is not None and len(text) > 1000:
        raise ValueError("caption too long")
    if src_msg is not None:
        await context.bot.copy_message(
            chat_id=tid, from_chat_id=src_msg.chat_id,
            message_id=src_msg.message_id, caption=text,
        )
    else:
        await context.bot.send_message(chat_id=tid, text=text)
    # মেসেজ সফলভাবে গেলে তবেই পেন্ডিং কমে
    st = get_user_stats(tid)
    sub_remove(st, kind, ident)
    _e = update_log_status(tid, kind, ident, "bad")
    if _e is not None and note:
        _e["why"] = note[:300]
        save_json_file(ACTIVITY_FILE, activity_log)
    if st["pending"] > 0:
        st["pending"] -= 1
    save_user_stats()


def make_reject_handler(label, usage, kind):
    """/rejectg [User_ID] [ইচ্ছেমতো লেখা] — লেখাটা ইউজারের কাছেও যায়।"""
    async def handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if update.effective_user.id != ADMIN_ID:
            return
        parts = (update.message.text or "").split(maxsplit=2)
        try:
            tid = int(parts[1])
        except (IndexError, ValueError):
            await update.message.reply_text(
                f"ব্যবহার: {usage} [User_ID] [অ্যাকাউন্টের UID/জিমেইল/@ইউজারনেম] [ইচ্ছে হলে কারণ]\n"
                f"ছবি/ভিডিও পাঠাতে চাইলে সেটা পাঠিয়ে ক্যাপশনে লিখুন: {usage} [User_ID] [লেখা]"
            )
            return
        note = parts[2].strip() if len(parts) > 2 else ""
        ident, note = pull_ident(kind, note)
        if not ident:
            ident = sub_single(get_user_stats(tid), kind)
        try:
            await _do_reject(context, tid, kind, note, ident=ident)
            await update.message.reply_text(
                f"✅ ইউজার {tid} এর {label}কাজ রিজেক্ট করা হয়েছে।"
            )
        except Exception:
            await update.message.reply_text("❌ ইউজারকে মেসেজ পাঠানো যায়নি। User_ID ঠিক আছে কি না দেখুন।")

    return handler


def make_reject_media_handler(label, usage, kind):
    """ছবি/ভিডিও/ডকুমেন্ট পাঠিয়ে ক্যাপশনে /rejectg [User_ID] [লেখা] লিখলে ইউজার ছবিসহ কারণ পায়।"""
    async def handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if update.effective_user.id != ADMIN_ID:
            return
        msg = update.message
        parts = (msg.caption or "").split(maxsplit=2)
        try:
            tid = int(parts[1])
        except (IndexError, ValueError):
            await msg.reply_text(f"ব্যবহার: ছবি পাঠিয়ে ক্যাপশনে লিখুন: {usage} [User_ID] [লেখা]")
            return
        note = parts[2].strip() if len(parts) > 2 else ""
        ident, note = pull_ident(kind, note)
        if not ident:
            ident = sub_single(get_user_stats(tid), kind)
        try:
            await _do_reject(context, tid, kind, note, src_msg=msg, ident=ident)
            await msg.reply_text(f"✅ ইউজার {tid} এর {label}কাজ ছবিসহ রিজেক্ট করা হয়েছে।")
        except Exception:
            await msg.reply_text("❌ পাঠানো যায়নি। লেখা ১০০০ অক্ষরের বেশি হলে ছোট করুন, না হলে User_ID ঠিক আছে কি না দেখুন।")

    return handler


reject_gmail = make_reject_handler("জিমেইল ", "/rejectg", "gmail")
reject_facebook = make_reject_handler("ফেসবুক ", "/rejectfb", "fb")
reject_instagram = make_reject_handler("ইনস্টাগ্রাম ", "/rejectig", "ig")
reject_gmail_media = make_reject_media_handler("জিমেইল ", "/rejectg", "gmail")
reject_facebook_media = make_reject_media_handler("ফেসবুক ", "/rejectfb", "fb")
reject_instagram_media = make_reject_media_handler("ইনস্টাগ্রাম ", "/rejectig", "ig")
reject_tiktok = make_reject_handler("টিকটক ", "/rejecttt", "tt")
reject_tiktok_media = make_reject_media_handler("টিকটক ", "/rejecttt", "tt")




_add_seen = {}      # (user, amount) -> শেষ সফল /add এর সময়
_add_confirm = {}   # (user, amount) -> সতর্ক করার সময়


async def add_balance(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    try:
        tid = int(context.args[0])
        amt = to_num(context.args[1], positive=True)
    except Exception:
        await update.message.reply_text("ব্যবহার: /add [User_ID] [টাকা]")
        return

    if str(tid) not in user_data_db:
        await update.message.reply_text("⚠️ এই User_ID এর কোনো ইউজার নেই। আইডিটি আবার মিলিয়ে দেখুন।")
        return
    k, now = (tid, amt), time.time()
    no_pending = not any(e.get("u") == tid and e.get("s") == "pending" for e in activity_log)
    if (no_pending or now - _add_seen.get(k, 0) < 600) and now - _add_confirm.get(k, 0) > 60:
        _add_confirm[k] = now
        await update.message.reply_text(
            "⚠️ এই ইউজারের অপেক্ষমাণ কাজ নেই, অথবা একই টাকা একটু আগে দিয়েছেন।\n"
            "নিশ্চিত হলে ১ মিনিটের মধ্যে কমান্ডটি আবার দিন।")
        return
    _add_confirm.pop(k, None)
    _add_seen[k] = now

    st = get_user_stats(tid)
    st["balance"] += amt
    st["total_income"] = float(st.get("total_income", 0)) + amt
    if st.get("gmail_credit", 0) > 0:
        # এই জিমেইল কাজ "সম্পূর্ণ" বাটন থেকেই আগে গোনা হয়েছে, তাই দ্বিতীয়বার গোনা হবে না
        st["gmail_credit"] -= 1
    else:
        if st["pending"] > 0:
            st["pending"] -= 1
            log_resolve_oldest(tid, amt)
        st["completed"] += 1

    if not st["has_completed_first_task"]:
        st["has_completed_first_task"] = True
    save_user_stats()

    await update.message.reply_text(
        f"✅ ব্যালেন্স যোগ সফল। বর্তমান ব্যালেন্স: {st['balance']} টাকা।"
    )
    await safe_send(context, tid, tr(get_lang(tid), "approved", amt=amt))


async def cut_balance(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    try:
        tid = int(context.args[0])
        amt = to_num(context.args[1], positive=True)
    except Exception:
        await update.message.reply_text("ব্যবহার: /cut [User_ID] [টাকা]")
        return
    if str(tid) not in user_data_db:
        await update.message.reply_text("⚠️ এই User_ID এর কোনো ইউজার নেই। আইডিটি আবার মিলিয়ে দেখুন।")
        return
    st = get_user_stats(tid)
    st["balance"] = max(0.0, st["balance"] - amt)
    st["total_income"] = max(0.0, float(st.get("total_income", 0)) - amt)
    save_user_stats()
    notify = bool(settings.get("cut_notify", True))
    await update.message.reply_text(
        f"✅ ব্যালেন্স কাটা সফল। বর্তমান ব্যালেন্স: {st['balance']} টাকা।\n"
        + ("🔔 ইউজারকে মেসেজ পাঠানো হয়েছে।" if notify else "🔕 ইউজারকে কোনো মেসেজ পাঠানো হয়নি।")
    )
    if notify:
        await safe_send(context, tid, tr(get_lang(tid), "cut", amt=amt))


async def refund_balance(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """ব্যবহার: /refund [User_ID] [টাকা] — ইউজারের ব্যালেন্সে টাকা ফেরত দেয় এবং ইউজারকে ফেরতের মেসেজ পাঠায়।
    (কাজের পরিসংখ্যান pending/completed বদলায় না)"""
    if update.effective_user.id != ADMIN_ID:
        return
    try:
        tid = int(context.args[0])
        amt = to_num(context.args[1], positive=True)
        if amt <= 0:
            raise ValueError
    except Exception:
        await update.message.reply_text("ব্যবহার: /refund [User_ID] [টাকা]")
        return
    if str(tid) not in user_data_db:
        await update.message.reply_text("⚠️ এই User_ID এর কোনো ইউজার নেই। আইডিটি আবার মিলিয়ে দেখুন।")
        return
    st = get_user_stats(tid)
    st["balance"] += amt
    st["total_income"] = float(st.get("total_income", 0)) + amt
    save_user_stats()
    await update.message.reply_text(
        f"✅ ফেরত যোগ সফল। বর্তমান ব্যালেন্স: {st['balance']} টাকা।"
    )
    await safe_send(context, tid, tr(get_lang(tid), "refund", amt=format_amount(amt)))


async def cut_notice_setting(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """ব্যবহার: /cutnotice on|off
    off থাকলে /cut দিয়ে ব্যালেন্স কাটলে ইউজার কোনো মেসেজ পাবে না; সে নিজে ব্যালেন্স বাটনে চাপলেই দেখবে।"""
    if update.effective_user.id != ADMIN_ID:
        return
    arg = (context.args[0].lower() if context.args else "")
    if arg in ("on", "yes", "1", "চালু"):
        settings["cut_notify"] = True
        save_settings()
    elif arg in ("off", "no", "0", "বন্ধ"):
        settings["cut_notify"] = False
        save_settings()
    elif arg:
        await update.message.reply_text("ব্যবহার: /cutnotice on  অথবা  /cutnotice off")
        return
    on = bool(settings.get("cut_notify", True))
    await update.message.reply_text(
        "🔔 টাকা কাটলে ইউজারকে মেসেজ যাবে (চালু)" if on
        else "🔕 টাকা কাটলে ইউজারকে কোনো মেসেজ যাবে না (বন্ধ) — ইউজার ব্যালেন্সে চাপলেই দেখবে।"
    )


async def set_ref_gmail(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """ব্যবহার: /setrefgmail [সংখ্যা] — রেফার করা ইউজার কতটি জিমেইল জমা দিলে রেফারকারী বোনাস পাবে"""
    if update.effective_user.id != ADMIN_ID:
        return
    try:
        n = int(context.args[0])
        if n < 1:
            raise ValueError
    except Exception:
        await update.message.reply_text(
            f"ব্যবহার: /setrefgmail [সংখ্যা]\nবর্তমান: {settings.get('referral_gmail_required', 4)} টি"
        )
        return
    settings["referral_gmail_required"] = n
    save_settings()
    await update.message.reply_text(f"✅ এখন থেকে রেফার করা ইউজার {n} টি জিমেইল জমা দিলে রেফারকারী বোনাস পাবে।")


async def handle_admin_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """অ্যাডমিন একটি ছবি পাঠিয়ে ক্যাপশনে /paid [User_ID] লিখলে
    সেই ছবি পেমেন্ট প্রমাণ হিসেবে ইউজারকে পাঠানো হয়।"""
    if update.effective_user.id != ADMIN_ID:
        return
    caption = (update.message.caption or "").strip()
    if not caption.lower().startswith("/paid"):
        return

    parts = caption.split(maxsplit=2)
    if len(parts) < 2:
        await update.message.reply_text(
            "ব্যবহার: ছবি পাঠানোর সময় ক্যাপশনে লিখুন:\n/paid [User_ID] [বার্তা (ঐচ্ছিক)]"
        )
        return
    try:
        tid = int(parts[1])
    except ValueError:
        await update.message.reply_text("সঠিক User_ID দিন।")
        return

    extra_note = parts[2].strip() if len(parts) > 2 else ""
    default_msg = "✅ আপনার উইথড্র সফলভাবে সম্পন্ন হয়েছে! নিচে পেমেন্টের প্রমাণ দেওয়া হলো:"
    caption_to_user = f"{default_msg}\n\n{extra_note}" if extra_note else default_msg

    photo = update.message.photo[-1].file_id
    try:
        await context.bot.send_photo(chat_id=tid, photo=photo, caption=caption_to_user)
        await update.message.reply_text(f"✅ ইউজার {tid}-কে পেমেন্ট প্রমাণ পাঠানো হয়েছে।")
    except Exception:
        await update.message.reply_text("❌ ছবি পাঠানো যায়নি। User_ID ঠিক আছে কি না দেখুন।")


async def user_info(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    try:
        tid = int(context.args[0])
    except Exception:
        await update.message.reply_text("ব্যবহার: /info [User_ID]")
        return

    if str(tid) not in user_data_db:
        await update.message.reply_text("⚠️ এই User_ID দিয়ে কোনো ইউজার পাওয়া যায়নি।")
        return

    st = get_user_stats(tid)
    status = "🚫 ব্লক করা" if tid in blocked_users else "✅ সক্রিয়"
    text = (
        f"👤 ইউজার তথ্য (<code>{tid}</code>)\n\n"
        f"✅ মোট সম্পন্ন কাজ: {st['completed']}\n"
        f"⏳ পেন্ডিং কাজ: {st['pending']}\n"
        f"💰 ব্যালেন্স: {st['balance']} টাকা\n"
        f"💸 পেন্ডিং উইথড্র: {st.get('wd_pending', 0)} টাকা\n"
        f"💰 মোট আয়: {st.get('total_income', 0)} টাকা\n"
        f"👥 মোট রেফার: {st['ref_count']} জন\n"
        f"💵 রেফারেল আয়: {st['ref_earnings']} টাকা\n"
        f"🔗 রেফারকারী: {st.get('referred_by') or 'নেই'}\n"
        f"📧 জিমেইল সাবমিট: {st.get('gmail_submitted', 0)} টি | সম্পূর্ণ: {st.get('gmail_completed', 0)} টি | রেফার বোনাস দেওয়া হয়েছে: {'হ্যাঁ' if st.get('ref_bonus_paid') else 'না'}\n"
        f"🔖 স্ট্যাটাস: {status}"
    )
    _tb = tag_card_block(tid)
    if _tb:
        text += "\n\n" + _tb
    await update.message.reply_text(text, parse_mode="HTML")


async def total_users(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    await update.message.reply_text(
        f"📊 মোট ইউজার: {len(load_registered_users())} জন\n"
        f"🟢 সক্রিয়: {len(ug_segments()[0]['a'])} জন  |  🔴 নিষ্ক্রিয়: {len(ug_segments()[0]['d']) + len(ug_segments()[0]['n'])} জন\n"
        f"📂 জিমেইল কাজ: {len(gmail_tasks)} টি\n"
        f"📘 ফেসবুক অ্যাকাউন্ট (স্টকে): {len(fb_accounts)} টি\n"
        f"📷 ইনস্টাগ্রাম কাজ: {len(instagram_tasks)} টি"
    )


# ============ মেনু টেক্সট হ্যান্ডলার ============
async def block_user_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    try:
        tid = int(context.args[0])
    except Exception:
        await update.message.reply_text("ব্যবহার: /block [User_ID]")
        return
    if tid == ADMIN_ID:
        await update.message.reply_text("❌ নিজেকে ব্লক করা যাবে না।")
        return
    blocked_users.add(tid)
    save_blocked_users()
    await update.message.reply_text(f"🚫 ইউজার {tid}-কে ব্লক করা হয়েছে।")
    await safe_send(context, tid, tr(get_lang(tid), "blocked"))


async def unblock_user_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    try:
        tid = int(context.args[0])
    except Exception:
        await update.message.reply_text("ব্যবহার: /unblock [User_ID]")
        return
    if tid in blocked_users:
        blocked_users.discard(tid)
        save_blocked_users()
        await update.message.reply_text(f"✅ ইউজার {tid}-কে আনব্লক করা হয়েছে।")
        await safe_send(context, tid, tr(get_lang(tid), "unblocked"))
    else:
        await update.message.reply_text("ℹ️ এই ইউজার ব্লক করা নেই।")


async def check_blocked(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """সব হ্যান্ডলারের আগে চলে; ব্লক করা ইউজারকে আটকে দেয়।"""
    user = update.effective_user
    if not user or user.id == ADMIN_ID:
        return
    if user.id in blocked_users:
        if update.callback_query:
            await update.callback_query.answer(
                "🚫 আপনাকে ব্লক করা হয়েছে।", show_alert=True
            )
        elif update.message:
            await update.message.reply_text(tr(get_lang(user.id), "blocked"))
        raise ApplicationHandlerStop


async def admin_send_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """অ্যাডমিন /msg [User_ID] [লেখা] দিয়ে যেকোনো ইউজারকে সরাসরি মেসেজ পাঠাতে পারেন।"""
    if update.effective_user.id != ADMIN_ID:
        return
    parts = (update.message.text or "").split(maxsplit=2)
    if len(parts) < 3:
        await update.message.reply_text("ব্যবহার: /msg [User_ID] [লেখা]")
        return
    try:
        tid = int(parts[1])
    except ValueError:
        await update.message.reply_text("সঠিক User_ID দিন।")
        return
    text = parts[2]
    ok = await safe_send(context, tid, tr(get_lang(tid), "admin_msg", text=text))
    if ok:
        await update.message.reply_text(f"✅ ইউজার {tid}-কে মেসেজ পাঠানো হয়েছে।")
    else:
        await update.message.reply_text("❌ মেসেজ পাঠানো যায়নি। User_ID ঠিক আছে কি না দেখুন।")


async def admin_ai_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """অ্যাডমিন /aimsg [User_ID] [লেখা] দিলে ইউজার সবার উপরে "Ai মেসেজ ⚡" দেখে,
    তার নিচে অ্যাডমিনের লেখা মেসেজটা দেখে।"""
    if update.effective_user.id != ADMIN_ID:
        return
    parts = (update.message.text or "").split(maxsplit=2)
    if len(parts) < 3:
        await update.message.reply_text("ব্যবহার: /aimsg [User_ID] [লেখা]")
        return
    try:
        tid = int(parts[1])
    except ValueError:
        await update.message.reply_text("সঠিক User_ID দিন।")
        return
    text = parts[2]
    ok = await safe_send(context, tid, tr(get_lang(tid), "ai_msg", text=text))
    if ok:
        await update.message.reply_text(f"✅ ইউজার {tid}-কে Ai মেসেজ পাঠানো হয়েছে।")
    else:
        await update.message.reply_text("❌ মেসেজ পাঠানো যায়নি। User_ID ঠিক আছে কি না দেখুন।")


# ============ ভিডিও/ভয়েস/ছবি সহ নোটিশ ও পার্সোনাল মেসেজ ============
async def _broadcast_media(application, from_chat, msg_id, caption):
    sent = failed = 0
    for uid in load_registered_users():
        try:
            await application.bot.copy_message(
                chat_id=uid, from_chat_id=from_chat, message_id=msg_id, caption=caption
            )
            sent += 1
        except Exception:
            failed += 1
        await asyncio.sleep(0.05)  # টেলিগ্রামের গতি-সীমা এড়াতে
    try:
        await application.bot.send_message(
            from_chat, f"✅ নোটিশ পাঠানো শেষ!\n📨 সফল: {sent} জন\n❌ ব্যর্থ: {failed} জন"
        )
    except Exception:
        pass


async def media_notice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """ভিডিও/ভয়েস/ছবি/অডিও পাঠিয়ে ক্যাপশনে /notice লিখলে সব ইউজারের কাছে যাবে।
    ক্যাপশনের /notice এর পরের লেখাটাই নিচে দেখাবে।"""
    if update.effective_user.id != ADMIN_ID:
        return
    msg = update.message
    txt = (msg.caption or "").replace("/notice", "", 1).strip()
    caption = f"📢 নোটিশ:\n\n{txt}" if txt else "📢 নোটিশ"
    if len(caption) > 1000:
        await msg.reply_text("⚠️ লেখা বেশি বড়। ১০০০ অক্ষরের মধ্যে লিখুন।")
        return
    await msg.reply_text("⏳ সব ইউজারকে পাঠানো শুরু হয়েছে, শেষ হলে জানাব।")
    context.application.create_task(
        _broadcast_media(context.application, msg.chat_id, msg.message_id, caption)
    )


async def media_to_user(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """ভয়েস/ভিডিও/ছবি পাঠিয়ে ক্যাপশনে `/msg USER_ID লেখা` লিখলে শুধু ওই ইউজারই পাবে।"""
    if update.effective_user.id != ADMIN_ID:
        return
    msg = update.message
    parts = (msg.caption or "").split(maxsplit=2)
    try:
        tid = int(parts[1])
    except (IndexError, ValueError):
        await msg.reply_text(
            "ব্যবহার: ভয়েস/ভিডিও পাঠিয়ে ক্যাপশনে লিখুন:\n/msg [User_ID] [লেখা]"
        )
        return
    text = parts[2] if len(parts) > 2 else ""
    caption = f"📩 এডমিনের মেসেজ:\n\n{text}" if text else "📩 এডমিনের মেসেজ"
    try:
        await context.bot.copy_message(
            chat_id=tid, from_chat_id=msg.chat_id, message_id=msg.message_id, caption=caption
        )
        await msg.reply_text(f"✅ ইউজার {tid}-কে পাঠানো হয়েছে।")
    except Exception:
        await msg.reply_text("❌ পাঠানো যায়নি। User_ID ঠিক আছে কি না বা ইউজার বট ব্লক করেছে কি না দেখুন।")


async def _bc_run(application, admin_chat, mode, payload):
    """সব ইউজারকে হুবহু মেসেজ পাঠায় — কোনো বাড়তি লেখা, হেডিং বা নোটিশ ট্যাগ ছাড়া।"""
    sent = failed = 0
    for uid in load_registered_users():
        if uid in blocked_users:
            continue
        for attempt in (1, 2):
            try:
                if mode == "text":
                    await application.bot.send_message(chat_id=uid, text=payload["text"])
                elif mode == "copy":
                    await application.bot.copy_message(
                        chat_id=uid, from_chat_id=payload["chat"], message_id=payload["mid"]
                    )
                else:  # copy_caption: ছবি/ভিডিও/অডিও ইত্যাদি, নতুন ক্যাপশনসহ
                    try:
                        await application.bot.copy_message(
                            chat_id=uid, from_chat_id=payload["chat"], message_id=payload["mid"],
                            caption=payload["caption"],
                        )
                    except Exception:
                        if payload["caption"] == "":
                            await application.bot.copy_message(
                                chat_id=uid, from_chat_id=payload["chat"], message_id=payload["mid"],
                                caption=" ",
                            )
                        else:
                            raise
                sent += 1
                break
            except RetryAfter as e:
                if attempt == 2:
                    failed += 1
                    break
                wait = e.retry_after
                wait = wait.total_seconds() if hasattr(wait, "total_seconds") else float(wait)
                await asyncio.sleep(wait + 1)
            except Exception:
                failed += 1
                break
        await asyncio.sleep(0.05)
    try:
        await application.bot.send_message(
            admin_chat, f"✅ পাঠানো শেষ!\n📨 সফল: {sent} জন\n❌ ব্যর্থ: {failed} জন"
        )
    except Exception:
        pass


async def bc_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/bc — সব ইউজারকে শুধু আপনার লেখা মেসেজটিই পাঠায়, বাড়তি কিছু যোগ করে না।
    ১) কোনো মেসেজের (লেখা/ছবি/ভিডিও/ভয়েস/অডিও/স্টিকার যেকোনো কিছু) রিপ্লাই দিয়ে /bc লিখুন → সেটাই হুবহু সবার কাছে যাবে।
    ২) /bc [লেখা] → শুধু ওই লেখাটাই যাবে।"""
    if update.effective_user.id != ADMIN_ID:
        return
    msg = update.message
    if msg.reply_to_message:
        src = msg.reply_to_message
        await msg.reply_text("⏳ সব ইউজারকে পাঠানো শুরু হয়েছে, শেষ হলে জানাব।")
        context.application.create_task(
            _bc_run(context.application, msg.chat_id, "copy", {"chat": src.chat_id, "mid": src.message_id})
        )
        return
    txt = (msg.text or "").split(maxsplit=1)
    txt = txt[1].strip() if len(txt) > 1 else ""
    if not txt:
        await msg.reply_text(
            "ব্যবহার:\n"
            "• আপনার যেকোনো মেসেজ (লেখা/ছবি/ভিডিও/অডিও) লিখে পাঠান, তারপর সেটার রিপ্লাই দিয়ে /bc লিখুন\n"
            "• অথবা: /bc [লেখা]\n"
            "• ছবি/ভিডিও পাঠিয়ে ক্যাপশনে /bc [লেখা] লিখলেও হবে\n\n"
            "সবার কাছে শুধু আপনার মেসেজটিই যাবে, বাড়তি কিছু নয়।"
        )
        return
    await msg.reply_text("⏳ সব ইউজারকে পাঠানো শুরু হয়েছে, শেষ হলে জানাব।")
    context.application.create_task(_bc_run(context.application, msg.chat_id, "text", {"text": txt}))


async def bc_media(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """ছবি/ভিডিও/অডিও/ভয়েস/ডকুমেন্ট পাঠিয়ে ক্যাপশনে /bc [লেখা] লিখলে ক্যাপশনের লেখাসহ সবার কাছে যায়।"""
    if update.effective_user.id != ADMIN_ID:
        return
    msg = update.message
    parts = (msg.caption or "").split(maxsplit=1)
    caption = parts[1].strip() if len(parts) > 1 else ""
    if len(caption) > 1000:
        await msg.reply_text("⚠️ লেখা বেশি বড়। ১০০০ অক্ষরের মধ্যে লিখুন।")
        return
    await msg.reply_text("⏳ সব ইউজারকে পাঠানো শুরু হয়েছে, শেষ হলে জানাব।")
    context.application.create_task(
        _bc_run(context.application, msg.chat_id, "copy_caption",
                {"chat": msg.chat_id, "mid": msg.message_id, "caption": caption})
    )


def build_profile_text(uid, lang="bn"):
    """শুধু ইউজারের নিজের প্রোফাইল: কাজ, আয়, উইথড্র ও সাম্প্রতিক ইতিহাস এক জায়গায়।"""
    st = get_user_stats(uid)
    mine = [e for e in activity_log if e.get("u") == uid]
    ok = sum(1 for e in mine if e.get("s") == "ok")
    bad = sum(1 for e in mine if e.get("s") in ("bad", "late"))   # late = অনুমোদনের পরে নষ্ট ধরা পড়েছে
    pend = sum(1 for e in mine if e.get("s") == "pending")

    n = 5
    lines = [tr(lang, "profile_h_tasks", n=n)]
    recent = mine[-n:][::-1]
    if recent:
        for e in recent:
            ident = str(e.get("i") or e.get("f") or "-")
            if len(ident) > 26:
                ident = ident[:25] + "…"
            lines.append(
                f"{STATUS_ICON.get(e.get('s'), '⏳')} {KIND_ICON.get(e.get('k'), '📄')} {ident} · {e.get('d', '')}"
            )
    else:
        lines.append(tr(lang, "profile_none"))

    lines.append("")
    lines.append(tr(lang, "profile_h_wd", n=3))
    my_wd = [e for e in withdraw_log if e.get("u") == uid][-3:][::-1]
    if my_wd:
        for e in my_wd:
            lines.append(
                f"{WD_ST_ICON.get(e.get('st'), '⏳')} {format_amount(float(e.get('a', 0)))} BDT · "
                f"{e.get('m', '')} · {str(e.get('t', ''))[:10]}"
            )
    else:
        lines.append(tr(lang, "profile_none"))
    lines.append("")
    lines.append(tr(lang, "profile_legend"))

    return tr(
        lang,
        "profile",
        uid=uid,
        joined=st.get("joined", "-"),
        total=len(mine),
        ok=ok,
        bad=bad,
        pend=pend,
        income=f"{float(st.get('total_income', 0) or 0):.2f}",
        balance=f"{float(st.get('balance', 0) or 0):.2f}",
        withdrawn=f"{float(st.get('total_withdrawn', 0) or 0):.2f}",
        wd_pending=f"{float(st.get('wd_pending', 0) or 0):.2f}",
        history="\n".join(lines),
    )


async def profile_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    lang = get_lang(user.id)
    await update.message.reply_text(
        build_profile_text(user.id, lang), reply_markup=my_button(lang)
    )


async def handle_text_messages(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user:
        return
    text = update.message.text or ""
    user = update.effective_user
    save_user_id(user.id)
    lang = get_lang(user.id)
    if text.startswith("/"):
        return

    # ইনস্টাগ্রাম কাজের পর্দা: অন্য কোনো মেনু চাপলে এই অবস্থা শেষ
    if not (is_btn(text, "back") or text == IG_2FA_TEXT or text in IG_FINISH_TEXTS):
        context.user_data.pop("ig_screen", None)

    # পুরাতন জিমেইল: ইমেইল → পাসওয়ার্ড ধাপ
    _og = context.user_data.get("og")
    if _og:
        if is_menu_text(text):
            if not (text in SUBMIT_TEXTS or is_btn(text, "cancel_task")):
                context.user_data.pop("og", None)
        else:
            await og_text_input(update, context, _og, lang)
            return

    if text in IG_FINISH_TEXTS:
        await submit_ig_task(update.message, context, user, lang)
        return

    # 🛒 Buy ও 🏆 লিডারবোর্ড
    if is_btn(text, "buy"):
        await update.message.reply_text(
            "🛒 Buy / Deposit 👇", reply_markup=get_buy_menu_keyboard(lang))
        return
    if is_btn(text, "shop_buy_b"):
        await shop_open(update.message, lang)
        return
    if is_btn(text, "shop_dep_b"):
        await update.message.reply_text(
            "💳 ডিপোজিট মাধ্যম বেছে নিন 👇" if lang == "bn" else "💳 Choose a deposit method 👇",
            reply_markup=get_deposit_keyboard(lang))
        return
    for m in ("bkash", "nagad", "binance"):
        if is_btn(text, "dep_" + m):
            stop = dep_block_reason(user.id, lang == "bn")   # টাকা পাঠানোর আগেই জানিয়ে দেয়
            if stop:
                await update.message.reply_text(stop)
                return
            _dep[user.id] = {"m": m, "step": "menu"}
            await update.message.reply_text(
                f"📥 {DEP_NAME[m]} ডিপোজিট 👇" if lang == "bn" else f"📥 {DEP_NAME[m]} deposit 👇",
                reply_markup=get_dep_method_keyboard(lang, m))
            return
    if is_btn(text, "dep_min") or is_btn(text, "dep_min_bin") or is_btn(text, "dep_done"):      # রিস্টার্টের পর পুরনো বাটন
        await update.message.reply_text("💳 আবার মাধ্যম বেছে নিন 👇" if lang == "bn" else "💳 Choose a method again 👇",
                                        reply_markup=get_deposit_keyboard(lang))
        return
    if is_btn(text, "leaderboard"):
        await nx_lb_show(update.message, lang)
        return

    # রেফারেল
    if is_btn(text, "referral"):
        bot_info = await context.bot.get_me()
        ref_link = f"https://t.me/{bot_info.username}?start={user.id}"
        st = get_user_stats(user.id)
        msg = tr(
            lang,
            "referral",
            link=ref_link,
            bonus=format_amount(settings["referral_bonus"]),
            count=st["ref_count"],
            earn=st["ref_earnings"],
        )
        extra = settings.get("referral_extra", "").strip()
        if extra:
            msg += f"\n\n{extra}"
        import urllib.parse as _up
        share_url = "https://t.me/share/url?" + _up.urlencode(
            {"url": ref_link, "text": tr(lang, "share_text")}, quote_via=_up.quote
        )
        await update.message.reply_text(
            msg,
            reply_markup=InlineKeyboardMarkup([[ibtn(tr(lang, "share_btn"), url=share_url, style=GREEN)]]),
        )
        return

    # 🎵 Tiktok কাজ
    if is_btn(text, "tiktok_task"):
        await update.message.reply_text(
            tr(lang, "tasks_cat"), reply_markup=get_tiktok_keyboard(lang)
        )
        return

    if is_btn(text, "tiktok_cancel"):
        clear_task_state(context)
        await update.message.reply_text(
            tr(lang, "main_menu"), reply_markup=get_main_keyboard(lang)
        )
        return

    if is_btn(text, "tiktok_new"):
        await tiktok_give_account(update, context, lang)
        return

    # কাজ ক্যাটাগরি
    if is_btn(text, "tasks"):
        await update.message.reply_text(
            tr(lang, "tasks_cat"), reply_markup=get_task_sub_keyboard(lang)
        )
        return

    if is_btn(text, "cancel"):
        if context.user_data.get("fb_account"):
            await cancel_fb_task_clean(update, context, lang)
            return
        rotate_current_task(context)
        clear_task_state(context)
        await update.message.reply_text(
            tr(lang, "main_menu"), reply_markup=get_main_keyboard(lang)
        )
        return

    for key, kind, info in (
        ("gmail", "gmail", "gmail_info"),
        ("facebook", "fb", "fb_info"),
        ("instagram", "ig", "ig_info"),
    ):
        if is_btn(text, key):
            if not work_on(kind):
                await work_closed_reply(update.message, context, kind, lang)
                return
            await update.message.reply_text(
                tr(lang, info), reply_markup=get_new_task_keyboard(kind, lang)
            )
            return

    for kind, pattern in NEW_TASK_PATTERNS.items():
        if pattern.match(text):
            await NEW_TASK_SENDERS[kind](update.message, context, lang)
            return

    if is_btn(text, "task_back"):
        rotate_current_task(context)
        clear_task_state(context)
        await update.message.reply_text(
            tr(lang, "tasks_cat"), reply_markup=get_task_sub_keyboard(lang)
        )
        return

    if is_btn(text, "old_gmail"):
        if not work_on("old"):
            await work_closed_reply(update.message, context, "old", lang)
            return
        await update.message.reply_text(
            tr(lang, "old_info"), reply_markup=get_new_task_keyboard("old", lang)
        )
        return

    if is_btn(text, "language"):
        await update.message.reply_text(
            tr(lang, "choose_lang"), reply_markup=lang_keyboard()
        )
        return

    if is_btn(text, "sell_usd"):
        if not work_on("usd"):
            await work_closed_reply(update.message, context, "usd", lang)
            return
        kb = [
            [
                InlineKeyboardButton(
                    tr(lang, "usd_rate", rate=settings["usd_rate"]),
                    callback_data="sell_usd_rate",
                )
            ]
        ]
        await update.message.reply_text(
            tr(lang, "usd_service"), reply_markup=InlineKeyboardMarkup(kb)
        )
        return

    # আমার প্রোফাইল ও ইতিহাস
    if is_btn(text, "profile"):
        await update.message.reply_text(
            build_profile_text(user.id, lang), reply_markup=my_button(lang)
        )
        return

    # ব্যালেন্স
    if is_btn(text, "balance"):
        st = get_user_stats(user.id)
        msg = tr(
            lang,
            "balance",
            completed=st["completed"],
            pending=st["pending"],
            balance=f"{float(st['balance']):.2f}",
            wd_pending=f"{float(st.get('wd_pending', 0)):.2f}",
            income=f"{float(st.get('total_withdrawn', 0)):.2f}",
        )
        await update.message.reply_text(msg, reply_markup=get_main_keyboard(lang))
        return

    # টাকা উত্তোলন: মাধ্যমগুলো কিবোর্ড বাটনে, লেখার উপরে সর্বনিম্ন পরিমাণ ও চার্জ
    if is_btn(text, "withdraw"):
        await send_wd_keyboard(update.message, tr(lang, "wd_title"), lang)
        return

    if is_btn(text, "back"):
        if context.user_data.get("ig_screen"):
            # ইনস্টাগ্রাম কাজ থেকে ফিরে যান: কাজের মেসেজ মুছে, কাজটি লিস্টের শেষে, প্রধান মেনুতে
            for mid in (update.message.message_id, context.user_data.get("last_task_msg_id")):
                if mid:
                    try:
                        await context.bot.delete_message(chat_id=user.id, message_id=mid)
                    except Exception:
                        pass
            rotate_current_task(context)
            clear_task_state(context)
            await update.message.reply_text(
                tr(lang, "main_menu"), reply_markup=get_main_keyboard(lang)
            )
            return
        await update.message.reply_text(tr(lang, "main_menu"), reply_markup=get_main_keyboard(lang))
        return

    if is_btn(text, "support"):
        await update.message.reply_text(
            get_support_message(lang), reply_markup=get_main_keyboard(lang)
        )
        return

    if is_btn(text, "newbie"):
        kb = [[InlineKeyboardButton(tr(lang, "newbie_btn"), url=SECOND_URL)]]
        await update.message.reply_text(
            tr(lang, "newbie_title"), reply_markup=InlineKeyboardMarkup(kb)
        )
        return

    if is_btn(text, "cancel_task"):
        for mid in (update.message.message_id, context.user_data.get("last_task_msg_id")):
            if mid:
                try:
                    await context.bot.delete_message(chat_id=user.id, message_id=mid)
                except Exception:
                    pass
        rotate_current_task(context)
        clear_task_state(context)
        await update.message.reply_text(
            tr(lang, "main_menu"), reply_markup=get_main_keyboard(lang)
        )
        return

    # মেনুর কোনো অপশনের সাথে মিল নেই: /msg একমুখী, তাই ইউজারকে কিছু ফরোয়ার্ড করা হয় না
    return


async def send_gmail_task(message, context, lang):
    if not work_on("gmail"):
        await work_closed_reply(message, context, "gmail", lang)
        return
    if not gmail_tasks:
        await message.reply_text(
            tr(lang, "no_gmail"), reply_markup=get_task_sub_keyboard(lang)
        )
        await nx_offer_wait(message, "gmail", lang)
        return
    task_text = claim_task("gmail", gmail_tasks, message.chat_id)
    if task_text is None:
        await message.reply_text(tr(lang, "tasks_busy"), reply_markup=get_task_sub_keyboard(lang))
        return
    context.user_data["current_task_text"] = task_text
    context.user_data["current_task_type"] = "gmail"
    sent = await message.reply_text(
        tr(lang, "gmail_task", task=task_text), reply_markup=get_task_keyboard(lang)
    )
    context.user_data["last_task_msg_id"] = sent.message_id
    return


async def send_fb_task(message, context, lang):
    if not work_on("fb"):
        await work_closed_reply(message, context, "fb", lang)
        return
    # একই ইউজার আবার চাপলে নতুন অ্যাকাউন্ট না দিয়ে আগেরটাই দেখাবে
    acc = context.user_data.get("fb_account")
    if not acc:
        if not fb_accounts:
            await message.reply_text(
                tr(lang, "no_fb"), reply_markup=get_task_sub_keyboard(lang)
            )
            await nx_offer_wait(message, "fb", lang)
            return
        acc = fb_accounts.pop(0)
        save_json_file(FB_ACCOUNTS_FILE, fb_accounts)
        context.user_data["fb_account"] = acc
    sent = await message.reply_text(
        fb_account_text(acc, lang),
        parse_mode="HTML",
        reply_markup=get_fb_task_keyboard(lang),
    )
    context.user_data["last_task_msg_id"] = sent.message_id
    return


async def send_ig_task(message, context, lang):
    if not work_on("ig"):
        await work_closed_reply(message, context, "ig", lang)
        return
    if not instagram_tasks:
        await message.reply_text(
            tr(lang, "no_ig"), reply_markup=get_task_sub_keyboard(lang)
        )
        await nx_offer_wait(message, "ig", lang)
        return
    task_text = claim_task("instagram", instagram_tasks, message.chat_id)
    if task_text is None:
        await message.reply_text(tr(lang, "tasks_busy"), reply_markup=get_task_sub_keyboard(lang))
        return
    context.user_data["current_task_text"] = task_text
    context.user_data["current_task_type"] = "instagram"
    context.user_data["ig_screen"] = True
    context.user_data.pop("ig_2fa_key", None)
    sent = await message.reply_text(
        tr(lang, "ig_task", task=task_text),
        reply_markup=get_ig_task_keyboard(lang),
    )
    context.user_data["last_task_msg_id"] = sent.message_id
    return


async def send_old_gmail_task(message, context, lang):
    """পুরাতন জিমেইল (দাম) বাটন চাপলে: জিমেইল এড্রেস চাওয়া শুরু।"""
    if not work_on("old"):
        await work_closed_reply(message, context, "old", lang)
        return
    context.user_data["og"] = {"step": "email"}
    await message.reply_text(
        tr(lang, "og_ask_email", price=og_price_txt(lang, sget("old_gmail_price"))),
        reply_markup=og_cancel_kb(lang),
    )


NEW_TASK_SENDERS = {"gmail": send_gmail_task, "fb": send_fb_task, "ig": send_ig_task, "old": send_old_gmail_task}


# ============ 🎛️ কাজ চালু/বন্ধ ============
# অ্যাডমিন /admin থেকে জিমেইল, ফেসবুক, ইনস্টাগ্রাম, ডলার বিক্রি, পুরাতন জিমেইল আলাদাভাবে বন্ধ বা চালু করেন।
# বন্ধ থাকলে নতুন কাজ দেওয়া হয় না; আগে নেওয়া কাজ ইউজার জমা দিতে পারে। স্টক বদলায় না।
WORK_KINDS = {   # কাজ → BTN এর নাম
    "gmail": "gmail", "fb": "facebook", "ig": "instagram", "usd": "sell_usd", "old": "old_gmail",
    "tt": "tiktok_task",
}
# যেসব সার্ভিসের "বন্ধ/চালু" মেসেজের নিচের লেখা আলাদা
WORK_NOTES = {
    "usd": {
        "off": {
            "bn": "ডলার বিক্রি এখন বন্ধ আছে, এখন ডলার পাঠাবেন না। আবার চালু হলে আপনাকে জানানো হবে।\nআগেই ডলার পাঠিয়ে থাকলে আগের মেসেজের \"Payment Done ✅\" বাটনে চাপ দিয়ে জমা দিতে পারবেন।",
            "en": "Dollar selling is closed for now, please do not send dollars. We will message you when it opens again.\nIf you already sent them, tap \"Payment Done ✅\" on the earlier message to submit.",
            "ar": "بيع الدولار مغلق حاليًا، من فضلك لا ترسل دولارات. سنراسلك عند فتحه من جديد.\nإذا كنت قد أرسلتها بالفعل، اضغط \"Payment Done ✅\" في الرسالة السابقة لإرسال الطلب.",
            "hi": "डॉलर बिक्री अभी बंद है, अभी डॉलर न भेजें। दोबारा चालू होने पर आपको बताया जाएगा।\nअगर आप पहले ही भेज चुके हैं, तो पिछले मेसेज में \"Payment Done ✅\" दबाकर जमा करें।",
        },
        "on": {
            "bn": "এখন আবার ডলার বিক্রি করতে পারবেন।",
            "en": "You can sell dollars again now.",
            "ar": "يمكنك الآن بيع الدولار من جديد.",
            "hi": "अब आप फिर से डॉलर बेच सकते हैं।",
        },
    },
    "old": {
        "off": {
            "bn": "পুরাতন জিমেইল কেনা এখন বন্ধ আছে। আবার চালু হলে আপনাকে জানানো হবে।",
            "en": "We are not buying old Gmail accounts for now. We will message you when it opens again.",
            "ar": "لا نشتري حسابات Gmail القديمة حاليًا. سنراسلك عند فتح ذلك من جديد.",
            "hi": "हम अभी पुराने Gmail नहीं ले रहे हैं। दोबारा चालू होने पर आपको बताया जाएगा।",
        },
        "on": {
            "bn": "এখন আবার পুরাতন জিমেইল বিক্রি করতে পারবেন।",
            "en": "You can sell old Gmail accounts again now.",
            "ar": "يمكنك الآن بيع حسابات Gmail القديمة من جديد.",
            "hi": "अब आप फिर से पुराने Gmail बेच सकते हैं।",
        },
    },
}

WORK_TEXT = {
    "off": {"bn": "{name}: বন্ধ আছে ❌", "en": "{name}: Closed ❌",
            "ar": "{name}: مغلقة ❌", "hi": "{name}: बंद है ❌"},
    "on": {"bn": "{name}: চালু আছে ✅", "en": "{name}: Open ✅",
           "ar": "{name}: متاحة ✅", "hi": "{name}: चालू है ✅"},
    "off_note": {
        "bn": "এই কাজটি এখন বন্ধ আছে। আবার চালু হলে আপনাকে জানানো হবে।\nআগে কোনো কাজ নিয়ে থাকলে সেটা জমা দিতে পারবেন।",
        "en": "This task is closed for now. We will message you when it opens again.\nIf you already took a task, you can still submit it.",
        "ar": "هذه المهمة مغلقة حاليًا. سنراسلك عند فتحها من جديد.\nإذا كنت قد أخذت مهمة من قبل، يمكنك إرسالها.",
        "hi": "यह काम अभी बंद है। दोबारा चालू होने पर आपको बताया जाएगा।\nअगर आप पहले काम ले चुके हैं, तो उसे जमा कर सकते हैं।",
    },
    "on_note": {
        "bn": "এখন আবার কাজ নিতে ও করতে পারবেন।",
        "en": "You can take and do this task again now.",
        "ar": "يمكنك الآن أخذ هذه المهمة وتنفيذها من جديد.",
        "hi": "अब आप यह काम फिर से ले और कर सकते हैं।",
    },
    "holding": {
        "bn": "👇 আপনি আগে যে কাজটি নিয়েছেন সেটা নিচের বাটন দিয়ে জমা দিন।",
        "en": "👇 Use the buttons below to submit the task you already took.",
        "ar": "👇 استخدم الأزرار بالأسفل لإرسال المهمة التي أخذتها.",
        "hi": "👇 जो काम आप ले चुके हैं, उसे नीचे के बटन से जमा करें।",
    },
}


def work_on(kind):
    return bool(sget(f"{kind}_work_on"))


def work_message(kind, on, lang="bn"):
    state = "on" if on else "off"
    head = WORK_TEXT[state].get(lang, WORK_TEXT[state]["bn"]).format(name=L(WORK_KINDS[kind], lang))
    note = WORK_NOTES[kind][state] if kind in WORK_NOTES else WORK_TEXT[state + "_note"]
    return head + "\n\n" + note.get(lang, note["bn"])


async def work_closed_reply(message, context, kind, lang):
    """"বন্ধ আছে" জানায়। ইউজারের হাতে এই কাজ থাকলে জমা দেওয়ার বাটনগুলো ফিরিয়ে দেয়।"""
    ud = context.user_data
    text = work_message(kind, False, lang)
    markup = get_task_sub_keyboard(lang)
    task = ud.get("current_task_text")
    detail, parse_mode = None, None
    if kind == "gmail" and task and ud.get("current_task_type") == "gmail":
        detail, markup = tr(lang, "gmail_task", task=task), get_task_keyboard(lang)
    elif kind == "ig" and task and ud.get("current_task_type") == "instagram":
        detail = tr(lang, "ig_task", task=task)
        markup = get_ig_finish_keyboard(lang) if ud.get("ig_2fa_key") else get_ig_task_keyboard(lang)
        ud["ig_screen"] = True
    elif kind == "fb" and ud.get("fb_account"):
        detail, markup, parse_mode = fb_account_text(ud["fb_account"], lang), get_fb_task_keyboard(lang), "HTML"
    elif kind == "tt" and ud.get("tt_screen"):
        markup = get_tiktok_task_keyboard(lang)
    if detail is None:
        await message.reply_text(text, reply_markup=markup)
        return
    await message.reply_text(text + "\n\n" + WORK_TEXT["holding"].get(lang, WORK_TEXT["holding"]["bn"]))
    sent = await message.reply_text(detail, parse_mode=parse_mode, reply_markup=markup)
    ud["last_task_msg_id"] = sent.message_id


def work_panel():
    stock = {"gmail": len(gmail_tasks), "fb": len(fb_accounts), "ig": len(instagram_tasks)}
    rows = []
    for kind, key in WORK_KINDS.items():
        on = work_on(kind)
        rows.append([ibtn(
            f"{L(key)}: {'চালু ✅' if on else 'বন্ধ ❌'}" + (f"  (স্টক {stock[kind]})" if kind in stock else ""),
            f"wk:ask:{kind}:{0 if on else 1}", GREEN if on else RED,
        )])
    rows.append([ibtn("🏠 মেইন মেনু", "adm:home")])
    text = (
        "🎛️ <b>কাজ চালু/বন্ধ</b>\n\n"
        "যে কাজটা বন্ধ বা চালু করতে চান সেটায় চাপ দিন।\n"
        "• বন্ধ করলে কেউ নতুন কাজ পাবে না, স্টক যেমন আছে তেমনই থাকবে\n"
        "• আগে যে কাজ নিয়েছে সে জমা দিতে পারবে\n"
        "• বন্ধ বা চালু করলে সব ইউজারের কাছে মেসেজ যাবে"
    )
    return text, InlineKeyboardMarkup(rows)


_work_bc_gen = {k: 0 for k in WORK_KINDS}


async def work_broadcast(application, admin_chat, kind, on, gen):
    sent = failed = 0
    for uid in load_registered_users():
        if _work_bc_gen[kind] != gen:
            return      # এর মধ্যে অ্যাডমিন আবার বদলেছেন, তাই পুরনো মেসেজ পাঠানো থামে
        if uid in blocked_users or uid == ADMIN_ID:
            continue
        text = work_message(kind, on, user_data_db.get(str(uid), {}).get("lang", "bn"))
        for _attempt in range(3):
            try:
                await application.bot.send_message(chat_id=uid, text=text)
                sent += 1
                break
            except RetryAfter as e:
                wait = e.retry_after
                wait = wait.total_seconds() if hasattr(wait, "total_seconds") else float(wait)
                await asyncio.sleep(wait + 1)
                if _work_bc_gen[kind] != gen:
                    return
            except Exception:
                failed += 1
                break
        else:
            failed += 1
        await asyncio.sleep(0.05)
    try:
        await application.bot.send_message(
            admin_chat,
            f"✅ \"{L(WORK_KINDS[kind])}: {'চালু' if on else 'বন্ধ'}\" মেসেজ পাঠানো শেষ!\n"
            f"📨 সফল: {sent} জন\n❌ ব্যর্থ: {failed} জন",
        )
    except Exception:
        pass


async def work_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if update.effective_user.id != ADMIN_ID:
        await query.answer()
        return
    await query.answer()
    adm_clear(context)
    parts = (query.data or "").split(":")
    act = parts[1] if len(parts) > 1 else "menu"
    valid = len(parts) == 4 and parts[2] in WORK_KINDS and parts[3] in ("0", "1")
    if act == "ask" and valid:
        kind, on = parts[2], parts[3] == "1"
        name = L(WORK_KINDS[kind])
        await _adm_show(
            query,
            f"<b>{name}</b> {'চালু' if on else 'বন্ধ'} করবেন?\n\n"
            f"সব ইউজারের কাছে এই মেসেজ যাবে:\n\n<blockquote>{esc(work_message(kind, on))}</blockquote>",
            InlineKeyboardMarkup([
                [ibtn("✅ হ্যাঁ, চালু করুন" if on else "⛔ হ্যাঁ, বন্ধ করুন",
                      f"wk:set:{kind}:{parts[3]}", GREEN if on else RED)],
                [ibtn("⬅️ ফিরে যান", "wk:menu")],
            ]),
        )
        return
    if act == "set" and valid:
        kind, on = parts[2], parts[3] == "1"
        if work_on(kind) != on:      # একই বাটন দুবার চাপলে দুবার মেসেজ যাবে না
            settings[f"{kind}_work_on"] = on
            save_settings()
            _work_bc_gen[kind] += 1
            context.application.create_task(
                work_broadcast(context.application, query.message.chat_id, kind, on, _work_bc_gen[kind])
            )
    text, markup = work_panel()
    await _adm_show(query, text, markup)


# ============ সাধারণ বাটন (কনভারসেশনের বাইরে) ============
async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data
    user = update.effective_user
    lang = get_lang(user.id)

    if data.startswith("lang_"):
        sl = data.split("_")[1]
        if sl not in LANGS:
            return
        lst = get_user_stats(user.id)
        lst["lang"] = sl
        save_user_stats()
        if user.id != ADMIN_ID:
            need_join = not lst.get("join_bonus_given")      # নতুন ইউজার: জয়েন + ভেরিফাই বাধ্যতামূলক
            if not need_join:
                need_join = (await is_channel_member(context.bot, user.id)) is False
            if need_join:
                await send_join_prompt(query.message, sl)
                return
        await query.message.reply_text(
            tr(sl, "lang_set"), reply_markup=get_main_keyboard(sl)
        )
        return

    if data == "old_gmail_info":
        if not work_on("old"):
            await work_closed_reply(query.message, context, "old", lang)
            return
        await send_old_gmail_task(query.message, context, lang)
        return

    if data == "sell_usd_rate":
        if not work_on("usd"):
            await work_closed_reply(query.message, context, "usd", lang)
            return
        kb = [[InlineKeyboardButton(tr(lang, "usd_start_btn"), callback_data="sell_usd_start")]]
        await query.message.reply_text(
            tr(lang, "usd_rate", rate=settings["usd_rate"]),
            reply_markup=InlineKeyboardMarkup(kb),
        )
        return

    old_buttons = {"gmail_details": "gmail", "fb_details": "fb", "insta_details": "ig"}
    if data in old_buttons:
        await NEW_TASK_SENDERS[old_buttons[data]](query.message, context, lang)
        return

    if data == "insta_done":
        await submit_ig_task(query.message, context, user, lang)
        return


async def submit_ig_task(message, context, user, lang):
    """"অ্যাকাউন্ট খোলা শেষ" — কাজ ও 2FA Key এডমিনকে পাঠায়।"""
    key_2fa = context.user_data.get("ig_2fa_key")
    if not key_2fa or context.user_data.get("current_task_type") != "instagram":
        await message.reply_text(tr(lang, "ig_need_2fa"))
        return
    st = get_user_stats(user.id)
    st["pending"] += 1
    save_user_stats()

    tdesc = context.user_data.get("current_task_text", "বিবরণ নেই")
    _iid = extract_ident_from_text("ig", tdesc)
    sub_add(st, "ig", _iid)
    _dups = find_dup_submissions("ig", _iid)
    _ent = log_submission(user, "ig", _iid, dup=bool(_dups), pw=ig_task_password(tdesc))
    save_user_stats()
    if tdesc in instagram_tasks:
        instagram_tasks.remove(tdesc)
        save_json_file(INSTAGRAM_FILE, instagram_tasks)

    admin_text = (
        "📷 ইনস্টাগ্রাম কাজ জমা হয়েছে\n"
        f"ইউজার: {esc(user.first_name)} (<code>{user.id}</code>)\n"
        f"🔑 2FA Key: <code>{esc(key_2fa)}</code>\n"
        f"কাজের বিবরণ:\n{esc(tdesc[:600])}"
    )
    if _dups:
        admin_text = dup_warning_text("ig", _dups) + "\n\n" + admin_text
    ig_review_kb = InlineKeyboardMarkup([[
        ibtn("❌ রিজেক্ট", callback_data=f"igx:{user.id}", style=RED),
        ibtn("✅ সম্পূর্ণ", callback_data=f"igok:{user.id}", style=GREEN),
    ]])
    await notify_admin(context, admin_text, reply_markup=ig_review_kb)
    rv_store(
        _ent,
        f"ইউজার: {esc(user.first_name)} (<code>{user.id}</code>)\n"
        f"🔑 2FA Key: <code>{esc(key_2fa)}</code>\n"
        f"কাজের বিবরণ:\n{esc(tdesc[:600])}",
        key2fa=key_2fa,
    )
    vault_put(_ent, k=key_2fa)
    clear_task_state(context)
    await message.reply_text(tr(lang, "ig_done"), reply_markup=get_main_keyboard(lang))


# ============ কনভারসেশন এন্ট্রি ============
async def ig_2fa_entry(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """নিচের মেনুর "🔐 2FA Set" বাটন।"""
    lang = get_lang(update.effective_user.id)
    if context.user_data.get("current_task_type") != "instagram":
        await update.message.reply_text(tr(lang, "no_active_task"), reply_markup=get_main_keyboard(lang))
        return ConversationHandler.END
    await update.message.reply_text(tr(lang, "ig_ask_2fa"))
    return IG_2FA


async def uid_button_entry(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """নিচের মেনুর "UID দিন" বাটন।"""
    lang = get_lang(update.effective_user.id)
    if not context.user_data.get("fb_account"):
        await update.message.reply_text(tr(lang, "fb_no_active"), reply_markup=get_main_keyboard(lang))
        return ConversationHandler.END
    await update.message.reply_text(tr(lang, "fb_ask_uid"))
    return FB_UID


async def conv_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data
    user = update.effective_user
    lang = get_lang(user.id)
    st = get_user_stats(user.id)

    if data.startswith("setprice_"):
        if user.id != ADMIN_ID:
            return ConversationHandler.END
        key = data[len("setprice_"):]
        if key in TEXT_LABELS:
            context.user_data["price_key"] = key
            await query.message.reply_text(
                f"{TEXT_LABELS[key]}\nবর্তমান: @{settings[key]}\n\n"
                "নতুন ইউজারনেম লিখুন (@ সহ বা ছাড়া, বাতিল করতে /cancel):"
            )
            return PRICE_INPUT
        if key in COUNT_LABELS:
            context.user_data["price_key"] = key
            await query.message.reply_text(
                f"{COUNT_LABELS[key]}\nবর্তমান: {settings.get(key, 0)}\n\n"
                "নতুন সংখ্যা (পূর্ণ সংখ্যা) লিখুন (বাতিল করতে /cancel):"
            )
            return PRICE_INPUT
        if key not in PRICE_LABELS:
            return ConversationHandler.END
        context.user_data["price_key"] = key
        await query.message.reply_text(
            f"{PRICE_LABELS[key]}\nবর্তমান: {sget(key)} {price_unit(key)}\n\n"
            "নতুন সংখ্যা লিখুন (বাতিল করতে /cancel):"
        )
        return PRICE_INPUT

    if data == "ig_2fa":
        if context.user_data.get("current_task_type") != "instagram":
            await query.message.reply_text(
                tr(lang, "no_active_task"), reply_markup=get_main_keyboard(lang)
            )
            return ConversationHandler.END
        await query.message.reply_text(tr(lang, "ig_ask_2fa"))
        return IG_2FA

    if data == "fb_uid":
        if not context.user_data.get("fb_account"):
            await query.message.reply_text(
                tr(lang, "fb_no_active"), reply_markup=get_main_keyboard(lang)
            )
            return ConversationHandler.END
        await query.message.reply_text(tr(lang, "fb_ask_uid"))
        return FB_UID

    if data == "fb_cancel":
        release_fb_account(context)
        try:
            await query.message.delete()
        except Exception:
            pass
        await query.message.reply_text(
            tr(lang, "fb_cancelled"), reply_markup=get_main_keyboard(lang)
        )
        return ConversationHandler.END

    if data == "sell_usd_start":
        if not work_on("usd"):
            await work_closed_reply(query.message, context, "usd", lang)
            return ConversationHandler.END
        await query.message.reply_text(tr(lang, "usd_ask_amt"))
        return SELL_USD_AMT

    if data == "sell_usd_done":
        await query.message.reply_text(tr(lang, "usd_ask_proof"))
        return SELL_USD_PROOF

    if data in ("withdraw_bkash", "withdraw_nagad", "withdraw_recharge", "withdraw_binance"):
        # আগের পাঠানো পুরনো ইনলাইন বাটনের জন্য
        return await start_withdraw(query.message, context, user.id, data.split("_", 1)[1])

    return ConversationHandler.END


# ============ ডলার বিক্রি ============
async def receive_sell_usd_amt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lang = get_lang(update.effective_user.id)
    if not work_on("usd"):
        await work_closed_reply(update.message, context, "usd", lang)
        return ConversationHandler.END
    try:
        amt = to_num(update.message.text)
        if amt <= 0:
            raise ValueError
    except ValueError:
        await update.message.reply_text(tr(lang, "usd_bad_num"))
        return SELL_USD_AMT
    context.user_data["sell_usd_amt"] = amt
    kb = [[InlineKeyboardButton("Payment Done ✅", callback_data="sell_usd_done")]]
    await update.message.reply_text(
        tr(
            lang,
            "usd_send",
            uid=BINANCE_UID,
            addr=USDT_BEP20_ADDRESS,
            amt=amt * settings["usd_rate"],
        ),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(kb),
    )
    return ConversationHandler.END


async def receive_sell_usd_proof(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lang = get_lang(update.effective_user.id)
    if update.message.photo:
        context.user_data["sell_usd_photo"] = update.message.photo[-1].file_id
        context.user_data["sell_usd_warn"] = shot_reused(update.effective_user.id, update.message.photo[-1])
        await update.message.reply_text(tr(lang, "usd_ask_acc"))
        return SELL_USD_ACC
    await update.message.reply_text(tr(lang, "usd_need_photo"))
    return SELL_USD_PROOF


async def receive_sell_usd_acc(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    acc = (update.message.text or "").strip()
    amt = context.user_data.get("sell_usd_amt", 0)
    if not acc or len(acc) > 200:
        await update.message.reply_text("⚠️ সঠিক অ্যাকাউন্ট নম্বর দিন (সর্বোচ্চ ২০০ অক্ষর)।\nPlease send a valid account (max 200 characters).")
        return SELL_USD_ACC
    text = context.user_data.get("sell_usd_warn", "") + (
        "⚠️ টাকা পাঠানোর আগে Binance/ব্লকচেইনে USDT এসেছে কি না দেখুন।\n"
        "🪙 ডলার সেল রিকোয়েস্ট\n"
        f"ইউজার: {esc(user.first_name)} (<code>{user.id}</code>)\n"
        f"পরিমাণ: {amt} USD\n"
        f"অ্যাকাউন্ট: <code>{esc(acc)}</code>"
    )
    if await notify_admin(context, text, photo=context.user_data.get("sell_usd_photo")) is None:
        await update.message.reply_text("⚠️ রিকোয়েস্ট জমা হয়নি। কিছুক্ষণ পরে অ্যাকাউন্টটি আবার পাঠান।\nNot submitted, please send your account again shortly.")
        return SELL_USD_ACC
    context.user_data.pop("sell_usd_photo", None)
    context.user_data.pop("sell_usd_warn", None)
    lang = get_lang(user.id)
    await update.message.reply_text(
        tr(lang, "usd_req_ok"), reply_markup=get_main_keyboard(lang)
    )
    return ConversationHandler.END


# ============ উইথড্র ============
_BN_REV = str.maketrans("0123456789", "০১২৩৪৫৬৭৮৯")


def wd_limits(code):
    """(সর্বনিম্ন, চার্জ) — সবসময় টাকায়। Binance এ USDT সেটিংকে রেট দিয়ে টাকায় বদলানো হয়।"""
    if code == "binance":
        rate = float(sget("wd_binance_rate")) or 1.0
        return float(sget("wd_binance_min")) * rate, float(sget("wd_binance_fee")) * rate
    return float(sget(f"wd_{code}_min")), float(sget(f"wd_{code}_fee"))


def wd_min_display(lang, code):
    if code == "binance":
        mn_tk, _ = wd_limits(code)
        return f"{format(float(sget('wd_binance_min')), 'g')} USDT (≈ {mn_tk:.2f}৳)"
    s = f"{format(float(sget(f'wd_{code}_min')), 'g')}৳"
    return s.translate(_BN_REV) if lang == "bn" else s


async def start_withdraw(message, context, uid, code):
    """মাধ্যম বাছাইয়ের পর: ব্যালেন্স সর্বনিম্নের কম হলে আটকায়, নইলে নাম্বার/অ্যাড্রেস চায়।"""
    lang = get_lang(uid)
    st = get_user_stats(uid)
    min_tk, fee_tk = wd_limits(code)
    min_tk = max(min_tk, fee_tk + 0.01)
    if float(st["balance"]) < min_tk:
        await send_wd_keyboard(
            message,
            tr(lang, "wd_min_err2", min=wd_min_display(lang, code), bal=f"{float(st['balance']):.2f}"),
            lang,
        )
        return ConversationHandler.END
    context.user_data["withdraw_code"] = code
    # অ্যাডমিনকে সবসময় বাংলা নাম যায়; ইউজারকে তার ভাষার নাম দেখানো হয়
    context.user_data["withdraw_method"] = WD_ADMIN_NAME[code]
    context.user_data["withdraw_min"] = min_tk
    context.user_data["withdraw_fee"] = fee_tk
    if code == "binance":
        await message.reply_text(tr(lang, "wd_ask_binance"))
    else:
        await message.reply_text(tr(lang, "wd_ask_number", method=tr(lang, WD_TR_NAME[code])))
    return WITHDRAW_NUM


async def withdraw_entry(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """উত্তোলন মেনুর কিবোর্ড বাটন (Binance/রিচার্জ/বিকাশ/নগদ) চাপলে।"""
    text = update.message.text or ""
    for code in WD_CODES:
        if WD_BTN_PATTERNS[code].match(text):
            return await start_withdraw(update.message, context, update.effective_user.id, code)
    return ConversationHandler.END


async def receive_withdraw_num(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lang = get_lang(update.effective_user.id)
    info = (update.message.text or "").strip()
    if context.user_data.get("withdraw_code") == "binance":
        ok = 6 <= len(info) <= 100 and "\n" not in info
    else:
        info = re.sub(r"[\s\-]", "", info.translate(BN_DIGITS))
        info = re.sub(r"^\+?88(?=01)", "", info)
        ok = bool(re.fullmatch(r"01[3-9][0-9]{8}", info))
    if not ok:
        await update.message.reply_text("⚠️ সঠিক নম্বর/অ্যাড্রেস দিন। বাতিল করতে /cancel\nPlease send a valid number/address.")
        return WITHDRAW_NUM
    context.user_data["withdraw_info"] = info
    await update.message.reply_text(tr(lang, "wd_ask_amt"))
    return WITHDRAW_AMT


async def receive_withdraw_amt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    lang = get_lang(user.id)
    ud = context.user_data
    code = ud.get("withdraw_code", "bkash")
    try:
        amt = to_num((update.message.text or "").strip().translate(BN_DIGITS))
    except ValueError:
        await update.message.reply_text(tr(lang, "wd_bad_num"))
        return WITHDRAW_AMT
    amt = math.floor(amt * 100 + 1e-6) / 100   # দুই দশমিক, ফেরতের সময় গরমিল হবে না

    min_amt, fee = wd_limits(code)
    min_amt = max(min_amt, fee + 0.01)
    if amt < min_amt:
        await update.message.reply_text(tr(lang, "wd_min_again2", min=wd_min_display(lang, code)))
        return WITHDRAW_AMT

    st = get_user_stats(user.id)
    if amt > float(st["balance"]) + 1e-9:
        await update.message.reply_text(
            tr(lang, "wd_no_balance"), reply_markup=get_main_keyboard(lang)
        )
        return ConversationHandler.END

    st["balance"] = max(0.0, round(float(st["balance"]) - amt, 4))
    st["wd_pending"] = float(st.get("wd_pending", 0)) + amt
    save_user_stats()
    # টাকা কাটার সাথে সাথেই রেকর্ড, যাতে পরে কোনো এরর হলেও টাকা হারিয়ে না যায়
    wd_id = wd_record(user, ud, amt, None, dup=wd_dup_users(user.id, ud.get("withdraw_info")))

    if code == "binance":
        rate = float(sget("wd_binance_rate")) or 1.0
        fee_txt = f"{format(float(sget('wd_binance_fee')), 'g')} USDT"
        net_txt = f"{max(0.0, amt / rate - float(sget('wd_binance_fee'))):.2f} USDT"
        admin_money = (
            f"পরিমাণ: {format_amount(amt)} টাকা (≈ {amt / rate:.2f} USDT)\n"
            f"➖ চার্জ: {fee_txt}\n✅ পাঠাতে হবে: {net_txt}\n"
        )
    else:
        fee_txt = f"{format(fee, 'g')} BDT"
        net_txt = f"{format(amt - fee, 'g')} BDT"
        admin_money = (
            f"পরিমাণ: {format_amount(amt)} টাকা\n"
            f"➖ চার্জ: {format(fee, 'g')} টাকা\n✅ পাঠাতে হবে: {format(amt - fee, 'g')} টাকা\n"
        )

    _wd_dups = wd_dup_users(user.id, ud.get("withdraw_info"))
    text = (
        "💸 উইথড্র রিকোয়েস্ট\n"
        f"ইউজার: {esc(user.first_name)} (<code>{user.id}</code>)\n"
        f"মাধ্যম: {esc(ud.get('withdraw_method', ''))}\n"
        + admin_money
        + f"তথ্য: <code>{esc(ud.get('withdraw_info'))}</code>"
    )
    if _wd_dups:
        text += (
            f"\n\n⚠️ <b>ডুপ্লিকেট নম্বর সন্দেহ!</b> এই তথ্য আগে {len(_wd_dups)} টি আলাদা ইউজার আইডি দিয়ে এসেছে: "
            + ", ".join(f"<code>{u}</code>" for u in _wd_dups[:5])
        )
    auto_tag_one(user.id)
    _tw = tag_alert_block(user.id)
    if _tw:
        text += "\n\n" + _tw
    review_kb = InlineKeyboardMarkup([[
        ibtn("❌ বাতিল (ফেরত)", callback_data=f"wdx:{user.id}:{amt:.2f}", style=RED),
        ibtn("✅ পেমেন্ট হয়েছে", callback_data=f"wdok:{user.id}:{amt:.2f}", style=GREEN),
    ]])
    sent_adm = await notify_admin(context, text, reply_markup=review_kb)
    for e in reversed(withdraw_log):
        if e["id"] == wd_id:
            e["mid"] = sent_adm.message_id if sent_adm else None
            save_json_file(WITHDRAW_FILE, withdraw_log)
            break
    await update.message.reply_text(
        tr(lang, "wd_ok2", amt=format_amount(amt), fee=fee_txt, net=net_txt),
        reply_markup=get_main_keyboard(lang),
    )
    return ConversationHandler.END


_wd_done = set()


async def wd_review(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """উইথড্র রিকোয়েস্টের নিচের বাটন: ✅ পেমেন্ট হয়েছে / ❌ বাতিল (টাকা ফেরত)।"""
    query = update.callback_query
    if update.effective_user.id != ADMIN_ID:
        await query.answer()
        return
    try:
        code, uid_s, amt_s = query.data.split(":")
        tid, amt = int(uid_s), float(amt_s)
    except Exception:
        await query.answer()
        return
    key = (query.message.chat_id, query.message.message_id)
    if key in _wd_done:
        await query.answer("এই রিকোয়েস্ট আগেই সম্পন্ন করা হয়েছে।", show_alert=True)
        return
    _e = wd_lookup(tid, amt, query.message.message_id)
    if _e is not None and _e["st"] != "pending":
        await query.answer("এই রিকোয়েস্ট আগেই সম্পন্ন করা হয়েছে।", show_alert=True)
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass
        return
    if _e is None:
        await query.answer("রেকর্ড পাওয়া যায়নি, তাই কিছু বদলানো হয়নি। যাচাই করে /refund ব্যবহার করুন।", show_alert=True)
        return
    _wd_done.add(key)
    wd_set_status(_e, "paid" if code == "wdok" else "cancelled")

    st = get_user_stats(tid)
    st["wd_pending"] = max(0.0, float(st.get("wd_pending", 0)) - amt)
    if code == "wdok":
        st["total_withdrawn"] = float(st.get("total_withdrawn", 0)) + amt
        save_user_stats()
        await safe_send(context, tid, tr(get_lang(tid), "wd_paid", amt=format_amount(amt)))
        result = "✅ <b>পেমেন্ট হয়েছে</b> (ইউজারকে মেসেজ গেছে)"
        await query.answer("✅ পেমেন্ট সম্পন্ন")
    else:
        st["balance"] = float(st.get("balance", 0)) + amt
        save_user_stats()
        await safe_send(context, tid, tr(get_lang(tid), "wd_rejected", amt=format_amount(amt)))
        result = "❌ <b>বাতিল করা হয়েছে</b> (টাকা ব্যালেন্সে ফেরত গেছে)"
        await query.answer("❌ বাতিল, টাকা ফেরত")
    try:
        if query.message.caption is not None:
            await query.edit_message_caption(
                caption=(query.message.caption_html or "") + "\n\n" + result,
                parse_mode="HTML", reply_markup=None,
            )
        else:
            await query.edit_message_text(
                text=(query.message.text_html or "") + "\n\n" + result,
                parse_mode="HTML", reply_markup=None,
            )
    except Exception:
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass


# ============ কাজের স্ক্রিনশট জমা ============
async def ask_proof(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lang = get_lang(update.effective_user.id)
    _og = context.user_data.get("og")
    if _og:     # পুরাতন জিমেইলের জমা
        if _og.get("step") == "ready":
            await og_submit(update, context)
        else:
            await update.message.reply_text(og_prompt(lang, _og), reply_markup=og_cancel_kb(lang))
        return ConversationHandler.END
    if not context.user_data.get("current_task_text"):
        await update.message.reply_text(
            tr(lang, "no_active_task"),
            reply_markup=get_main_keyboard(lang),
        )
        return ConversationHandler.END
    await update.message.reply_text(tr(lang, "ask_screenshot"))
    return PROOF_SUBMIT


async def check_referral_bonus(context, user_id):
    """শর্ত: নতুন ইউজারের নির্ধারিত সংখ্যক (ডিফল্ট ৪টি) জিমেইল অ্যাডমিন "সম্পূর্ণ" করলে তবেই রেফারকারী বোনাস পায়।
    রিজেক্ট করা জিমেইল গোনা হয় না।
    সংখ্যা /setrefgmail দিয়ে বদলানো যায়; বোনাসের পরিমাণ অ্যাডমিন সেটিং (referral_bonus) থেকে আসে।"""
    st = get_user_stats(user_id)
    need = int(settings.get("referral_gmail_required", 4))
    if st.get("ref_bonus_paid") or st.get("gmail_completed", 0) < need:
        return
    rid = st.get("referred_by")
    if not rid:
        return
    st["ref_bonus_paid"] = True
    bonus = float(settings.get("referral_bonus", 5))
    rst = get_user_stats(rid)
    rst["balance"] += bonus
    rst["ref_earnings"] += bonus
    rst["total_income"] = float(rst.get("total_income", 0)) + bonus
    ledger_add("expense", bonus, "রেফারেল বোনাস", auto=True)
    save_user_stats()
    await safe_send(
        context, rid, tr(get_lang(rid), "ref_bonus", amt=format_amount(bonus))
    )


_gmail_review_done = set()


# ============ নষ্ট অ্যাকাউন্টের পরিচয় (UID / জিমেইল / ইনস্টাগ্রাম ইউজারনেম) ============
FB_UID_RE = re.compile(r"(?<![A-Za-z])UID:\s*([0-9]{10,20})")
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
GMAIL_LABEL_RE = re.compile(
    r"(?:user\s*name|username|gmail|e-?mail|ইউজার\s*নেম|ইউজারনেম|জিমেইল|ইমেইল)\s*[:：=\-]\s*([A-Za-z0-9._%+@-]{3,60})",
    re.I,
)
IG_LABEL_RE = re.compile(
    r"(?:user\s*name|username|insta(?:gram)?|ইউজার\s*নেম|ইউজারনেম|ইনস্টাগ্রাম)\s*[:：=\-]\s*@?([A-Za-z0-9._]{2,30})",
    re.I,
)
IG_HANDLE_RE = re.compile(r"@([A-Za-z0-9._]{2,30})")


TT_LABEL_RE = re.compile(r"TikTok\s*ইউজার\s*নেম\s*[:：]\s*@?([A-Za-z0-9._]{2,24})")


def extract_ident_from_text(kind, text):
    """অ্যাডমিনের কাছে আসা জমার লেখা থেকে অ্যাকাউন্টের UID / জিমেইল / ইউজারনেম বের করে (না পেলে None)।"""
    text = text or ""
    if "কাজের বিবরণ:" in text:
        text = text.split("কাজের বিবরণ:", 1)[1]
    if kind == "fb":
        m = FB_UID_RE.search(text)
        return m.group(1) if m else None
    if kind == "gmail":
        m = EMAIL_RE.search(text)
        if m:
            return m.group(0)
        m = GMAIL_LABEL_RE.search(text)
        return m.group(1).strip(".,;") if m else None
    if kind == "tt":
        m = TT_LABEL_RE.search(text)
        return ("@" + m.group(1)) if m else None
    if kind == "ig":
        m = IG_LABEL_RE.search(text)
        if m:
            return "@" + m.group(1).strip(".")
        m = IG_HANDLE_RE.search(text)
        return "@" + m.group(1).strip(".") if m else None
    return None


def pull_ident(kind, text):
    """অ্যাডমিনের কমান্ডের লেখা থেকে অ্যাকাউন্ট পরিচয় আলাদা করে। ফেসবুক: ১৪-১৬ সংখ্যার UID,
    জিমেইল: abc@gmail.com, ইনস্টাগ্রাম: @username। return: (পরিচয় বা None, বাকি লেখা)"""
    text = text or ""
    for tok in text.split():
        t = tok.strip(".,;:()")
        if kind == "fb" and re.fullmatch(r"[0-9০-৯]{14,16}", t):
            return t.translate(BN_DIGITS), text.replace(tok, "", 1).strip()
        if kind == "gmail" and EMAIL_RE.fullmatch(t):
            return t, text.replace(tok, "", 1).strip()
        if kind == "tt" and re.fullmatch(r"@[A-Za-z0-9._]{2,24}", t):
            return t, text.replace(tok, "", 1).strip()
        if kind == "ig" and re.fullmatch(r"@[A-Za-z0-9._]{2,30}", t):
            return t, text.replace(tok, "", 1).strip()
    return None, text


TASK_PRICE_KEY = {"gmail": "gmail_price", "fb": "fb_price", "ig": "ig_price", "tt": "tt_price"}
SELL_PRICE_KEY = {"gmail": "sell_gmail_price", "fb": "sell_fb_price", "ig": "sell_ig_price", "tt": "sell_tt_price"}


def approve_label(kind, ident):
    """মেসেজে দেখানো পরিচয়: জিমেইলের ইউজারনেম (@gmail.com ছাড়া), ফেসবুকের UID, ইনস্টাগ্রামের ইউজারনেম।"""
    if not ident:
        return "অ্যাকাউন্ট"
    if kind == "gmail":
        return ident.split("@")[0]
    return ident.lstrip("@")


def acc_line(lang, kind, ident):
    return tr(lang, "bad_acc_" + kind, x=ident) if ident else ""


# ইউজার কোন কোন অ্যাকাউন্ট জমা দিয়েছে (রিভিউ হওয়ার আগ পর্যন্ত) — কমান্ডে পরিচয় না দিলে ১টাই থাকলে সেটা ধরা হয়
def sub_add(st, kind, ident):
    if not ident:
        return
    lst = st.setdefault("subs_" + kind, [])
    lst.append(ident)
    del lst[:-30]


def sub_remove(st, kind, ident):
    lst = st.get("subs_" + kind, [])
    if ident in lst:
        lst.remove(ident)


def sub_single(st, kind):
    lst = st.get("subs_" + kind, [])
    return lst[0] if len(lst) == 1 else None




async def _user_label(context, user_id, st):
    name = st.get("name") or ""
    uname = st.get("username") or ""
    try:
        chat = await context.bot.get_chat(user_id)
        name = chat.full_name or chat.first_name or name
        uname = chat.username or uname
    except Exception:
        pass
    label = (
        f"👤 নাম: {html.escape(name) if name else 'অজানা'}\n"
        f"🆔 আইডি: <code>{user_id}</code>\n"
        + (f"🔗 ইউজারনেম: @{html.escape(uname)}\n" if uname else "")
    )
    return label


async def gmail_review(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """অ্যাডমিনের কাছে আসা জিমেইল / ফেসবুক / ইনস্টাগ্রাম জমার নিচের ❌ রিজেক্ট / ✅ সম্পূর্ণ বাটনের কাজ।"""
    query = update.callback_query
    if update.effective_user.id != ADMIN_ID:
        await query.answer()
        return
    try:
        code, uid_s = query.data.split(":")
        tid = int(uid_s)
        prefix = code[:2]                     # gm / fb / ig
        action = code[2:]                     # ok / x
        kind = {"gm": "gmail", "fb": "fb", "ig": "ig", "tt": "tt"}[prefix]
    except Exception:
        await query.answer()
        return

    key = (query.message.chat_id, query.message.message_id)
    if key in _gmail_review_done:
        await query.answer("এই জমাটি আগেই সম্পন্ন করা হয়েছে।", show_alert=True)
        return
    if bulk_already_done(tid, kind, extract_ident_from_text(kind, query.message.caption or query.message.text)):
        _gmail_review_done.add(key)
        await query.answer("এই জমাটি বাল্ক রিভিউতে আগেই সম্পন্ন হয়েছে।", show_alert=True)
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass
        return
    # টাকা দেওয়ার আগে নিশ্চিত হই যে জমাটি এখনো অপেক্ষমাণ (/add, /reject বা প্যানেলে নিষ্পত্তি হলে আবার টাকা যাবে না)
    _ident = extract_ident_from_text(kind, query.message.caption or query.message.text)
    if not any(e["u"] == tid and e["k"] == kind and e["s"] == "pending"
               and (not _ident or not e["i"] or e["i"] == _ident) for e in activity_log):
        await query.answer("এই জমাটি আগেই নিষ্পত্তি হয়েছে বা রেকর্ডে নেই। দরকার হলে /add ব্যবহার করুন।", show_alert=True)
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass
        return
    _gmail_review_done.add(key)

    st = get_user_stats(tid)
    if st["pending"] > 0:
        st["pending"] -= 1
    ident = extract_ident_from_text(kind, query.message.caption or query.message.text)
    sub_remove(st, kind, ident)
    update_log_status(tid, kind, ident, "ok" if action == "ok" else "bad")

    msg_key = {"gmail": "gmail", "fb": "fb", "ig": "ig", "tt": "tt"}[kind]
    final_markup = None
    if action == "ok":
        st["completed"] += 1
        # সম্পূর্ণ করা কাজ পরে /add দিলে আবার গোনা হবে না (সব ধরনের কাজের জন্য)
        st["gmail_credit"] = st.get("gmail_credit", 0) + 1
        if kind == "gmail":
            # শুধু জিমেইল রেফার বোনাসের হিসাবে গোনা হয়
            st["gmail_completed"] = st.get("gmail_completed", 0) + 1
        if kind == "fb":
            st["fb_completed"] = st.get("fb_completed", 0) + 1
        # কাজের দাম সরাসরি ব্যালেন্সে যোগ
        price = float(sget(TASK_PRICE_KEY[kind]))
        st["balance"] = float(st.get("balance", 0)) + price
        st["total_income"] = float(st.get("total_income", 0)) + price
        st["has_completed_first_task"] = True
        save_user_stats()
        if kind == "ig":
            _un = approve_label(kind, ident)
            await send_ig_custom(
                context, tid,
                ig_approved_text(_un, f"{price:.2f}"),
                ig_approved_text(_un, f"{price:.2f}", html_mode=False),
            )
        else:
            await safe_send(
                context, tid,
                tr(get_lang(tid), "task_approved", x=approve_label(kind, ident), amt=f"{price:.2f}"),
            )
        if kind == "gmail":
            await check_referral_bonus(context, tid)
        result = f"✅ <b>সম্পূর্ণ করা হয়েছে</b> (+{price:.2f} টাকা ব্যালেন্সে গেছে, ইউজারকে মেসেজ গেছে)"
        final_markup = late_bad_markup(prefix, tid)  # পরে অ্যাকাউন্ট নষ্ট হলে এই বাটন চাপবেন
        await query.answer("✅ সম্পূর্ণ করা হয়েছে")
    else:
        save_user_stats()
        if kind == "ig":
            # ইনস্টাগ্রাম রিজেক্ট: ইউজারনেম | পাসওয়ার্ড | 2FA Key সহ দেখাবে
            _src = query.message.caption or query.message.text or ""
            _body = _src.split("কাজের বিবরণ:", 1)[1] if "কাজের বিবরণ:" in _src else _src
            _pw = ig_task_password(_body) or "-"
            _km = re.search(r"2FA\s*Key\s*[:：]\s*(\S+)", _src)
            _key = _km.group(1) if _km else "-"
            _un = (ident or "-").lstrip("@")
            bad_text = None
            await send_ig_custom(
                context, tid,
                ig_rejected_text(_un, _pw, _key),
                ig_rejected_text(_un, _pw, _key, html_mode=False),
            )
        else:
            bad_text = tr(get_lang(tid), msg_key + "_bad")
            if ident:
                bad_text += "\n\n" + acc_line(get_lang(tid), kind, ident)
        if bad_text is not None:
            await safe_send(context, tid, bad_text)
        result = "❌ <b>রিজেক্ট করা হয়েছে</b> (ইউজারকে মেসেজ গেছে)"
        if ident:
            result += f"\n🆔 {esc(ident)}"
        await query.answer("❌ রিজেক্ট করা হয়েছে")

    try:
        if query.message.caption is not None:
            await query.edit_message_caption(
                caption=(query.message.caption_html or "") + "\n\n" + result,
                parse_mode="HTML",
                reply_markup=final_markup,
            )
        else:
            await query.edit_message_text(
                text=(query.message.text_html or "") + "\n\n" + result,
                parse_mode="HTML",
                reply_markup=final_markup,
            )
    except Exception:
        try:
            await query.edit_message_reply_markup(reply_markup=final_markup)
        except Exception:
            pass



# ============ সম্পূর্ণ করার পরে অ্যাকাউন্ট নষ্ট হলে ============
# "✅ সম্পূর্ণ" চাপার পর কাজটি ইউজারের গণনায় (জিমেইল/ফেসবুক সেল, লক বোনাসের শর্ত) উঠে যায়।
# পরে অ্যাকাউন্ট নষ্ট হলে এখান থেকে ইউজারকে জানিয়ে সেই গণনা আবার কমিয়ে দেওয়া যায়।
_late_bad_done = set()
LATE_KIND = {"gm": "gmail", "fb": "fb", "ig": "ig", "tt": "tt"}
LATE_LABEL = {"gmail": "জিমেইল", "fb": "ফেসবুক", "ig": "ইনস্টাগ্রাম", "tt": "টিকটক"}


def late_bad_markup(prefix, tid):
    return InlineKeyboardMarkup([[
        ibtn("⚠️ পরে নষ্ট হয়েছে", callback_data=f"{prefix}bad:{tid}", style=RED),
    ]])


async def apply_late_bad(context, tid, kind, cut_amt=0.0, note="", ident=None, cut_paid=False):
    """সম্পূর্ণ করা কাজ পরে নষ্ট: গণনা কমায়, (ইচ্ছে হলে) টাকা কাটে, ইউজারকে জানায়। return: অ্যাডমিনের জন্য সারাংশ।"""
    st = get_user_stats(tid)
    # একই কাজ দুবার নষ্ট ধরা/টাকা কাটা ঠেকানো: রেকর্ডে ✅ অবস্থায় থাকা কাজই কেবল ⚠️ হতে পারে
    entry = update_log_status(tid, kind, ident, "late")
    if entry is None:
        return False, (
            "⚠️ মিলে যায় এমন কোনো ✅ সম্পূর্ণ কাজ রেকর্ডে নেই (আগেই নষ্ট ধরা হয়েছে বা রেকর্ড মোছা)।\n"
            "🛡️ তাই আবার টাকা কাটা হয়নি, গণনাও বদলায়নি, ইউজারকে মেসেজও যায়নি।\n"
            "জোর করে টাকা কাটতে চাইলে /cut [User_ID] [টাকা] ব্যবহার করুন।")
    if st.get("completed", 0) > 0:
        st["completed"] -= 1
    if st.get("gmail_credit", 0) > 0:
        st["gmail_credit"] -= 1
    if kind == "gmail":
        st["gmail_completed"] = max(0, int(st.get("gmail_completed", 0)) - 1)
    elif kind == "fb":
        st["fb_completed"] = max(0, int(st.get("fb_completed", 0)) - 1)
    cut_done = 0.0
    if cut_paid and entry.get("pr") is not None:
        cut_amt = float(entry["pr"])     # বর্তমান দাম নয়, তখন যা দেওয়া হয়েছিল
    if cut_amt > 0:
        cut_done = min(cut_amt, float(st.get("balance", 0)))
        st["debt"] = round(float(st.get("debt", 0) or 0) + cut_amt - cut_done, 4)
        st["balance"] = max(0.0, float(st.get("balance", 0)) - cut_amt)
        st["total_income"] = max(0.0, float(st.get("total_income", 0)) - cut_amt)
    save_user_stats()
    if note:
        entry["why"] = note[:300]          # "কেন লস হলো" পাতায় দেখানোর জন্য
    entry["lc"] = float(cut_done)          # ইউজারের কাছ থেকে সত্যিই যা কাটা গেছে (লাভ-ক্ষতির হিসাবে ফেরত ধরা হয়)
    save_json_file(ACTIVITY_FILE, activity_log)

    lang = get_lang(tid)
    text = tr(lang, "late_bad_" + kind)
    if ident:
        text += "\n\n" + acc_line(lang, kind, ident)
    if cut_amt > 0:
        text += "\n" + tr(lang, "late_bad_cut", amt=format_amount(cut_amt))
    if note:
        text += f"\n\n📝 এডমিনের বার্তা:\n{note}"
    sent = await safe_send(context, tid, text)

    out = (
        f"⚠️ {LATE_LABEL[kind]} কাজ পরে নষ্ট হিসেবে চিহ্নিত।\n"
        f"📉 ইউজারের মোট সম্পূর্ণ: {st['completed']} টি"
    )
    if kind == "gmail":
        out += f" | জিমেইল সেল: {st['gmail_completed']} টি"
    if kind == "fb":
        out += f" | ফেসবুক সেল: {st['fb_completed']} টি"
    if cut_amt > 0:
        out += f"\n💸 কাটা হয়েছে: {format_amount(cut_amt)} টাকা (বর্তমান ব্যালেন্স: {format_amount(st['balance'])})"
    out += "\n🔔 ইউজারকে জানানো হয়েছে।" if sent else "\n❌ ইউজারকে মেসেজ পাঠানো যায়নি।"
    return True, out


async def late_bad_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """সম্পূর্ণ করা মেসেজের নিচের ⚠️ পরে নষ্ট হয়েছে বাটন (নিশ্চিত করার ধাপসহ)।"""
    query = update.callback_query
    if update.effective_user.id != ADMIN_ID:
        await query.answer()
        return
    try:
        code, uid_s = query.data.split(":")
        tid = int(uid_s)
        prefix = code[:2]
        action = code[2:]            # bad / badyes / badno
        kind = LATE_KIND[prefix]
    except Exception:
        await query.answer()
        return

    if action == "bad":
        await query.answer()
        await query.edit_message_reply_markup(reply_markup=InlineKeyboardMarkup([[
            ibtn("✅ হ্যাঁ, নষ্ট", callback_data=f"{prefix}badyes:{tid}", style=RED),
            ibtn("↩️ না", callback_data=f"{prefix}badno:{tid}", style=GREEN),
        ]]))
        return
    if action == "badno":
        await query.answer()
        await query.edit_message_reply_markup(reply_markup=late_bad_markup(prefix, tid))
        return

    key = ("late", query.message.chat_id, query.message.message_id)
    if key in _late_bad_done:
        await query.answer("এটি আগেই নষ্ট হিসেবে করা হয়েছে।", show_alert=True)
        return
    _late_bad_done.add(key)
    ident = extract_ident_from_text(kind, query.message.caption or query.message.text)
    done, summary = await apply_late_bad(context, tid, kind, cut_amt=float(sget(TASK_PRICE_KEY[kind])), ident=ident, cut_paid=True)
    if not done:
        await query.answer("⚠️ আগেই নষ্ট ধরা হয়েছে — আবার টাকা কাটা হয়নি।", show_alert=True)
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass
        return
    await query.answer("⚠️ নষ্ট হিসেবে চিহ্নিত, ইউজারকে জানানো হয়েছে")
    result = "⚠️ <b>পরে নষ্ট হয়েছে</b> (ইউজারকে মেসেজ গেছে, গণনা কমানো হয়েছে)"
    try:
        if query.message.caption is not None:
            await query.edit_message_caption(
                caption=(query.message.caption_html or "") + "\n\n" + result,
                parse_mode="HTML", reply_markup=None,
            )
        else:
            await query.edit_message_text(
                text=(query.message.text_html or "") + "\n\n" + result,
                parse_mode="HTML", reply_markup=None,
            )
    except Exception:
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass
    await context.bot.send_message(chat_id=ADMIN_ID, text=summary)


def make_late_bad_handler(kind, usage):
    """/badg [User_ID] [জিমেইল] [টাকা] [কারণ] — জিমেইল/UID/@ইউজারনেম, টাকা, কারণ সবই ইচ্ছেমতো"""
    async def handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if update.effective_user.id != ADMIN_ID:
            return
        raw = (update.message.text or "").split(maxsplit=2)
        try:
            tid = int(raw[1])
        except (IndexError, ValueError):
            ex = {"gmail": "abc@gmail.com", "fb": "100012345678901", "ig": "@username", "tt": "@username"}[kind]
            await update.message.reply_text(
                f"ব্যবহার: {usage} [User_ID] [{ex}]\n"
                f"টাকাও কাটতে: {usage} [User_ID] {ex} 20\n"
                f"কারণসহ: {usage} [User_ID] {ex} 20 কারণ লেখা  (টাকা না কাটলে 0 দিন)\n\n"
                f"ফল: কাজটি ইউজারের সম্পূর্ণ/সেল গণনা থেকে বাদ যাবে এবং ইউজার নষ্ট অ্যাকাউন্টের পরিচয়সহ মেসেজ পাবে।"
            )
            return
        rest = raw[2] if len(raw) > 2 else ""
        ident, rest = pull_ident(kind, rest)
        amt, note = 0.0, ""
        rp = rest.split(maxsplit=1)
        if rp:
            try:
                amt = max(0.0, to_num(rp[0]))
                note = rp[1].strip() if len(rp) > 1 else ""
            except ValueError:
                note = rest.strip()
        _done, summary = await apply_late_bad(context, tid, kind, amt, note, ident)
        await update.message.reply_text(summary)

    return handler


late_bad_gmail = make_late_bad_handler("gmail", "/badg")
late_bad_facebook = make_late_bad_handler("fb", "/badfb")
late_bad_instagram = make_late_bad_handler("ig", "/badig")
late_bad_tiktok = make_late_bad_handler("tt", "/badtt")


def shot_reused(uid, photo):
    """একই ছবি আগে কেউ জমা দিয়েছে কি না; সাথে ছবিটি মনে রাখে।"""
    fid = photo.file_unique_id
    seen = any(fid in (s.get("shots") or []) for s in user_data_db.values())
    st = get_user_stats(uid)
    st["shots"] = (st.get("shots", []) + [fid])[-50:]
    save_user_stats()
    return "⚠️ <b>এই স্ক্রিনশট আগেও জমা হয়েছে!</b>\n" if seen else ""


async def receive_proof(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    lang = get_lang(user.id)

    if not update.message.photo:
        await update.message.reply_text(tr(lang, "need_photo"))
        return PROOF_SUBMIT

    if context.user_data.get("current_task_type", "gmail") != "gmail":
        await update.message.reply_text(tr(lang, "no_active_task"), reply_markup=get_main_keyboard(lang))
        return ConversationHandler.END

    photo = update.message.photo[-1].file_id
    st = get_user_stats(user.id)
    st["pending"] += 1

    ttype = context.user_data.get("current_task_type", "gmail")
    tdesc = context.user_data.get("current_task_text", "বিবরণ নেই")
    _dups = []
    _ent = None
    if ttype == "gmail":
        st["gmail_submitted"] = st.get("gmail_submitted", 0) + 1
        _gid = extract_ident_from_text("gmail", tdesc)
        sub_add(st, "gmail", _gid)
        _dups = find_dup_submissions("gmail", _gid)
        _ent = log_submission(user, "gmail", _gid, dup=bool(_dups), pw=gm_task_password(tdesc) or None)
    save_user_stats()

    if ttype == "gmail" and tdesc in gmail_tasks:
        gmail_tasks.remove(tdesc)
        save_json_file(GMAIL_FILE, gmail_tasks)

    text = (
        "📩 স্ক্রিনশট জমা হয়েছে\n"
        f"ইউজার: {esc(user.first_name)} (<code>{user.id}</code>)\n"
        f"কাজের বিবরণ:\n{esc(tdesc[:(420 if _dups else 600)])}"
    )
    if _dups:
        text = dup_warning_text("gmail", _dups) + "\n\n" + text
    text = shot_reused(user.id, update.message.photo[-1]) + text
    review_kb = None
    if ttype == "gmail":
        review_kb = InlineKeyboardMarkup([[
            ibtn("❌ রিজেক্ট", callback_data=f"gmx:{user.id}", style=RED),
            ibtn("✅ সম্পূর্ণ", callback_data=f"gmok:{user.id}", style=GREEN),
        ]])
    await notify_admin(context, text, photo=photo, reply_markup=review_kb)
    if _ent is not None:
        rv_store(_ent, f"ইউজার: {esc(user.first_name)} (<code>{user.id}</code>)\nকাজের বিবরণ:\n{esc(tdesc[:450])}", photo=photo)
    clear_task_state(context)
    await update.message.reply_text(tr(lang, "shot_ok"), reply_markup=get_main_keyboard(lang))
    return ConversationHandler.END


# ============ ইনস্টাগ্রাম 2FA ============
async def receive_ig_2fa(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lang = get_lang(update.effective_user.id)
    is_ig = context.user_data.get("current_task_type") == "instagram"
    if not is_ig:
        await update.message.reply_text(tr(lang, "no_active_task"), reply_markup=get_main_keyboard(lang))
        return ConversationHandler.END
    raw_key = re.sub(r"\s", "", update.message.text or "")
    try:
        code = totp_now(raw_key)
    except ValueError:
        await update.message.reply_text(tr(lang, "ig_bad_2fa"))
        return IG_2FA
    context.user_data["ig_2fa_key"] = raw_key
    await update.message.reply_text(
        tr(lang, "ig_2fa_code", code=code),
        parse_mode="HTML",
        reply_markup=get_ig_finish_keyboard(lang),
    )
    return ConversationHandler.END


# ============ 🔐 2FA কোড বানানো ============
async def totp_entry(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lang = get_lang(update.effective_user.id)
    await update.message.reply_text(tr(lang, "totp_ask"), reply_markup=get_totp_keyboard(lang))
    return TOTP_KEY


async def receive_totp_key(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Key থেকে কোড বানিয়ে দেয়; Key কোথাও সেভ হয় না। পরপর আরও Key দেওয়া যায়।"""
    lang = get_lang(update.effective_user.id)
    now = time.time()
    try:
        code = totp_now(update.message.text or "", at=now)
    except ValueError:
        await update.message.reply_text(tr(lang, "ig_bad_2fa"), reply_markup=get_totp_keyboard(lang))
        return TOTP_KEY
    await update.message.reply_text(
        tr(lang, "totp_code", code=code, sec=30 - int(now % 30)),
        parse_mode="HTML",
        reply_markup=get_totp_keyboard(lang),
    )
    return TOTP_KEY


# ============ ফেসবুক কাজ ============
BN_DIGITS = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")


async def receive_fb_uid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lang = get_lang(update.effective_user.id)
    uid = (update.message.text or "").translate(BN_DIGITS).strip().replace(" ", "")
    if not re.fullmatch(r"[0-9]{14,16}", uid):
        await update.message.reply_text(tr(lang, "fb_bad_uid"))
        return FB_UID
    _dups = find_dup_submissions("fb", uid)
    if _dups and bool(sget("dup_guard")):
        await update.message.reply_text(DUP_FB_MSG.get(lang) or DUP_FB_MSG["bn"])
        _ak = (update.effective_user.id, uid)
        if _ak not in _dup_alerted:
            _dup_alerted.add(_ak)
            await notify_admin(
                context,
                f"🛡️ <b>ডুপ্লিকেট ফেসবুক UID আটকানো হয়েছে</b>\n"
                f"👤 {esc(update.effective_user.first_name)} <code>{update.effective_user.id}</code>\n"
                f"🆔 UID: <code>{esc(uid)}</code>\n\n" + dup_warning_text("fb", _dups),
            )
        return FB_UID
    context.user_data["fb_uid"] = uid
    await update.message.reply_text(tr(lang, "fb_ask_cookies"))
    return FB_COOKIES


async def receive_fb_cookies(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    lang = get_lang(user.id)
    cookies = (update.message.text or "").strip()
    acc = context.user_data.get("fb_account")
    uid = context.user_data.get("fb_uid")
    if not acc or not uid:
        await update.message.reply_text(
            tr(lang, "fb_no_active"),
            reply_markup=get_main_keyboard(lang),
        )
        return ConversationHandler.END
    if len(cookies) < 20:
        await update.message.reply_text(tr(lang, "fb_bad_cookies"))
        return FB_COOKIES

    st = get_user_stats(user.id)
    st["pending"] += 1
    sub_add(st, "fb", uid)
    _dups = find_dup_submissions("fb", uid)
    _ent = log_submission(user, "fb", uid, label=(acc or {}).get("first_name", ""), dup=bool(_dups),
                          pw=(acc or {}).get("password"))
    save_user_stats()

    username = f"@{user.username}" if user.username else "নেই"
    price = settings["fb_price"]
    send_as_file = len(cookies) > 2500
    report = (
        "📘 নতুন ফেসবুক কাজ জমা হয়েছে\n\n"
        f"👤 ইউজার: {esc(user.first_name)} ({esc(username)})\n"
        f"🆔 ইউজার ID: <code>{user.id}</code>\n\n"
        "📋 দেওয়া অ্যাকাউন্ট:\n"
        f"• First Name: <code>{esc(acc['first_name'])}</code>\n"
        f"• Last Name: <code>{esc(acc['last_name'])}</code>\n"
        f"• Password: <code>{esc(acc['password'])}</code>\n\n"
        f"📝 UID: <code>{esc(uid)}</code>\n"
    )
    if send_as_file:
        report += "🍪 Cookies: (বড় হওয়ায় নিচের ফাইলে দেওয়া হয়েছে)\n"
    else:
        report += f"🍪 Cookies:\n<code>{esc(cookies)}</code>\n"
    _rv_fb_body = report.split("\n\n", 1)[-1]
    if _dups:
        report = dup_warning_text("fb", _dups) + "\n\n" + report
    report += (
        f"\n✅ অনুমোদন: নিচের বাটন চাপুন (/add দিলে দুবার টাকা যেতে পারে)\n"
        f"❌ রিজেক্ট: <code>/rejectfb {user.id}</code>"
    )
    fb_review_kb = InlineKeyboardMarkup([[
        ibtn("❌ রিজেক্ট", callback_data=f"fbx:{user.id}", style=RED),
        ibtn("✅ সম্পূর্ণ", callback_data=f"fbok:{user.id}", style=GREEN),
    ]])
    await notify_admin(context, report, reply_markup=fb_review_kb)
    rv_store(_ent, _rv_fb_body, doc=cookies if send_as_file else None)
    vault_put(_ent, c=cookies)
    if send_as_file:
        try:
            await context.bot.send_document(
                chat_id=ADMIN_ID,
                document=io.BytesIO(cookies.encode("utf-8")),
                filename=f"cookies_{uid}.txt",
            )
        except Exception as e:
            logging.error("Cookies file send failed: %s", e)

    context.user_data.pop("fb_account", None)
    context.user_data.pop("fb_uid", None)
    await update.message.reply_text(
        tr(lang, "fb_submitted"),
        reply_markup=get_main_keyboard(lang),
    )
    return ConversationHandler.END


# ============ ক্যান্সেল / রাউটিং ============
async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    release_fb_account(context)
    lang = get_lang(update.effective_user.id)
    await update.message.reply_text(tr(lang, "cancelled"), reply_markup=get_main_keyboard(lang))
    return ConversationHandler.END


async def cancel_and_route(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """কনভারসেশনের মাঝে মেনু বাটন চাপলে সেটা চালু করে দেয়।"""
    if update.message.text in UID_BTN_TEXTS:
        return await uid_button_entry(update, context)
    if update.message.text == IG_2FA_TEXT:
        return await ig_2fa_entry(update, context)
    if update.message.text == TOTP_TEXT:
        if work_on("fb"):
            release_fb_account(context)
        return await totp_entry(update, context)
    if is_btn(update.message.text, "cancel") and context.user_data.get("fb_account"):
        await cancel_fb_task_clean(update, context, get_lang(update.effective_user.id))
        return ConversationHandler.END
    # ফেসবুক কাজ বন্ধ থাকলে হাতের অ্যাকাউন্ট রেখে দিই, নইলে সে আর জমা দিতে পারবে না
    if work_on("fb"):
        release_fb_account(context)
    if update.message.text in SUBMIT_TEXTS:
        return await ask_proof(update, context)
    await handle_text_messages(update, context)
    return ConversationHandler.END


ADMIN_COMMAND_GROUPS = [
    ("💰 প্রাইস প্যানেল", [
        ("prices", "দাম, লিমিট ও সাপোর্ট আইডি প্যানেল"),
        ("showprices", "বর্তমান সব দাম দেখুন"),
        ("setprice", "দাম বদলান: /setprice old 12"),
        ("wdicon", "উইথড্র বাটনে লোগো বসান"),
    ]),
    ("🛠️ মূল প্যানেল", [
        ("admin", "অ্যাডমিন প্যানেল (বাটন দিয়ে সব)"),
        ("commands", "সব কমান্ডের সাজানো তালিকা"),
        ("bonus", "লিডারবোর্ড, ফ্লাড, স্টক অ্যালার্ট"),
    ]),
    ("👥 ইউজার", [
        ("users", "মোট ইউজার ও কাজ"),
        ("activity", "সক্রিয়/নিষ্ক্রিয় ইউজার"),
        ("info", "ইউজারের বিস্তারিত"),
        ("block", "ইউজার ব্লক"),
        ("unblock", "ইউজার আনব্লক"),
        ("tag", "ইউজারকে ট্যাগ দিন"),
        ("untag", "ট্যাগ সরান"),
        ("tags", "ট্যাগ অনুযায়ী তালিকা"),
        ("autotag", "অটো ট্যাগ চালু/বন্ধ"),
        ("note", "ইউজারের নোট লিখুন"),
        ("notes", "নোট দেখুন"),
        ("delnote", "নোট মুছুন"),
    ]),
    ("💵 টাকা", [
        ("add", "ব্যালেন্স যোগ"),
        ("cut", "ব্যালেন্স কাটুন"),
        ("refund", "টাকা ফেরত দিন"),
        ("gift", "গিফট দিন: /gift ID টাকা"),
        ("paid", "ছবির ক্যাপশনে: পেমেন্ট প্রুফ"),
        ("cutnotice", "কাটার মেসেজ on/off"),
        ("setrefgmail", "রেফার বোনাসে কয়টি জিমেইল"),
    ]),
    ("💳 ডিপোজিট", [
        ("deposits", "অপেক্ষমাণ ডিপোজিট"),
        ("setdeposit", "বিকাশ/নগদ নির্দেশিকা সেট"),
        ("depcancel", "ডিপোজিট বাতিল"),
        ("depunblock", "ডিপোজিট ব্লক খুলুন"),
    ]),
    ("📋 রিভিউ", [
        ("review", "কাজ একটা একটা করে রিভিউ"),
        ("bulk", "একসাথে অনুমোদন/রিজেক্ট"),
        ("fraud", "ডুপ্লিকেট/ফ্রড তালিকা"),
        ("reasons", "রিজেক্টের কারণ দেখুন"),
        ("addreason", "রিজেক্টের কারণ যোগ"),
        ("delreason", "রিজেক্টের কারণ মুছুন"),
        ("rejectg", "জিমেইল রিজেক্ট"),
        ("rejectfb", "ফেসবুক রিজেক্ট"),
        ("rejectig", "ইনস্টাগ্রাম রিজেক্ট"),
        ("rejecttt", "TikTok রিজেক্ট"),
        ("badg", "পরে নষ্ট জিমেইল"),
        ("badfb", "পরে নষ্ট ফেসবুক"),
        ("badig", "পরে নষ্ট ইনস্টাগ্রাম"),
        ("badtt", "পরে নষ্ট TikTok"),
    ]),
    ("📧 জিমেইল স্টক", [
        ("addtask", "জিমেইল কাজ যোগ"),
        ("cleartasks", "সব জিমেইল কাজ মুছুন"),
    ]),
    ("📘 ফেসবুক স্টক", [
        ("addfb", "ফেসবুক অ্যাকাউন্ট যোগ"),
        ("fbpanel", "ফেসবুক প্যানেল"),
        ("fblist", "স্টকের তালিকা"),
        ("fbpass", "পাসওয়ার্ড বদলান"),
        ("delfb", "নম্বর ধরে মুছুন"),
        ("clearfb", "সব ফেসবুক স্টক মুছুন"),
    ]),
    ("📷 ইনস্টাগ্রাম স্টক", [
        ("addig", "ইউজারনেম যোগ"),
        ("igpanel", "ইনস্টাগ্রাম প্যানেল"),
        ("addigtask", "ইনস্টাগ্রাম কাজ যোগ"),
        ("iglist", "কাজের তালিকা"),
        ("igpass", "পাসওয়ার্ড বদলান"),
        ("delig", "নম্বর ধরে মুছুন"),
        ("clearigtasks", "সব ইনস্টাগ্রাম কাজ মুছুন"),
    ]),
    ("🎵 TikTok স্টক", [
        ("addtiktokname", "TikTok নাম যোগ"),
        ("addtiktokpass", "TikTok পাসওয়ার্ড যোগ"),
        ("tiktokstock", "স্টকের অবস্থা"),
        ("cleartiktok", "বাকি স্টক মুছুন"),
    ]),
    ("🛒 শপ", [
        ("shop", "স্টক, দাম, আজকের বিক্রি"),
        ("addstock", "Mail/Proxy স্টক যোগ"),
        ("setcost", "পণ্যের কেনা দাম"),
        ("buyhistory", "ইউজারের কেনাকাটা"),
    ]),
    ("📊 রিপোর্ট ও হিসাব", [
        ("report", "কে কয়টি অ্যাকাউন্ট খুলেছে"),
        ("dailyreport", "আজকের ডেইলি রিপোর্ট"),
        ("reporttime", "রিপোর্টের সময়"),
        ("profit", "লাভ-ক্ষতি"),
        ("income", "আয় যোগ"),
        ("expense", "খরচ যোগ"),
        ("ledger", "আয়-খরচের খাতা"),
        ("delentry", "খাতার এন্ট্রি মুছুন"),
        ("plbonus", "বোনাস খরচ ধরবে কি না"),
        ("export", "CSV ফাইল ডাউনলোড"),
    ]),
    ("📢 মেসেজ", [
        ("msg", "ইউজারকে মেসেজ"),
        ("aimsg", "Ai হেডিং সহ মেসেজ"),
        ("bc", "সবাইকে হুবহু মেসেজ"),
        ("notice", "সবাইকে নোটিশ"),
        ("online", "অনলাইন নোটিশ"),
    ]),
    ("⚙️ সেটিং ও ব্যাকআপ", [
        ("setsupportuser", "সাপোর্ট ইউজারনেম"),
        ("setsupportmsg", "সাপোর্ট বার্তা সেট"),
        ("resetsupportmsg", "সাপোর্ট বার্তা ডিফল্ট"),
        ("setreferraltext", "রেফারেলের বাড়তি লেখা"),
        ("clearreferraltext", "বাড়তি লেখা মুছুন"),
        ("emojiid", "কাস্টম ইমোজি আইডি"),
        ("setemoji", "কাস্টম ইমোজি সেট"),
        ("backup", "ডাটা ব্যাকআপ"),
        ("backupcheck", "ব্যাকআপ পরীক্ষা"),
    ]),
    ("🙋 সাধারণ", [
        ("start", "বট শুরু করুন"),
        ("profile", "আমার প্রোফাইল"),
        ("leaderboard", "লিডারবোর্ড"),
        ("language", "ভাষা বদলান"),
        ("mypurchases", "আমার কেনাকাটা"),
        ("cancel", "চলমান ধাপ বাতিল"),
    ]),
]


CMD_HELP = {
    "admin": "🛠️ অ্যাডমিন প্যানেল খুলুন",
    "commands": "📖 সব কমান্ডের তালিকা",
    "bonus": "🎁 গিফট ও সুরক্ষা মেনু",
    "users": "👥 মোট ইউজার দেখুন",
    "activity": "🟢 সক্রিয়/নিষ্ক্রিয় ইউজার",
    "info": "ℹ️ ইউজারের বিস্তারিত",
    "block": "🚫 ইউজার ব্লক করুন",
    "unblock": "🔓 ইউজার আনব্লক করুন",
    "tag": "🏷️ ইউজারকে ট্যাগ দিন",
    "untag": "✂️ ট্যাগ সরান",
    "tags": "🗂️ ট্যাগ তালিকা",
    "autotag": "🤖 অটো ট্যাগ",
    "note": "📝 ইউজার নোট লিখুন",
    "notes": "📒 ইউজার নোট দেখুন",
    "delnote": "🗑️ ইউজার নোট মুছুন",
    "add": "✅ কাজের টাকা যোগ",
    "cut": "➖ ব্যালেন্স কাটুন",
    "refund": "↩️ টাকা ফেরত দিন",
    "gift": "🏆 গিফটের টাকা দিন",
    "paid": "🧾 পেমেন্ট প্রুফ পাঠান",
    "cutnotice": "🔔 টাকা কাটার মেসেজ",
    "setrefgmail": "👥 রেফার বোনাসের শর্ত",
    "deposits": "💳 অপেক্ষমাণ ডিপোজিট",
    "setdeposit": "⚙️ ডিপোজিট নাম্বার ও মেসেজ",
    "depcancel": "❌ ডিপোজিট বাতিল",
    "depunblock": "🔓 ডিপোজিট ব্লক খুলুন",
    "review": "📋 একটা একটা রিভিউ",
    "bulk": "📥 একসাথে রিভিউ",
    "fraud": "🛡️ ফ্রড চেক",
    "reasons": "📄 রিজেক্টের কারণ দেখুন",
    "addreason": "➕ রিজেক্টের কারণ যোগ",
    "delreason": "🗑️ রিজেক্টের কারণ মুছুন",
    "rejectg": "❌ জিমেইল রিজেক্ট",
    "rejectfb": "❌ ফেসবুক রিজেক্ট",
    "rejectig": "❌ ইনস্টা রিজেক্ট",
    "rejecttt": "❌ TikTok রিজেক্ট",
    "badg": "⚠️ পরে নষ্ট জিমেইল",
    "badfb": "⚠️ পরে নষ্ট ফেসবুক",
    "badig": "⚠️ পরে নষ্ট ইনস্টা",
    "badtt": "⚠️ পরে নষ্ট TikTok",
    "addtask": "📧 জিমেইল কাজ যোগ",
    "cleartasks": "🧹 সব জিমেইল কাজ মুছুন",
    "addfb": "➕ ফেসবুক অ্যাকাউন্ট যোগ",
    "fbpanel": "📘 ফেসবুক প্যানেল",
    "fblist": "📋 ফেসবুক স্টক তালিকা",
    "fbpass": "🔑 ফেসবুক পাসওয়ার্ড বদল",
    "delfb": "🗑️ ফেসবুক নম্বর মুছুন",
    "clearfb": "🧹 সব ফেসবুক স্টক মুছুন",
    "addig": "➕ ইনস্টা ইউজারনেম যোগ",
    "igpanel": "📷 ইনস্টা প্যানেল",
    "addigtask": "➕ ইনস্টা কাজ যোগ",
    "iglist": "📋 ইনস্টা কাজের তালিকা",
    "igpass": "🔑 ইনস্টা পাসওয়ার্ড বদল",
    "delig": "🗑️ ইনস্টা নম্বর মুছুন",
    "clearigtasks": "🧹 সব ইনস্টা কাজ মুছুন",
    "addtiktokname": "➕ TikTok নাম যোগ",
    "addtiktokpass": "🔑 TikTok পাসওয়ার্ড যোগ",
    "tiktokstock": "📦 TikTok স্টক দেখুন",
    "cleartiktok": "🧹 TikTok স্টক মুছুন",
    "shop": "🛒 শপের স্টক ও বিক্রি",
    "addstock": "➕ শপে স্টক যোগ",
    "setcost": "🏷️ পণ্যের কেনা দাম",
    "buyhistory": "🛍️ ইউজারের কেনাকাটা",
    "report": "📊 কাজের রিপোর্ট",
    "dailyreport": "🗓️ ডেইলি রিপোর্ট",
    "reporttime": "⏰ রিপোর্টের সময় ঠিক করুন",
    "profit": "💰 লাভ-ক্ষতি দেখুন",
    "income": "📈 আয় যোগ করুন",
    "expense": "📉 খরচ যোগ করুন",
    "ledger": "📒 আয়-খরচের খাতা",
    "delentry": "🗑️ খাতার এন্ট্রি মুছুন",
    "plbonus": "🎁 বোনাস খরচ হিসাব",
    "export": "📤 CSV ডাউনলোড",
    "msg": "✉️ ইউজারকে মেসেজ",
    "aimsg": "⚡ Ai মেসেজ",
    "bc": "📣 সবাইকে হুবহু মেসেজ",
    "notice": "📢 সবাইকে নোটিশ",
    "online": "🟢 অনলাইন নোটিশ",
    "setsupportuser": "👤 সাপোর্ট ইউজারনেম",
    "setsupportmsg": "👮 সাপোর্ট বার্তা সেট",
    "resetsupportmsg": "♻️ সাপোর্ট বার্তা ডিফল্ট",
    "setreferraltext": "✏️ রেফারেল লেখা যোগ",
    "clearreferraltext": "🧽 রেফারেল লেখা মুছুন",
    "emojiid": "🔢 ইমোজি আইডি",
    "setemoji": "😀 ইমোজি সেট",
    "backup": "💾 ডাটা ব্যাকআপ",
    "backupcheck": "🔍 ব্যাকআপ পরীক্ষা",
    "start": "▶️ বট শুরু করুন",
    "profile": "🙍 আমার প্রোফাইল",
    "leaderboard": "🥇 লিডারবোর্ড",
    "language": "🌐 ভাষা বদলান",
    "mypurchases": "🛍️ আমার কেনাকাটা",
    "cancel": "✖️ চলমান ধাপ বাতিল",
    "prices": "💲 দামের প্যানেল",
    "showprices": "🧮 সব দাম দেখুন",
    "setprice": "💱 দাম পরিবর্তন",
    "wdicon": "🖼️ উইথড্র লোগো",
}


ADMIN_COMMAND_GROUPS = [(t, [(c, CMD_HELP.get(c, d)) for c, d in items]) for t, items in ADMIN_COMMAND_GROUPS]


async def commands_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/commands : অ্যাডমিনের সব কমান্ড বিভাগ অনুযায়ী।"""
    if update.effective_user.id != ADMIN_ID:
        return
    chunk = ""
    for title, items in ADMIN_COMMAND_GROUPS:
        block = f"<b>{title}</b>\n" + "".join(f"/{c} — {esc(d)}\n" for c, d in items) + "\n"
        if len(chunk) + len(block) > 3500:
            await update.message.reply_text(chunk, parse_mode="HTML")
            chunk = ""
        chunk += block
    chunk += "📎 ব্যাকআপ ফেরাতে: ফাইল পাঠিয়ে ক্যাপশনে /restore লিখুন।"
    await update.message.reply_text(chunk, parse_mode="HTML")


async def update_guard(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """সবার আগে চলে: এডিট করা মেসেজ বাদ (নইলে পুরনো /add এডিট করলে আবার টাকা যেত),
    আর অ্যাডমিন ছাড়া কেউ গ্রুপে বট ব্যবহার করতে পারবে না (ব্যালেন্স/তথ্য ফাঁস ঠেকাতে)।"""
    if update.edited_message or update.edited_channel_post or update.channel_post:
        raise ApplicationHandlerStop   # চ্যানেলের পোস্টে ইউজার/মেসেজ থাকে না, তাই বাদ
    if update.message or update.callback_query:
        chat, user = update.effective_chat, update.effective_user
        if chat and chat.type != "private" and (not user or user.id != ADMIN_ID):
            if update.callback_query:
                await update.callback_query.answer("Bot inbox only / শুধু বটের ইনবক্সে", show_alert=True)
            raise ApplicationHandlerStop


_last_error_alert = [0.0]


async def on_error(update, context: ContextTypes.DEFAULT_TYPE):
    """কোনো ফিচারে এরর হলে লগে রাখে এবং অ্যাডমিনকে জানায় (১০ মিনিটে একবার)।"""
    logging.error("Unhandled error", exc_info=context.error)
    if time.time() - _last_error_alert[0] > 600:
        _last_error_alert[0] = time.time()
        await safe_send(
            context, ADMIN_ID,
            f"⚠️ বটে একটা এরর হয়েছে: {type(context.error).__name__}\nবিস্তারিত সার্ভারের লগে দেখুন।")


async def setup_menu_commands(application):
    """চ্যাটবক্সের পাশের ☰ বাটনে কমান্ড লিস্ট দেখানোর জন্য।"""
    user_commands = [
        BotCommand("start", "বট শুরু করুন"),
        BotCommand("profile", "👤 আমার প্রোফাইল ও ইতিহাস"),
        BotCommand("leaderboard", "🏆 লিডারবোর্ড দেখুন"),
        BotCommand("language", "🌐 ভাষা বদলান / Language"),
        BotCommand("mypurchases", "🛍️ আমার কেনাকাটা"),
    ]
    admin_commands = [BotCommand(c, d) for _t, items in ADMIN_COMMAND_GROUPS for c, d in items]
    application.create_task(daily_report_loop(application))
    application.create_task(auto_tag_loop(application))
    if os.getenv("RENDER") and not MONGODB_URI:
        try:
            await application.bot.send_message(
                ADMIN_ID,
                "⚠️ MONGODB_URI সেট করা নেই! Render রিস্টার্ট বা আপডেটে সব ইউজারের "
                "ব্যালেন্স মুছে যাবে। এখনই MongoDB সেট করুন।",
            )
        except Exception:
            pass
    try:
        await application.bot.set_my_commands(user_commands, scope=BotCommandScopeDefault())
        await application.bot.set_my_commands(
            admin_commands, scope=BotCommandScopeChat(chat_id=ADMIN_ID)
        )
    except Exception as e:   # মেনু সেট না হলেও বট চালু থাকবে
        logging.error("Command menu setup failed: %s", e)


# ============ টেলিগ্রাম বিজনেস (Chat Automation) অটো-রিপ্লাই ============
# কেউ আপনার প্রাইভেট চ্যাটে মেসেজ দিলে (আপনি সম্প্রতি ওই চ্যাটে রিপ্লাই না দিয়ে থাকলে)
# শুধুমাত্র নিচের একটি মেসেজই যাবে। অন্য কোনো উত্তর যাবে না।
# দরকার: python-telegram-bot ২১.১ বা নতুন ভার্সন।
BUSY_AUTO_REPLY = (
    "আসসালামু আলাইকুম। ✨ ধন্যবাদ। 🤠 আমি এই মুহূর্তে ব্যস্ত আছি, ফ্রি হয়েই উত্তর দিচ্ছি। 😊⏳"
)
# একই চ্যাটে এই মেসেজ কতক্ষণ পর পর যাবে (সেকেন্ড); ঘন ঘন মেসেজ দিলেও স্প্যাম হবে না
BIZ_COOLDOWN = int(os.getenv("BIZ_COOLDOWN") or 600)
# আপনি নিজে ওই চ্যাটে রিপ্লাই দিলে এত সেকেন্ড বট চুপ থাকবে
BIZ_OWNER_ACTIVE_SECONDS = int(os.getenv("BIZ_OWNER_ACTIVE_SECONDS") or 900)

_biz_owner_cache = {}   # business_connection_id -> মালিকের user id
_biz_owner_last = {}    # chat_id -> আপনি সর্বশেষ কখন ওই চ্যাটে মেসেজ দিয়েছেন
_biz_last_reply = {}    # chat_id -> সর্বশেষ অটো-রিপ্লাইয়ের সময়
_biz_seen = {}          # (chat_id, message_id) -> একই মেসেজে দুবার রিপ্লাই ঠেকাতে


async def _biz_send(bot, chat_id, text, connection_id):
    """business_connection_id দিয়ে মেসেজ পাঠায় (পুরনো PTB তে api_kwargs দিয়ে চেষ্টা করে)।"""
    try:
        await bot.send_message(chat_id=chat_id, text=text, business_connection_id=connection_id)
    except TypeError:
        await bot.send_message(
            chat_id=chat_id, text=text, api_kwargs={"business_connection_id": connection_id}
        )


async def _biz_owner_id(bot, connection_id):
    """এই কানেকশনের মালিক (আপনি) কে — যাতে আপনার নিজের মেসেজে বট রিপ্লাই না দেয়।"""
    if connection_id in _biz_owner_cache:
        return _biz_owner_cache[connection_id]
    try:
        conn = await bot.get_business_connection(connection_id)
        _biz_owner_cache[connection_id] = conn.user.id
        return conn.user.id
    except Exception as e:
        logging.warning("Business connection lookup failed: %s", e)
        return None


def _biz_cleanup(now):
    if len(_biz_seen) > 2000:
        for k in [k for k, ts in _biz_seen.items() if now - ts > 3600]:
            _biz_seen.pop(k, None)
    if len(_biz_last_reply) > 2000:
        for k in [k for k, ts in _biz_last_reply.items() if now - ts > 86400]:
            _biz_last_reply.pop(k, None)


async def handle_business_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.business_message
    conn_id = getattr(msg, "business_connection_id", None)
    sender = msg.from_user
    chat_id = msg.chat.id
    now = time.time()

    if not conn_id or not sender:
        return

    # ১) আপনার নিজের মেসেজ: রিপ্লাই নয়, শুধু মনে রাখি আপনি কথা বলছেন
    owner_id = await _biz_owner_id(context.bot, conn_id)
    if sender.id == ADMIN_ID or (owner_id is not None and sender.id == owner_id):
        _biz_owner_last[chat_id] = now
        return

    # ২) বট বা ব্লক করা ইউজারকে রিপ্লাই নয়
    if sender.is_bot or sender.id in blocked_users:
        return

    # ৩) আপনি সম্প্রতি রিপ্লাই দিয়ে থাকলে চুপ
    if now - _biz_owner_last.get(chat_id, 0) < BIZ_OWNER_ACTIVE_SECONDS:
        return

    # ৪) একই মেসেজে দুবার রিপ্লাই ঠেকানো
    key = (chat_id, msg.message_id)
    if key in _biz_seen:
        return
    _biz_seen[key] = now
    _biz_cleanup(now)

    # ৫) স্প্যাম ঠেকাতে কুলডাউন
    if now - _biz_last_reply.get(chat_id, 0) < BIZ_COOLDOWN:
        return
    _biz_last_reply[chat_id] = now
    try:
        await _biz_send(context.bot, chat_id, BUSY_AUTO_REPLY, conn_id)
    except Exception as e:
        _biz_last_reply.pop(chat_id, None)
        logging.error("Business reply failed (chat %s): %s", chat_id, e)


async def business_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """সবার আগে (group=-5) চলে। শুধু বিজনেস আপডেট ধরে সামলায় এবং বাকি হ্যান্ডলার থামিয়ে দেয়;
    সাধারণ আপডেটে কিছুই করে না, তাই বটের বাকি সব ফিচার আগের মতোই চলে।"""
    bc = getattr(update, "business_connection", None)
    if bc is not None:
        try:
            _biz_owner_cache[bc.id] = bc.user.id
        except Exception as e:
            logging.warning("Business connection update error: %s", e)
        raise ApplicationHandlerStop

    if getattr(update, "business_message", None) is not None:
        try:
            await handle_business_message(update, context)
        except ApplicationHandlerStop:
            raise
        except Exception as e:
            logging.error("Business message error: %s", e)
        raise ApplicationHandlerStop

    if (
        getattr(update, "edited_business_message", None) is not None
        or getattr(update, "deleted_business_messages", None) is not None
    ):
        raise ApplicationHandlerStop


# ============ মেইন ============
# ============ 💸 উইথড্র তালিকা + 🧑‍💻 কাজের ইতিহাস (অ্যাডমিন প্যানেল) ============
WD_FILTERS = {
    "p": "⏳ অপেক্ষায়",
    "d": "✅ পেমেন্ট হয়েছে",
    "x": "❌ বাতিল",
    "a": "📋 সব",
}
WD_FILTER_STATUS = {
    "p": ("pending",),
    "d": ("paid",),
    "x": ("cancelled",),
    "a": ("pending", "paid", "cancelled"),
}
WD_ST_ICON = {"pending": "⏳", "paid": "✅", "cancelled": "❌"}
WD_PAGE_SIZE = 6
WORK_PAGE_LIMIT = 3300
WORK_SPECS = (("today", "📅 আজ"), ("yest", "গতকাল"), ("7", "৭ দিন"), ("all", "সব"))


# ---- উইথড্র রেকর্ড ----
def wd_record(user, ud, amt, mid, dup=None):
    """ইউজার উইথড্র রিকোয়েস্ট দিলে স্থায়ী তালিকায় তোলে।"""
    n = bd_now()
    nid = max((e["id"] for e in withdraw_log), default=0) + 1
    withdraw_log.append({
        "id": nid,
        "t": n.isoformat(timespec="seconds"),
        "u": user.id,
        "n": getattr(user, "full_name", None) or getattr(user, "first_name", None) or "",
        "un": getattr(user, "username", None) or "",
        "m": ud.get("withdraw_method", ""),
        "a": float(amt),
        "info": str(ud.get("withdraw_info") or ""),
        "st": "pending",
        "mid": mid,
        **({"dup": list(dup)} if dup else {}),
    })
    if len(withdraw_log) > 3000:
        del withdraw_log[: len(withdraw_log) - 3000]
    save_json_file(WITHDRAW_FILE, withdraw_log)
    return nid


def wd_lookup(uid, amt, mid=None):
    """অ্যাডমিন মেসেজের আইডি দিয়ে রেকর্ড খোঁজে; পুরনো রিকোয়েস্টে না পেলে একই ইউজার+টাকার অপেক্ষমাণটা।"""
    if mid is not None:
        for e in withdraw_log:
            if e.get("mid") == mid:
                return e
    for e in withdraw_log:
        if e["u"] == uid and abs(float(e["a"]) - float(amt)) < 0.01 and e["st"] == "pending":
            return e
    return None


def wd_set_status(entry, status):
    if entry is None:
        return
    entry["st"] = status
    entry["pt"] = bd_now().isoformat(timespec="seconds")
    save_json_file(WITHDRAW_FILE, withdraw_log)


def wd_when(e):
    t = e.get("t", "")
    return f"{t[5:10]} {t[11:16]}"


def adm_wd_text(flt, page):
    sts = WD_FILTER_STATUS.get(flt, WD_FILTER_STATUS["p"])
    items = [e for e in withdraw_log if e["st"] in sts]
    items.sort(key=lambda e: e["id"], reverse=(flt != "p"))  # অপেক্ষমাণ: পুরনোটা আগে
    pages = max(1, (len(items) + WD_PAGE_SIZE - 1) // WD_PAGE_SIZE)
    page = max(0, min(page, pages - 1))
    chunk = items[page * WD_PAGE_SIZE:(page + 1) * WD_PAGE_SIZE]

    pend = [e for e in withdraw_log if e["st"] == "pending"]
    pend_sum = sum(float(e["a"]) for e in pend)
    paid = [e for e in withdraw_log if e["st"] == "paid"]
    today = bd_now().strftime("%Y-%m-%d")
    paid_today = sum(float(e["a"]) for e in paid if e.get("pt", "")[:10] == today)
    out = [
        f"💸 <b>উইথড্র রিকোয়েস্ট — {WD_FILTERS[flt]}</b>",
        f"⏳ অপেক্ষায়: <b>{len(pend)}</b> টি (মোট <b>{adm_num(pend_sum)}</b> টাকা)",
        f"✅ আজ পেমেন্ট দেওয়া: <b>{adm_num(paid_today)}</b> টাকা",
        "━━━━━━━━━━━━━━━━━━",
    ]
    if not chunk:
        out.append("\n📭 এই তালিকায় কিছু নেই।")
    for e in chunk:
        who = esc(e.get("n") or "অজানা") + (f" (@{esc(e['un'])})" if e.get("un") else "")
        out.append(
            f"\n<b>#{e['id']}</b> {WD_ST_ICON.get(e['st'], '')} <b>{adm_num(e['a'])} টাকা</b> — {esc(e.get('m', ''))}\n"
            f"👤 {who} <code>{e['u']}</code> {tag_badges(e['u'])}\n"
            f"📱 <code>{esc(e.get('info', ''))}</code>"
            + (" ⚠️ ডুপ্লিকেট নম্বর" if e.get("dup") else "") + "\n"
            f"🕒 {wd_when(e)}"
        )
    if pages > 1:
        out.append(f"\n📄 পৃষ্ঠা {page + 1}/{pages}")
    return "\n".join(out), chunk, page, pages


def adm_wd_markup(flt, chunk, page, pages):
    rows = []
    for e in chunk:
        if e["st"] == "pending":
            rows.append([
                ibtn(f"✅ #{e['id']} পেমেন্ট হয়েছে", f"adm:wp:{e['id']}:{flt}", GREEN),
                ibtn(f"❌ #{e['id']} বাতিল", f"adm:wc:{e['id']}:{flt}", RED),
            ])
    rows.append([
        ibtn(label, f"adm:wl:{k}:0", BLUE if k == flt else None)
        for k, label in WD_FILTERS.items()
    ])
    if pages > 1:
        nav = []
        if page > 0:
            nav.append(ibtn("◀️ আগে", f"adm:wl:{flt}:{page - 1}"))
        if page < pages - 1:
            nav.append(ibtn("পরে ▶️", f"adm:wl:{flt}:{page + 1}"))
        rows.append(nav)
    rows.append([ibtn("🏠 মেইন মেনু", "adm:home")])
    return InlineKeyboardMarkup(rows)


async def adm_wd_apply(context, entry, paid):
    """প্যানেল থেকে পেমেন্ট হয়েছে / বাতিল — আগের বাটনের হুবহু হিসাব।"""
    tid, amt = entry["u"], float(entry["a"])
    st = get_user_stats(tid)
    st["wd_pending"] = max(0.0, float(st.get("wd_pending", 0)) - amt)
    if paid:
        st["total_withdrawn"] = float(st.get("total_withdrawn", 0)) + amt
        save_user_stats()
        await safe_send(context, tid, tr(get_lang(tid), "wd_paid", amt=format_amount(amt)))
    else:
        st["balance"] = float(st.get("balance", 0)) + amt
        save_user_stats()
        await safe_send(context, tid, tr(get_lang(tid), "wd_rejected", amt=format_amount(amt)))
    wd_set_status(entry, "paid" if paid else "cancelled")
    mid = entry.get("mid")
    if mid:
        # আগের মেসেজের বাটন সরিয়ে দিই, যাতে দ্বিতীয়বার চাপা না যায়
        _wd_done.add((ADMIN_ID, mid))
        try:
            await context.bot.edit_message_reply_markup(
                chat_id=ADMIN_ID, message_id=mid, reply_markup=None
            )
        except Exception:
            pass


# ---- কাজের ইতিহাস ----
def adm_entry_label(e):
    i = e.get("i") or ""
    if e["k"] == "fb":
        f = (e.get("f") or "").strip()
        if f:
            return f + (f" · UID {i}" if i else "")
        return f"UID {i}" if i else "অজানা"
    return i or "অজানা"


def adm_entry_line(e, multi):
    when = (e["d"][5:] + " " if multi else "") + e["t"][11:16]
    return (
        f"{KIND_ICON[e['k']]} <code>{esc(adm_entry_label(e))}</code> "
        f"{STATUS_ICON.get(e['s'], '')} {when}"
    )


def adm_work_pages(spec):
    r = report_range(spec)
    if r is None:
        r = report_range("today")
    a, b, label = r
    entries = report_entries(a, b)
    multi = a != b
    by_user = {}
    for e in entries:
        by_user.setdefault(e["u"], []).append(e)
    tot = {k: sum(1 for e in entries if e["k"] == k) for k in KIND_ICON}
    cnt_s = {s: sum(1 for e in entries if e["s"] == s) for s in STATUS_ICON}
    head = (
        f"🧑‍💻 <b>কাজের তালিকা: {label}</b>\n━━━━━━━━━━━━━━━━━━\n"
        f"👥 কাজ করেছে: <b>{len(by_user)}</b> জন\n"
        f"📧 জিমেইল: <b>{tot['gmail']}</b>  📘 ফেসবুক: <b>{tot['fb']}</b>  📷 ইনস্টাগ্রাম: <b>{tot['ig']}</b>\n"
        f"🧮 মোট অ্যাকাউন্ট: <b>{len(entries)}</b> টি\n"
        f"⏳ {cnt_s['pending']}  ✅ {cnt_s['ok']}  ❌ {cnt_s['bad']}  ⚠️ {cnt_s['late']}\n"
        "━━━━━━━━━━━━━━━━━━"
    )
    legend = "\n\n⏳ অপেক্ষায়  ✅ সম্পূর্ণ  ❌ রিজেক্ট  ⚠️ পরে নষ্ট"
    if not entries:
        return [head + "\n\n📭 এই সময়ে কেউ কোনো অ্যাকাউন্ট জমা দেয়নি।"]

    blocks = []
    for uid, es in sorted(by_user.items(), key=lambda kv: -len(kv[1])):
        es = sorted(es, key=lambda e: e["t"])
        cnt = {k: sum(1 for e in es if e["k"] == k) for k in KIND_ICON}
        parts = " ".join(f"{KIND_ICON[k]}{cnt[k]}" for k in KIND_ICON if cnt[k])
        title = (
            f"👤 <b>{_user_title(es[-1])}</b> <code>{uid}</code>\n"
            f"    মোট <b>{len(es)}</b> টি → {parts}"
        )
        cur, size = [title], len(title)
        for e in es:
            line = "    " + adm_entry_line(e, multi)
            if size + len(line) > WORK_PAGE_LIMIT - 200:
                blocks.append("\n".join(cur))
                cur = [f"👤 <b>{_user_title(es[-1])}</b> (চলমান)"]
                size = len(cur[0])
            cur.append(line)
            size += len(line) + 1
        blocks.append("\n".join(cur))

    pages, cur = [], head
    for blk in blocks:
        if len(cur) + len(blk) + 2 > WORK_PAGE_LIMIT:
            pages.append(cur)
            cur = ""
        cur += ("\n\n" if cur else "") + blk
    pages.append(cur)
    pages[-1] += legend
    return pages


def adm_work_markup(spec, page, pages):
    rows = [[
        ibtn(label, f"adm:wh:{k}:0", BLUE if k == spec else None) for k, label in WORK_SPECS
    ]]
    if pages > 1:
        nav = []
        if page > 0:
            nav.append(ibtn("◀️ আগে", f"adm:wh:{spec}:{page - 1}"))
        nav.append(ibtn(f"📄 {page + 1}/{pages}", f"adm:wh:{spec}:{page}"))
        if page < pages - 1:
            nav.append(ibtn("পরে ▶️", f"adm:wh:{spec}:{page + 1}"))
        rows.append(nav)
    rows.append([ibtn("🏠 মেইন মেনু", "adm:home")])
    return InlineKeyboardMarkup(rows)


def adm_user_history_text(tid):
    es = [e for e in activity_log if e["u"] == tid]
    st = user_data_db.get(str(tid), {})
    name = esc(st.get("name") or (es[-1]["n"] if es else "") or "অজানা")
    today = bd_now().strftime("%Y-%m-%d")
    td = [e for e in es if e["d"] == today]

    def summ(lst):
        c = {k: sum(1 for e in lst if e["k"] == k) for k in KIND_ICON}
        return " ".join(f"{KIND_ICON[k]}{c[k]}" for k in KIND_ICON) + f" = <b>{len(lst)}</b> টি"

    out = [
        f"📋 <b>{name}</b> <code>{tid}</code> — কাজের ইতিহাস",
        f"📅 আজ: {summ(td)}",
        f"🗂️ সব সময়: {summ(es)}",
        "━━━━━━━━━━━━━━━━━━",
    ]
    if not es:
        out.append("\n📭 এখনও কোনো অ্যাকাউন্ট জমা দেয়নি।")
        return "\n".join(out)
    size = sum(len(x) for x in out)
    last_day = None
    shown = 0
    for e in sorted(es, key=lambda e: e["t"], reverse=True):
        piece = ""
        if e["d"] != last_day:
            piece += f"\n📅 <b>{e['d'][8:10]}-{e['d'][5:7]}-{e['d'][:4]}</b>\n"
            last_day = e["d"]
        piece += "  " + adm_entry_line(e, False) + "\n"
        if size + len(piece) > 3500:
            out.append(f"\n… আরও {len(es) - shown} টি (পুরনো)")
            break
        out.append(piece.rstrip("\n"))
        size += len(piece)
        shown += 1
    out.append("\n⏳ অপেক্ষায়  ✅ সম্পূর্ণ  ❌ রিজেক্ট  ⚠️ পরে নষ্ট")
    return "\n".join(out)


# ============ 🛡️ ফ্রড/ডুপ্লিকেট শনাক্তকরণ ============
# ১) একই ফেসবুক UID আবার জমা দিলে সঙ্গে সঙ্গে আটকে দেয় (সেটিং: dup_guard)
# ২) একই জিমেইল/ইনস্টাগ্রাম আবার জমা পড়লে অ্যাডমিনের মেসেজে ⚠️ সতর্কতা + বাল্ক অনুমোদনে বাদ
# ৩) একই উইথড্র নম্বর/তথ্য একাধিক ইউজার আইডি দিয়ে এলে অ্যাডমিনের মেসেজে ⚠️ সতর্কতা
DUP_STATUSES = ("pending", "ok", "late")   # রিজেক্ট হওয়া জমা ডুপ্লিকেট ধরা হয় না, ইউজার আবার চেষ্টা করতে পারবে
DUP_FB_MSG = {
    "bn": "⚠️ এই UID আগেই জমা দেওয়া হয়েছে, তাই আবার জমা নেওয়া যাবে না। 🚫\n\n✅ আপনার নিজের তৈরি করা অ্যাকাউন্টের সঠিক UID দিন।",
    "en": "⚠️ This UID has already been submitted, so it can't be submitted again. 🚫\n\n✅ Please enter the correct UID of the account you created.",
    "ar": "⚠️ تم إرسال هذا المعرف (UID) من قبل، لذلك لا يمكن إرساله مرة أخرى. 🚫\n\n✅ يرجى إدخال UID الصحيح للحساب الذي أنشأته.",
    "hi": "⚠️ यह UID पहले ही जमा हो चुका है, इसलिए दोबारा जमा नहीं हो सकता। 🚫\n\n✅ कृपया अपने बनाए अकाउंट का सही UID दें।",
}
_dup_alerted = set()


def _ident_key(kind, ident):
    s = str(ident or "").strip().lower()
    if kind in ("ig", "tt"):
        s = s.lstrip("@")
    return s


def find_dup_submissions(kind, ident):
    """একই পরিচয় (জিমেইল/UID/ইউজারনেম) আগে জমা পড়ে থাকলে সেই রেকর্ডগুলো। রিজেক্ট হওয়াগুলো ধরা হয় না।"""
    key = _ident_key(kind, ident)
    if not key:
        return []
    return [
        e for e in activity_log
        if e.get("k") == kind and e.get("s") in DUP_STATUSES and _ident_key(kind, e.get("i")) == key
    ]


def dup_warning_text(kind, dups):
    lines = [f"⚠️ <b>ডুপ্লিকেট সন্দেহ!</b> এই {KIND_NAME.get(kind, '')} আগে {len(dups)} বার জমা হয়েছে:"]
    for e in dups[-2:]:
        lines.append(
            f"• <code>{e['u']}</code> {esc((e.get('n') or '')[:20])} {STATUS_ICON.get(e.get('s'), '')} {e.get('d', '')}"
        )
    return "\n".join(lines)


def norm_wd_info(info):
    """উইথড্র নম্বর তুলনার জন্য এক রূপে আনে: শুধু সংখ্যা হলে শেষ ১০ অঙ্ক (+88, ০১৭.. সব এক), নইলে ছোট হাতের অক্ষর-সংখ্যা।"""
    s = str(info or "").translate(BN_DIGITS)
    compact = re.sub(r"[\s+\-()]", "", s)
    if compact.isdigit():
        return compact[-10:] if len(compact) >= 10 else compact
    return re.sub(r"[^a-z0-9]", "", s.lower())


def wd_dup_users(uid, info):
    """এই নম্বর/তথ্য আগে অন্য কোন কোন ইউজার আইডি দিয়ে উইথড্রে দেওয়া হয়েছে।"""
    key = norm_wd_info(info)
    if len(key) < 5:
        return []
    return sorted({e["u"] for e in withdraw_log if e["u"] != uid and norm_wd_info(e.get("info")) == key})


def fraud_groups():
    """(একাধিক ইউজারের উইথড্র নম্বর, একাধিকবার জমা পড়া অ্যাকাউন্ট) — দুটোই বড় গ্রুপ আগে।"""
    wd = {}
    for e in withdraw_log:
        key = norm_wd_info(e.get("info"))
        if len(key) < 5:
            continue
        g = wd.setdefault(key, {"info": e.get("info", ""), "users": {}})
        g["users"][e["u"]] = e.get("n") or ""
    wd_groups = sorted((g for g in wd.values() if len(g["users"]) >= 2), key=lambda g: -len(g["users"]))

    sub = {}
    for e in activity_log:
        if e.get("s") in DUP_STATUSES and _ident_key(e["k"], e.get("i")):
            sub.setdefault((e["k"], _ident_key(e["k"], e["i"])), []).append(e)
    sub_groups = sorted(
        ((k, v) for k, v in sub.items() if len(v) >= 2), key=lambda kv: -len(kv[1])
    )
    return wd_groups, sub_groups


def fraud_panel():
    wd_groups, sub_groups = fraud_groups()
    guard = bool(sget("dup_guard"))
    out = [
        "🛡️ <b>ফ্রড / ডুপ্লিকেট চেক</b>",
        f"🔒 ফেসবুক UID ডুপ্লিকেট আটকানো: <b>{'চালু ✅' if guard else 'বন্ধ ❌'}</b>",
        "━━━━━━━━━━━━━━━━━━",
        f"💸 একাধিক ইউজারের একই উইথড্র নম্বর: <b>{len(wd_groups)}</b> টি",
    ]
    rows = []
    seen_users = []
    for g in wd_groups[:6]:
        ids = list(g["users"].keys())
        out.append(f"📱 <code>{esc(g['info'])}</code> — {len(ids)} জন: " + ", ".join(f"<code>{i}</code>" for i in ids[:5]))
        for i in ids[:5]:
            if i not in seen_users:
                seen_users.append(i)
    if len(wd_groups) > 6:
        out.append(f"… আরও {len(wd_groups) - 6} টি")
    out.append(f"\n🔁 একাধিকবার জমা পড়া অ্যাকাউন্ট: <b>{len(sub_groups)}</b> টি")
    for (kind, key), es in sub_groups[:6]:
        users = []
        for e in es:
            if e["u"] not in users:
                users.append(e["u"])
        out.append(
            f"{KIND_ICON.get(kind, '')} <code>{esc(key)}</code> — {len(es)} বার, ইউজার: "
            + ", ".join(f"<code>{u}</code>" for u in users[:4])
        )
        for u in users[:4]:
            if u not in seen_users:
                seen_users.append(u)
    if len(sub_groups) > 6:
        out.append(f"… আরও {len(sub_groups) - 6} টি")
    if not wd_groups and not sub_groups:
        out.append("\n✅ এখন কোনো সন্দেহজনক ডুপ্লিকেট নেই।")
    else:
        out.append("\n👇 ইউজার কার্ড খুলে ব্যালেন্স/ইতিহাস দেখে ব্লক করুন:")
    for i in range(0, min(len(seen_users), 8), 2):
        rows.append([ibtn(f"👤 {u}", f"adm:u:{u}", BLUE) for u in seen_users[i:i + 2]])
    rows.append([ibtn(f"🔒 UID আটকানো: {'চালু ✅' if guard else 'বন্ধ ❌'}", "adm:frt")])
    rows.append([ibtn("🔄 রিফ্রেশ", "adm:fr"), ibtn("🏠 মেইন মেনু", "adm:home")])
    return "\n".join(out), InlineKeyboardMarkup(rows)


async def fraud_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/fraud — সন্দেহজনক ডুপ্লিকেট তালিকা।"""
    if update.effective_user.id != ADMIN_ID:
        return
    text, markup = fraud_panel()
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=markup)


# ============ 📥 বাল্ক রিভিউ (একসাথে অনেক কাজ অনুমোদন/রিজেক্ট) ============
BULK_KINDS = ("gmail", "fb", "ig", "tt")
_bulk_lock = asyncio.Lock()
BULK_PAGE = 6


def log_resolve_oldest(uid, amt):
    """/add কমান্ড বা প্যানেল থেকে টাকা দিলে ওই ইউজারের সবচেয়ে পুরনো অপেক্ষমাণ জমাকে ✅ ধরে নেয়,
    যাতে বাল্ক রিভিউ একই কাজের টাকা দ্বিতীয়বার না দেয়।"""
    for e in activity_log:
        if e.get("u") == uid and e.get("s") == "pending":
            e["s"] = "ok"
            e["rd"] = bd_now().strftime("%Y-%m-%d")
            e["pr"] = float(amt)
            e["sp"] = float(sget(SELL_PRICE_KEY.get(e.get("k"), "sell_gmail_price")) or 0)   # বিক্রির দাম (আয়)
            save_json_file(ACTIVITY_FILE, activity_log)
            return e
    return None


def bulk_candidates(kind=None, uid=None, safe_only=False):
    """অপেক্ষমাণ জমার তালিকা (পুরনোটা আগে)। নিরাপত্তা: ইউজারের st['pending'] সংখ্যার বেশি রেকর্ড ধরা হয় না,
    তাই আগেই অন্যভাবে নিষ্পত্তি হয়ে যাওয়া কাজ ভুলে আবার টাকা পাবে না।"""
    avail = {}
    out = []
    for e in activity_log:
        if e.get("s") != "pending" or e.get("k") not in BULK_KINDS:
            continue
        u = e["u"]
        if u not in avail:
            avail[u] = int((user_data_db.get(str(u)) or {}).get("pending", 0) or 0)
        if avail[u] <= 0:
            continue
        avail[u] -= 1
        if kind and e["k"] != kind:
            continue
        if uid is not None and u != uid:
            continue
        if safe_only and e.get("x"):
            continue
        out.append(e)
    return out


def bulk_scope(scope, approve):
    kind = scope if scope in BULK_KINDS else None
    uid = int(scope[1:]) if scope.startswith("u") and scope[1:].isdigit() else None
    es = bulk_candidates(kind=kind, uid=uid, safe_only=approve)
    if approve:
        es = [e for e in es if e["u"] not in blocked_users]
    return es


def bulk_price(e):
    if e.get("cp") is not None:      # /review থেকে অন্য অ্যামাউন্ট দিলে
        return float(e["cp"])
    return float(sget(TASK_PRICE_KEY[e["k"]]))


# ============ 🆔 UID লিস্ট দিয়ে ফেসবুক কাজ সম্পূর্ণ / রিজেক্ট ============
def uid_parse(text):
    """প্রতি লাইনের প্রথম UID নেয়; লাইনে শুধু সংখ্যা থাকলে সবগুলো। return: (UID তালিকা, পড়া যায়নি এমন লাইন)"""
    uids, unread, extra = [], 0, 0
    for line in (text or "").translate(BN_DIGITS).splitlines():
        line = line.strip()
        if not line:
            continue
        found = re.findall(r"(?<![0-9])[0-9]{10,20}(?![0-9])", line)
        if not found:
            unread += 1
            continue
        if re.fullmatch(r"[0-9\s,;]+", line):
            uids += found
        else:
            uids.append(found[0])
            extra += any(x != found[0] and 14 <= len(x) <= 16 for x in found[1:])
    return list(dict.fromkeys(uids)), unread, extra


def uid_match(uids, approve):
    """অপেক্ষমাণ ফেসবুক জমার সাথে হুবহু মেলায়। সন্দেহ থাকলে বাদ। return: (মিলেছে, {কারণ: [UID]})"""
    pending = {}
    for e in activity_log:
        if e.get("s") == "pending" and e.get("k") == "fb":
            pending.setdefault(e.get("i"), []).append(e)
    usable = {id(e) for e in bulk_candidates(kind="fb")}
    ok, skip = [], {}
    for u in uids:
        es = pending.get(u, [])
        if not es:
            why = "রিভিউতে নেই (ভুল UID বা আগেই নিষ্পত্তি)"
        elif len(es) > 1:
            why = "একই UID একাধিকবার জমা, নিজে দেখুন"
        elif id(es[0]) not in usable:
            why = "ইউজারের পেন্ডিং হিসাব মিলছে না"
        elif approve and es[0].get("x"):
            why = "সন্দেহজনক (ডুপ্লিকেট), নিজে দেখুন"
        elif approve and es[0]["u"] in blocked_users:
            why = "ব্লক করা ইউজার"
        else:
            ok.append(es[0])
            continue
        skip.setdefault(why, []).append(u)
    return ok, skip


def uid_preview(context, st):
    """যাচাইয়ের ফল দেখায়। এখানে কিছুই বদলায় না; কনফার্ম করলে তবেই হয়।"""
    approve = st["approve"]
    ok, skip = uid_match(st["uids"], approve)
    token = str(time.time_ns())
    context.bot_data["uid_job"] = {
        "token": token, "approve": approve, "uids": [e["i"] for e in ok], "ts": time.time(),
        "keys": {(e["u"], e["t"], e["i"]) for e in ok},
        "money": sum(bulk_price(e) for e in ok),
    }
    out = [
        f"🔎 <b>যাচাই: {'✅ সম্পূর্ণ' if approve else '❌ রিজেক্ট'} লিস্ট</b>",
        f"📋 মোট আলাদা UID: {len(st['uids'])}",
        f"✔️ মিলেছে: <b>{len(ok)}</b> টি ({len({e['u'] for e in ok})} জন ইউজার)",
    ]
    if approve:
        out.append(f"💰 মোট যোগ হবে: <b>{adm_num(sum(bulk_price(e) for e in ok))}</b> টাকা")
    if st.get("unread"):
        out.append(f"⚠️ UID পাওয়া যায়নি এমন লাইন: {st['unread']}")
    if st.get("extra"):
        out.append(f"⚠️ {st['extra']} টি লাইনে একাধিক UID ছিল, শুধু প্রথমটা নেওয়া হয়েছে")
    for why, lst in skip.items():
        out.append(f"\n⏭️ <b>{why}</b>: {len(lst)} টি")
        out += [f"<code>{u}</code>" for u in lst[:8]]
        if len(lst) > 8:
            out.append(f"… আরও {len(lst) - 8} টি")
    out.append("\nআরও UID থাকলে পাঠান, আগেরগুলোর সাথে যোগ হবে।")
    rows = []
    if ok:
        rows.append([ibtn(f"✅ হ্যাঁ, {len(ok)} টি {'সম্পূর্ণ' if approve else 'রিজেক্ট'} করুন",
                          f"adm:rvlg:{token}", GREEN if approve else RED)])
    rows.append([ibtn("↩️ বাতিল", "adm:rv")])
    return "\n".join(out), InlineKeyboardMarkup(rows)


async def uid_input(msg, context, st):
    if msg.document is not None:
        if not (msg.document.file_name or "").lower().endswith((".txt", ".csv")):
            await msg.reply_text("⚠️ শুধু .txt বা .csv ফাইল দিন।", reply_markup=adm_cancel_markup())
            return
        text = await read_doc_text(msg.document)
        if text is None:
            await msg.reply_text("❌ ফাইল পড়া যায়নি। ১ MB-এর ছোট .txt ফাইল পাঠান।")
            return
    else:
        text = msg.text or ""
    uids, unread, extra = uid_parse(text)
    if not uids:
        await msg.reply_text("⚠️ কোনো UID পাওয়া যায়নি। প্রতি লাইনে একটা UID দিন।", reply_markup=adm_cancel_markup())
        return
    st["uids"] = list(dict.fromkeys(st.get("uids", []) + uids))
    st["unread"] = st.get("unread", 0) + unread
    st["extra"] = st.get("extra", 0) + extra
    st["ts"] = time.time()
    view, markup = uid_preview(context, st)
    await msg.reply_text(view, parse_mode="HTML", reply_markup=markup)


async def uid_job_run(application, chat_id, job):
    class _Ctx:
        bot = application.bot
    try:
        async with _bulk_lock:
            # কনফার্মের মুহূর্তে আবার যাচাই, আর প্রিভিউতে দেখানো জমার বাইরে কিছু ধরা হয় না
            ok, _ = uid_match(job["uids"], job["approve"])
            es = [e for e in ok if (e["u"], e["t"], e["i"]) in job["keys"]]
            if job["approve"] and sum(bulk_price(e) for e in es) > job["money"]:
                raise ValueError("প্রিভিউর পরে দাম বেড়েছে, লিস্ট আবার দিন")
            done, skipped, money = await bulk_apply(_Ctx, es, job["approve"])
        skipped += len(job["uids"]) - len(es)
        text = f"{'✅ সম্পূর্ণ' if job['approve'] else '❌ রিজেক্ট'} হয়েছে: {done} টি"
        if job["approve"]:
            text += f"\n💰 মোট যোগ হয়েছে: {adm_num(money)} টাকা"
        if skipped:
            text += f"\n⏭️ বাদ: {skipped} টি"
    except Exception as ex:
        logging.error("UID job failed: %s", ex)
        text = f"❌ কাজ মাঝপথে থেমে গেছে: {ex}\nএকই লিস্ট আবার দিন, যেগুলো হয়ে গেছে সেগুলো দ্বিতীয়বার হবে না।"
    await application.bot.send_message(
        chat_id, text, reply_markup=InlineKeyboardMarkup([[ibtn("📥 বাল্ক মেনু", "adm:rv")]])
    )


def bulk_overview():
    allp = bulk_candidates()
    by = {k: [e for e in allp if e["k"] == k] for k in BULK_KINDS}
    flagged = [e for e in allp if e.get("x")]
    out = [
        "📥 <b>বাল্ক রিভিউ</b>",
        f"⏳ অপেক্ষায় থাকা জমা: <b>{len(allp)}</b> টি ({len({e['u'] for e in allp})} জন ইউজার)",
        "━━━━━━━━━━━━━━━━━━",
    ]
    rows = []
    for k in BULK_KINDS:
        es = by[k]
        fl = sum(1 for e in es if e.get("x"))
        out.append(f"{KIND_ICON[k]} {KIND_NAME[k]}: <b>{len(es)}</b> টি" + (f"  (⚠️ সন্দেহজনক {fl})" if fl else ""))
        if es:
            safe = sum(1 for e in es if not e.get("x") and e["u"] not in blocked_users)
            rows.append([
                ibtn(f"✅ {KIND_NAME[k]} {safe} টি অনুমোদন", f"adm:rvc:a:{k}", GREEN),
                ibtn(f"❌ {len(es)} টি রিজেক্ট", f"adm:rvc:x:{k}", RED),
            ])
    if len([k for k in BULK_KINDS if by[k]]) > 1:
        rows.append([
            ibtn("✅ সব ধরনের অনুমোদন", "adm:rvc:a:all", GREEN),
            ibtn("❌ সব রিজেক্ট", "adm:rvc:x:all", RED),
        ])
    if not allp:
        out.append("\n📭 এখন কোনো অপেক্ষমাণ জমা নেই।")
    else:
        out.append("\n✅ অনুমোদনে ⚠️ সন্দেহজনক ও ব্লক করা ইউজারের জমা বাদ থাকে।")
        rows.append([ibtn("👤 ইউজার অনুযায়ী", "adm:rvu:0", BLUE)])
    if flagged:
        rows.append([ibtn(f"⚠️ সন্দেহজনক দেখুন ({len(flagged)})", "adm:rvf", RED)])
    rows.append([ibtn("🆔 UID লিস্টে ✅ সম্পূর্ণ", "adm:rvl:a", GREEN),
                 ibtn("🆔 UID লিস্টে ❌ রিজেক্ট", "adm:rvl:x", RED)])
    rows.append([ibtn("🔄 রিফ্রেশ", "adm:rv"), ibtn("🏠 মেইন মেনু", "adm:home")])
    return "\n".join(out), InlineKeyboardMarkup(rows)


def bulk_users_page(page):
    groups = {}
    for e in bulk_candidates():
        groups.setdefault(e["u"], []).append(e)
    items = sorted(groups.items(), key=lambda kv: -len(kv[1]))
    pages = max(1, (len(items) + BULK_PAGE - 1) // BULK_PAGE)
    page = max(0, min(page, pages - 1))
    chunk = items[page * BULK_PAGE:(page + 1) * BULK_PAGE]
    out = [f"👤 <b>ইউজার অনুযায়ী অপেক্ষমাণ জমা</b> ({len(items)} জন)", ""]
    rows = []
    for uid, es in chunk:
        nm = esc((es[-1].get("n") or "অজানা")[:18])
        parts = " ".join(f"{KIND_ICON[k]}{sum(1 for e in es if e['k'] == k)}" for k in BULK_KINDS if any(e["k"] == k for e in es))
        flag = " ⚠️" if any(e.get("x") for e in es) else ""
        out.append(f"• {nm} <code>{uid}</code> — {parts}{flag}")
        rows.append([
            ibtn(f"✅ {uid}", f"adm:rvc:a:u{uid}", GREEN),
            ibtn(f"❌ {uid}", f"adm:rvc:x:u{uid}", RED),
            ibtn("👤", f"adm:u:{uid}", BLUE),
        ])
    if not chunk:
        out.append("📭 কিছু নেই।")
    nav = []
    if page > 0:
        nav.append(ibtn("◀️ আগে", f"adm:rvu:{page - 1}"))
    if page < pages - 1:
        nav.append(ibtn("পরে ▶️", f"adm:rvu:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([ibtn("⬅️ বাল্ক মেনু", "adm:rv"), ibtn("🏠 মেইন মেনু", "adm:home")])
    return "\n".join(out), InlineKeyboardMarkup(rows)


def bulk_flagged_text():
    fl = [e for e in bulk_candidates() if e.get("x")]
    out = [f"⚠️ <b>সন্দেহজনক অপেক্ষমাণ জমা</b> ({len(fl)} টি)", "এগুলো বাল্ক অনুমোদনে বাদ থাকে। মূল মেসেজের বাটন থেকে আলাদাভাবে দেখে সিদ্ধান্ত নিন।", ""]
    rows = []
    for e in fl[:15]:
        out.append(f"{KIND_ICON[e['k']]} <code>{esc(e['i'] or 'অজানা')}</code> — <code>{e['u']}</code> {esc((e.get('n') or '')[:16])}")
    users = []
    for e in fl:
        if e["u"] not in users:
            users.append(e["u"])
    for i in range(0, min(len(users), 6), 2):
        rows.append([ibtn(f"👤 {u}", f"adm:u:{u}", BLUE) for u in users[i:i + 2]])
    if len(fl) > 15:
        out.append(f"… আরও {len(fl) - 15} টি")
    rows.append([ibtn("⬅️ বাল্ক মেনু", "adm:rv"), ibtn("🏠 মেইন মেনু", "adm:home")])
    return "\n".join(out), InlineKeyboardMarkup(rows)


def bulk_confirm(mode, scope):
    approve = mode == "a"
    es = bulk_scope(scope, approve)
    label = {"all": "সব ধরনের"}.get(scope) or (KIND_NAME[scope] if scope in BULK_KINDS else f"ইউজার {scope[1:]} এর")
    if not es:
        return "📭 এই তালিকায় এখন কিছু নেই।", InlineKeyboardMarkup([[ibtn("⬅️ বাল্ক মেনু", "adm:rv")]])
    if approve:
        money = sum(bulk_price(e) for e in es)
        skipped = len([e for e in bulk_candidates(
            kind=scope if scope in BULK_KINDS else None,
            uid=int(scope[1:]) if scope.startswith("u") and scope[1:].isdigit() else None,
        )]) - len(es)
        text = (
            f"✅ <b>{label} {len(es)} টি জমা অনুমোদন করবেন?</b>\n\n"
            f"💰 ইউজারদের ব্যালেন্সে মোট <b>+{adm_num(money)}</b> টাকা যোগ হবে\n"
            f"🔔 প্রতিটি ইউজারকে এপ্রুভ মেসেজ যাবে"
            + (f"\n⚠️ {skipped} টি (সন্দেহজনক/ব্লক) বাদ থাকবে" if skipped > 0 else "")
        )
    else:
        text = (
            f"❌ <b>{label} {len(es)} টি জমা রিজেক্ট করবেন?</b>\n\n"
            "🔔 প্রতিটি ইউজারকে \"অ্যাকাউন্ট নষ্ট\" মেসেজ যাবে। কোনো টাকা যোগ হবে না।"
        )
    return text, InlineKeyboardMarkup([[
        ibtn("✅ হ্যাঁ, করুন", f"adm:rvg:{mode}:{scope}", GREEN if approve else RED),
        ibtn("↩️ না", "adm:rv"),
    ]])


async def bulk_apply(context, entries, approve):
    """প্রতিটি জমা আলাদাভাবে ✅/❌ করে (আগের বাটনের হুবহু হিসাব)। return: (সফল, বাদ, মোট টাকা)।"""
    done = skipped = 0
    money = 0.0
    today = bd_now().strftime("%Y-%m-%d")
    gmail_users = []
    for n, e in enumerate(entries, 1):
        if e.get("s") != "pending":
            skipped += 1
            continue
        tid, kind = e["u"], e["k"]
        ident = e.get("i") or None
        st = get_user_stats(tid)
        if st["pending"] <= 0:
            skipped += 1
            continue
        st["pending"] -= 1
        sub_remove(st, kind, ident)
        e["s"] = "ok" if approve else "bad"
        e["rd"] = today
        e["b"] = 1                      # বাল্কে নিষ্পত্তি; মূল মেসেজের পুরনো বাটন ঠেকাতে
        lang = get_lang(tid)
        if approve:
            price = bulk_price(e)
            e["pr"] = price
            e["sp"] = float(sget(SELL_PRICE_KEY[kind]) or 0)   # বিক্রির দাম (আয়) সেই সময়ের
            st["completed"] += 1
            st["gmail_credit"] = st.get("gmail_credit", 0) + 1
            if kind == "gmail":
                st["gmail_completed"] = st.get("gmail_completed", 0) + 1
                gmail_users.append(tid)
            if kind == "fb":
                st["fb_completed"] = st.get("fb_completed", 0) + 1
            st["balance"] = float(st.get("balance", 0)) + price
            st["total_income"] = float(st.get("total_income", 0)) + price
            st["has_completed_first_task"] = True
            money += price
            msg = tr(lang, "task_approved", x=approve_label(kind, ident), amt=f"{price:.2f}")
            if kind == "ig":
                _un = approve_label(kind, ident)
                await send_ig_custom(
                    context, tid,
                    ig_approved_text(_un, f"{price:.2f}"),
                    ig_approved_text(_un, f"{price:.2f}", html_mode=False),
                )
                msg = None
        else:
            msg = tr(lang, kind + "_bad")
            if ident:
                msg += "\n\n" + acc_line(lang, kind, ident)
        done += 1
        if n % 25 == 0:
            save_user_stats()
            save_json_file(ACTIVITY_FILE, activity_log)
        if msg is not None:
            await safe_send(context, tid, msg)
        await asyncio.sleep(0.06)       # টেলিগ্রামের গতিসীমার মধ্যে থাকতে
    save_user_stats()
    save_json_file(ACTIVITY_FILE, activity_log)
    for tid in dict.fromkeys(gmail_users):
        try:
            await check_referral_bonus(context, tid)
        except Exception as ex:
            logging.warning("Bulk referral check failed (%s): %s", tid, ex)
    return done, skipped, money


async def bulk_job(application, chat_id, mode, scope):
    class _Ctx:                          # check_referral_bonus/safe_send শুধু .bot ব্যবহার করে
        bot = application.bot
    approve = mode == "a"
    try:
        async with _bulk_lock:
            es = bulk_scope(scope, approve)
            done, skipped, money = await bulk_apply(_Ctx, es, approve)
        text = (
            f"{'✅ বাল্ক অনুমোদন' if approve else '❌ বাল্ক রিজেক্ট'} শেষ!\n\n"
            f"📦 সম্পন্ন: {done} টি" + (f"\n⏭️ বাদ (আগেই নিষ্পত্তি): {skipped} টি" if skipped else "")
            + (f"\n💰 মোট যোগ হয়েছে: {adm_num(money)} টাকা" if approve else "")
        )
    except Exception as ex:
        logging.error("Bulk job failed: %s", ex)
        text = f"❌ বাল্ক কাজ মাঝপথে থেমে গেছে: {ex}\nবাল্ক মেনু খুলে বাকিগুলো আবার দেখুন।"
    try:
        await application.bot.send_message(
            chat_id, text, reply_markup=InlineKeyboardMarkup([[ibtn("📥 বাল্ক মেনু", "adm:rv")]])
        )
    except Exception as ex:
        logging.warning("Bulk report send failed: %s", ex)


async def bulk_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/bulk — বাল্ক রিভিউ মেনু।"""
    if update.effective_user.id != ADMIN_ID:
        return
    text, markup = bulk_overview()
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=markup)


def bulk_already_done(tid, kind, ident):
    """মূল রিভিউ মেসেজের পুরনো বাটন: কাজটা বাল্কে আগেই নিষ্পত্তি হয়ে গেছে কি না।"""
    if not ident:
        return False
    key = _ident_key(kind, ident)
    mine = [e for e in activity_log if e.get("u") == tid and e.get("k") == kind and _ident_key(kind, e.get("i")) == key]
    if any(e.get("s") == "pending" for e in mine):
        return False
    return any(e.get("b") for e in mine)


# ============ 📋 রিভিউ প্যানেল (/review) ============
# ইনস্টাগ্রাম / ফেসবুক / জিমেইল বেছে নিলে অপেক্ষমাণ জমাগুলো একটা একটা করে সামনে আসে।
# প্রতিটার নিচে: ✅ সম্পূর্ণ (দাম অটো ব্যালেন্সে), 💰 অন্য টাকা, ❌ রিজেক্ট, 📝 কারণসহ রিজেক্ট, ⏭ পরেরটা।
RV_ORDER = ("ig", "tt", "fb", "gmail")
RV_KEEP = 800          # সর্বোচ্চ এতগুলো জমার বিস্তারিত মনে রাখে (নিষ্পত্তি হওয়াগুলো আগে মোছে)
RV_DOC_MAX = 20000     # এর চেয়ে বড় কুকি ফাইল জমিয়ে রাখা হয় না


def rv_token(e):
    return re.sub(r"\D", "", e.get("t", ""))


def rv_key(e):
    return f"{e['u']}|{rv_token(e)}"


def rv_prune():
    if len(review_details) <= RV_KEEP:
        return
    pending = {rv_key(e) for e in activity_log if e.get("s") == "pending"}
    for k in [k for k in review_details if k not in pending]:
        if len(review_details) <= RV_KEEP:
            return
        review_details.pop(k, None)
    while len(review_details) > RV_KEEP:
        review_details.pop(next(iter(review_details)))


def rv_store(e, body, photo=None, doc=None, key2fa=None):
    """জমার বিস্তারিত রিভিউ প্যানেলের জন্য রাখে। কিছু ভুল হলেও মূল কাজ আটকাবে না।"""
    if not e:
        return
    try:
        d = {"text": body}
        if photo:
            d["photo"] = photo
        if doc and len(doc) <= RV_DOC_MAX:
            d["doc"] = doc
        elif doc:
            d["text"] += "\n🍪 কুকি অনেক বড়, তাই এখানে নেই — চ্যাটের মূল ফাইলে দেখুন।"
        if key2fa:
            d["k2"] = key2fa
        review_details[rv_key(e)] = d
        rv_prune()
        save_json_file(REVIEW_FILE, review_details)
    except Exception as ex:
        logging.warning("rv_store failed: %s", ex)


def rv_find(kind, uid, ts):
    for e in activity_log:
        if e.get("u") == uid and e.get("k") == kind and rv_token(e) == ts:
            return e
    return None


RV_PW_KINDS = ("ig", "fb", "tt")   # এই কাজগুলো পাসওয়ার্ড অনুযায়ী ভাগ হয়
RV_PW_PAGE = 8


def rv_pw(e):
    """জমার অ্যাকাউন্টের পাসওয়ার্ড। আগের জমায় রেকর্ডে না থাকলে সেভ করা বিস্তারিত থেকে বের করে।"""
    if e.get("pw"):
        return e["pw"]
    body = (review_details.get(rv_key(e)) or {}).get("text", "")
    pw = None
    if e.get("k") == "fb":
        m = re.search(r"Password:\s*<code>(.*?)</code>", body)
        pw = html.unescape(m.group(1)) if m else None
    elif e.get("k") == "ig" and "কাজের বিবরণ:" in body:
        pw = ig_task_password(html.unescape(body.split("কাজের বিবরণ:", 1)[1]))
    elif e.get("k") == "gmail" and "কাজের বিবরণ:" in body:
        pw = gm_task_password(html.unescape(body.split("কাজের বিবরণ:", 1)[1]))
    if pw:
        e["pw"] = pw      # বিস্তারিত মুছে গেলেও হিসাব ঠিক থাকবে
    return pw or ""


def rv_tag(pw):
    """বাটনের ডাটার জন্য পাসওয়ার্ডের ছোট চিহ্ন (বাটনের ডাটা ৬৪ বাইটের বেশি হতে পারে না)।"""
    return hashlib.sha1(pw.encode("utf-8")).hexdigest()[:8]


def rv_list(kind, tag=None):
    es = bulk_candidates(kind=kind)
    return [e for e in es if rv_tag(rv_pw(e)) == tag] if tag else es


def rv_day(d):
    today = bd_now()
    if d == today.strftime("%Y-%m-%d"):
        return "আজ"
    if d == (today - timedelta(days=1)).strftime("%Y-%m-%d"):
        return "গতকাল"
    return f"{d[8:10]}/{d[5:7]}" if len(d) >= 10 else "-"


def rv_days(es):
    days = sorted({e.get("d", "") for e in es})
    if len(days) == 1:
        return rv_day(days[0])
    return f"{rv_day(days[0])} → {rv_day(days[-1])}"


def rv_pw_view(kind, page=0):
    """কোন পাসওয়ার্ডের কতগুলো অ্যাকাউন্ট রিভিউতে আছে।"""
    groups = {}
    for e in bulk_candidates(kind=kind):
        groups.setdefault(rv_pw(e), []).append(e)
    total = sum(len(v) for v in groups.values())
    title = f"{KIND_ICON[kind]} <b>{KIND_NAME[kind]} রিভিউ — পাসওয়ার্ড অনুযায়ী</b>"
    back = [ibtn("🔙 রিভিউ মেনু", "rv:menu")]
    if not total:
        return f"{title}\n\n🎉 এখন কোনো কাজ রিভিউতে নেই।", InlineKeyboardMarkup([back])

    # যে পাসওয়ার্ডে সবচেয়ে সাম্প্রতিক জমা, সেটা আগে; অজানা পাসওয়ার্ড সবার শেষে
    items = sorted(groups.items(), key=lambda kv: (bool(kv[0]), max(x.get("t", "") for x in kv[1])), reverse=True)
    pages = (len(items) + RV_PW_PAGE - 1) // RV_PW_PAGE
    page = max(0, min(page, pages - 1))
    today = bd_now().strftime("%Y-%m-%d")
    made = [e for e in activity_log if e.get("k") == kind]
    out = [
        title,
        "",
        f"⏳ মোট রিভিউতে: <b>{total}</b> টি",
        f"📅 আজ জমা হয়েছে: <b>{sum(1 for e in made if e.get('d') == today)}</b> টি",
        "━━━━━━━━━━",
    ]
    rows = []
    for pw, es in items[page * RV_PW_PAGE:(page + 1) * RV_PW_PAGE]:
        same = [e for e in made if rv_pw(e) == pw]
        ok = sum(1 for e in same if e.get("s") == "ok")
        bad = sum(1 for e in same if e.get("s") == "bad")
        name = pw or "পাসওয়ার্ড জানা নেই"
        out.append(
            f"🔑 <code>{esc(name)}</code>  ({rv_days(es)})\n"
            f"    ⏳ {len(es)}  •  ✅ {ok}  •  ❌ {bad}  •  👥 {len({e['u'] for e in es})} জন"
        )
        rows.append([ibtn(f"🔑 {name[:28]} — {len(es)} টি", f"rv:go:{kind}:{rv_tag(pw)}", GREEN)])
    out.append("\n<i>⏳ রিভিউতে • ✅ সম্পূর্ণ • ❌ রিজেক্ট</i>\nযে পাসওয়ার্ডটি দেখবেন সেটিতে চাপ দিন 👇")
    nav = []
    if page > 0:
        nav.append(ibtn("◀️ আগে", f"rv:pl:{kind}:{page - 1}"))
    if page < pages - 1:
        nav.append(ibtn("পরে ▶️", f"rv:pl:{kind}:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([ibtn("📋 সব একসাথে", f"rv:go:{kind}"), ibtn("🔄 রিফ্রেশ", f"rv:pl:{kind}:{page}", BLUE)])
    rows.append(back)
    return "\n".join(out), InlineKeyboardMarkup(rows)


def rv_users_view(kind, tag):
    """এক পাসওয়ার্ডে কোন ইউজার কতগুলো অ্যাকাউন্ট খুলেছে।"""
    same = [e for e in activity_log if e.get("k") == kind and rv_tag(rv_pw(e)) == tag]
    groups = {}
    for e in same:
        groups.setdefault(e["u"], []).append(e)
    pw = rv_pw(same[0]) if same else ""
    out = [
        f"👥 <b>কে কতটা খুলেছে</b> — <code>{esc(pw or 'পাসওয়ার্ড জানা নেই')}</code>",
        f"মোট <b>{len(same)}</b> টি, {len(groups)} জন ইউজার",
        "━━━━━━━━━━",
    ]
    items = sorted(groups.items(), key=lambda kv: -len(kv[1]))
    for uid, es in items[:30]:
        count = {s: sum(1 for e in es if e.get("s") == s) for s in ("pending", "ok", "bad")}
        out.append(
            f"• {esc((es[-1].get('n') or 'অজানা')[:18])} <code>{uid}</code> — <b>{len(es)}</b> টি "
            f"(⏳{count['pending']} ✅{count['ok']} ❌{count['bad']})"
        )
    if len(items) > 30:
        out.append(f"… আরও {len(items) - 30} জন")
    return "\n".join(out), InlineKeyboardMarkup([
        [ibtn("▶️ রিভিউ চালিয়ে যান", f"rv:go:{kind}:{tag}", GREEN)],
        [ibtn("🔙 পাসওয়ার্ড তালিকা", f"rv:pl:{kind}")],
    ])


def rv_pick(kind, after=None, tag=None):
    """return: (জমা, তালিকায় নম্বর, মোট)। after থাকলে তার পরেরটা (শেষে গেলে প্রথমটা)।"""
    es = rv_list(kind, tag)
    if not es:
        return None, 0, 0
    pick = es[0]
    if after is not None:
        pos = {id(x): i for i, x in enumerate(activity_log)}
        ap = pos.get(id(after), -1)
        for x in es:
            if pos.get(id(x), -1) > ap:
                pick = x
                break
    idx = next(i for i, x in enumerate(es) if x is pick) + 1
    return pick, idx, len(es)


def rv_menu_view():
    counts = {k: len(bulk_candidates(kind=k)) for k in RV_ORDER}
    og_n = len(og_review_items())
    total = sum(counts.values()) + og_n
    if total:
        text = f"📋 <b>রিভিউ প্যানেল</b>\n\n⏳ মোট অপেক্ষায়: <b>{total}</b> টি\n\nকোন ধরনের কাজ দেখবেন? 👇"
    else:
        text = "📋 <b>রিভিউ প্যানেল</b>\n\n🎉 এখন কোনো কাজ রিভিউতে নেই।"
    rows = [
        [ibtn(f"{KIND_ICON[k]} {KIND_NAME[k]} ({counts[k]})", f"rv:go:{k}", GREEN if counts[k] else None)]
        for k in RV_ORDER
    ]
    rows.append([ibtn(f"📮 পুরাতন জিমেইল ({og_n})", "og:go:0", GREEN if og_n else None)])
    rows.append([ibtn("⚠️ পরে নষ্ট হয়ে গেছে", "og:lb", RED)])
    rows.append([ibtn("📥 অ্যাকাউন্ট ফাইল ডাউনলোড", "rv:ex", BLUE)])
    rows.append([ibtn("🔄 রিফ্রেশ", "rv:menu", BLUE), ibtn("🏠 অ্যাডমিন প্যানেল", "adm:home")])
    return text, InlineKeyboardMarkup(rows)


def rv_item_markup(e, tag=None):
    tok = f"{e['k']}:{e['u']}:{rv_token(e)}" + (f":{tag}" if tag else "")
    price = bulk_price(e)
    return InlineKeyboardMarkup([
        [ibtn("❌ রিজেক্ট", f"rv:x:{tok}", RED), ibtn(f"✅ সম্পূর্ণ (+{adm_num(price)}৳)", f"rv:ok:{tok}", GREEN)],
        [ibtn("💰 অন্য টাকা দিয়ে সম্পূর্ণ", f"rv:amt:{tok}", BLUE)],
        [ibtn("📝 কারণ লিখে রিজেক্ট", f"rv:note:{tok}", BLUE)],
        [ibtn("⏭ পরেরটা", f"rv:nx:{tok}"), ibtn("🔙 মেনু", "rv:menu")],
    ] + ([[
        ibtn("🔑 পাসওয়ার্ড তালিকা", f"rv:pl:{e['k']}", BLUE),
        ibtn("👥 কে কতটা", f"rv:us:{e['k']}:{tag}"),
    ], [
        ibtn("✅✅ এই পাসওয়ার্ডের সব", f"rv:bc:{e['k']}:a:{tag}", GREEN),
        ibtn("❌❌ সব রিজেক্ট", f"rv:bc:{e['k']}:x:{tag}", RED),
    ]] if tag else ([[ibtn("🔑 পাসওয়ার্ড তালিকা", f"rv:pl:{e['k']}", BLUE)]] if e["k"] in RV_PW_KINDS else [])))


def rv_item_text(e, idx, total, notice=None):
    kind, uid = e["k"], e["u"]
    d = review_details.get(rv_key(e)) or {}
    out = ""
    if notice:
        out += notice + "\n\n"
    out += f"📋 <b>{KIND_ICON[kind]} {KIND_NAME[kind]} রিভিউ</b> — {idx}/{total}\n━━━━━━━━━━\n"
    if kind in RV_PW_KINDS and rv_pw(e):
        out += f"🔑 পাসওয়ার্ড: <code>{esc(rv_pw(e))}</code>\n\n"
    if d.get("text"):
        out += d["text"]
        if d.get("k2"):
            try:
                out += f"\n🔢 এখনকার 2FA কোড: <code>{totp_now(d['k2'])}</code>"
            except Exception:
                pass
    else:
        uname = f" (@{esc(e['un'])})" if e.get("un") else ""
        out += (
            f"👤 ইউজার: {esc(e.get('n') or 'অজানা')}{uname}\n"
            f"🆔 আইডি: <code>{uid}</code>\n"
            f"🔖 অ্যাকাউন্ট: <code>{esc(e.get('i') or '-')}</code>\n\n"
            "ℹ️ এই জমাটি রিভিউ সিস্টেম চালুর আগের, তাই পাসওয়ার্ড/কুকি/স্ক্রিনশট এখানে নেই। "
            "ওই সময়ে আপনার চ্যাটে আসা মূল মেসেজে সেগুলো আছে।"
        )
    _tw = tag_alert_block(uid)
    if _tw:
        out += "\n\n" + _tw
    out += f"\n━━━━━━━━━━\n🕒 জমা: {esc(e.get('t', '')[:16].replace('T', ' '))}"
    if e.get("x"):
        out += "\n⚠️ <b>ডুপ্লিকেট সন্দেহ আছে</b> — সাবধানে দেখুন"
    return out


async def rv_clear_extra(context, chat_id):
    for mid in context.bot_data.pop("rv_extra", []):
        try:
            await context.bot.delete_message(chat_id, mid)
        except Exception:
            pass


async def rv_show_text(context, chat_id, text, markup, old_msg=None):
    """শুধু লেখার মেসেজ দেখায়; আগেরটা লেখার মেসেজ হলে সেটাই বদলায়, নইলে মুছে নতুন পাঠায়।"""
    await rv_clear_extra(context, chat_id)
    if old_msg is not None and old_msg.text is not None:
        try:
            await context.bot.edit_message_text(
                text, chat_id=chat_id, message_id=old_msg.message_id, parse_mode="HTML", reply_markup=markup
            )
            return
        except BadRequest as ex:
            if "not modified" in str(ex).lower():
                return
        except Exception:
            pass
    if old_msg is not None:
        try:
            await old_msg.delete()
        except Exception:
            pass
    await context.bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=markup)


async def rv_post_item(context, chat_id, text, markup, photo=None):
    extra = context.bot_data.setdefault("rv_extra", [])
    if photo:
        try:
            return await context.bot.send_photo(
                chat_id, photo, caption=text, parse_mode="HTML", reply_markup=markup
            )
        except BadRequest:
            try:   # ক্যাপশন বড় হলে ছবি আলাদা, লেখা আলাদা
                pm = await context.bot.send_photo(chat_id, photo)
                extra.append(pm.message_id)
            except Exception as ex:
                logging.warning("rv photo failed: %s", ex)
    try:
        return await context.bot.send_message(chat_id, text[:4000], parse_mode="HTML", reply_markup=markup)
    except BadRequest:
        plain = html.unescape(re.sub(r"<[^>]+>", "", text))[:4000]
        return await context.bot.send_message(chat_id, plain, reply_markup=markup)


async def rv_present(context, chat_id, kind, after=None, old_msg=None, notice=None, tag=None):
    """kind এর পরের অপেক্ষমাণ জমাটি সামনে আনে (পুরনো রিভিউ মেসেজ মুছে)।"""
    e, idx, total = rv_pick(kind, after, tag)
    if e is None:
        text = (notice + "\n\n" if notice else "") + (
            f"🎉 {KIND_ICON[kind]} <b>{KIND_NAME[kind]}</b> — এখন আর কোনো কাজ রিভিউতে নেই।"
        )
        rows = [[ibtn("🔙 রিভিউ মেনু", "rv:menu")]]
        if tag:
            text = (notice + "\n\n" if notice else "") + "🎉 এই পাসওয়ার্ডের সব অ্যাকাউন্ট রিভিউ শেষ!"
            rows.insert(0, [ibtn("🔑 বাকি পাসওয়ার্ড দেখুন", f"rv:pl:{kind}", GREEN)])
        await rv_show_text(context, chat_id, text, InlineKeyboardMarkup(rows), old_msg)
        return
    await rv_clear_extra(context, chat_id)
    if old_msg is not None:
        try:
            await old_msg.delete()
        except Exception:
            pass
    d = review_details.get(rv_key(e)) or {}
    if d.get("doc"):
        try:
            dm = await context.bot.send_document(
                chat_id,
                document=io.BytesIO(d["doc"].encode("utf-8")),
                filename=f"cookies_{(e.get('i') or 'fb')}.txt",
            )
            context.bot_data.setdefault("rv_extra", []).append(dm.message_id)
        except Exception as ex:
            logging.warning("rv doc failed: %s", ex)
    await rv_post_item(
        context, chat_id, rv_item_text(e, idx, total, notice), rv_item_markup(e, tag), photo=d.get("photo")
    )


async def _rv_reject_note(context, e, note):
    tid, kind = e["u"], e["k"]
    ident = e.get("i") or None
    st = get_user_stats(tid)
    if st["pending"] <= 0:
        return False, "⚠️ ইউজারের পেন্ডিং হিসাব মেলেনি (আগেই অন্যভাবে নিষ্পত্তি হয়েছে হতে পারে)।"
    lang = get_lang(tid)
    text = tr(lang, "rejected_" + kind)
    if ident:
        text += "\n" + acc_line(lang, kind, ident)
    if note:
        text += f"\n\n📝 এডমিনের বার্তা:\n{note}"
    sent = await safe_send(context, tid, text)
    st["pending"] -= 1
    sub_remove(st, kind, ident)
    e["s"] = "bad"
    if note:
        e["why"] = note[:300]
    e["rd"] = bd_now().strftime("%Y-%m-%d")
    e["b"] = 1        # মূল মেসেজের পুরনো বাটন আর কাজ করবে না
    save_user_stats()
    save_json_file(ACTIVITY_FILE, activity_log)
    return True, "❌ কারণসহ রিজেক্ট করা হয়েছে" + ("" if sent else " (⚠️ ইউজারকে মেসেজ যায়নি)")


async def rv_settle(context, e, approve, price=None, note=None):
    """একটি জমা সম্পূর্ণ/রিজেক্ট করে। return: (সফল কি না, বার্তা)।"""
    if _bulk_lock.locked():
        return False, "⏳ বাল্ক কাজ চলছে, কিছুক্ষণ পর আবার চাপুন।"
    async with _bulk_lock:
        if e.get("s") != "pending":
            return False, "এই জমাটি আগেই নিষ্পত্তি হয়ে গেছে।"
        if note is not None:
            return await _rv_reject_note(context, e, note)
        if price is not None:
            e["cp"] = price
        try:
            done, skipped, money = await bulk_apply(context, [e], approve)
        finally:
            e.pop("cp", None)
        save_json_file(ACTIVITY_FILE, activity_log)
    if not done:
        return False, "⚠️ ইউজারের পেন্ডিং হিসাব মেলেনি (আগেই অন্যভাবে নিষ্পত্তি হয়েছে হতে পারে)।"
    if approve:
        return True, f"✅ সম্পূর্ণ — {adm_num(money)} টাকা যোগ হয়েছে"
    return True, "❌ রিজেক্ট করা হয়েছে"


def rv_notice(e, msg):
    return f"{msg}\n🆔 {esc(e.get('i') or e['u'])}"


async def review_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/review — ইনস্টাগ্রাম / ফেসবুক / জিমেইল রিভিউ মেনু।"""
    if update.effective_user.id != ADMIN_ID:
        return
    adm_clear(context)
    text, markup = rv_menu_view()
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=markup)


async def review_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if update.effective_user.id != ADMIN_ID:
        await query.answer()
        return
    parts = (query.data or "").split(":")
    act = parts[1] if len(parts) > 1 else "menu"
    kind = parts[2] if len(parts) > 2 else None
    chat_id = query.message.chat_id
    if act != "cn":
        adm_clear(context)

    if act == "menu":
        await query.answer()
        text, markup = rv_menu_view()
        await rv_show_text(context, chat_id, text, markup, query.message)
        return
    if act == "ex" and kind is None:
        await query.answer()
        text, markup = export_menu()
        await rv_show_text(context, chat_id, text, markup, query.message)
        return
    if kind not in RV_ORDER:
        await query.answer()
        return
    if act == "ex":
        await query.answer()
        text, markup = export_kind_menu(kind)
        await rv_show_text(context, chat_id, text, markup, query.message)
        return
    if act == "ef" and len(parts) > 3:
        await query.answer()
        await export_send(context, chat_id, kind, parts[3])
        return
    if act == "bc" and len(parts) > 4:          # পাসওয়ার্ড ধরে সব: আগে নিশ্চিত করা
        await query.answer()
        text, markup = pw_bulk_confirm(kind, parts[3], parts[4])
        await rv_show_text(context, chat_id, text, markup, query.message)
        return
    if act == "bg" and len(parts) > 5:
        if _bulk_lock.locked():
            await query.answer("⏳ আগের বাল্ক কাজ এখনও চলছে।", show_alert=True)
            return
        await query.answer()
        es = pw_bulk_entries(kind, parts[3] == "a", parts[4], parts[5])
        await rv_show_text(
            context, chat_id, f"⏳ {len(es)} টি জমার কাজ শুরু হয়েছে। শেষ হলে এখানে জানাব।",
            InlineKeyboardMarkup([[ibtn("🔑 পাসওয়ার্ড তালিকা", f"rv:pl:{kind}")]]), query.message,
        )
        context.application.create_task(
            pw_bulk_job(context.application, chat_id, kind, parts[3] == "a", parts[4], parts[5])
        )
        return
    arg = parts[3] if len(parts) > 3 else None
    if act == "go":
        await query.answer()
        await rv_present(context, chat_id, kind, old_msg=query.message, tag=arg)
        return
    if act == "pl":
        await query.answer()
        text, markup = rv_pw_view(kind, int(arg) if arg and arg.isdigit() else 0)
        await rv_show_text(context, chat_id, text, markup, query.message)
        return
    if act == "us":
        await query.answer()
        text, markup = rv_users_view(kind, arg)
        await rv_show_text(context, chat_id, text, markup, query.message)
        return
    try:
        uid = int(parts[3])
        ts = parts[4]
        tag = (parts[5] or None) if len(parts) > 5 else None
    except (IndexError, ValueError):
        await query.answer()
        return
    e = rv_find(kind, uid, ts)

    if act == "cn":     # টাকা/কারণ লেখার প্রশ্ন বাতিল (রিভিউ মেসেজ যেমন ছিল তেমনই থাকে)
        adm_clear(context)
        await query.answer("বাতিল")
        try:
            await query.message.delete()
        except Exception:
            pass
        return
    if act == "nx":
        await query.answer()
        await rv_present(context, chat_id, kind, after=e, old_msg=query.message, tag=tag)
        return
    if e is None or e.get("s") != "pending":
        await query.answer("এই জমাটি আগেই নিষ্পত্তি হয়ে গেছে।", show_alert=True)
        await rv_present(context, chat_id, kind, after=e, old_msg=query.message, tag=tag)
        return

    if act in ("ok", "x"):
        ok, msg = await rv_settle(context, e, approve=(act == "ok"))
        await query.answer(msg, show_alert=not ok)
        await rv_present(
            context, chat_id, kind, after=e, old_msg=query.message,
            notice=rv_notice(e, msg) if ok else None, tag=tag,
        )
        return

    if act in ("note", "bk"):     # কারণের বাটন দেখানো / আগের বাটনে ফেরা
        await query.answer()
        markup = rv_reason_markup(e, tag) if act == "note" else rv_item_markup(e, tag)
        try:
            await query.edit_message_reply_markup(reply_markup=markup)
        except BadRequest:
            pass
        return
    if act == "nr":
        reasons = settings.get("reject_reasons") or []
        idx = int(parts[6]) if len(parts) > 6 and parts[6].isdigit() else -1
        if not 0 <= idx < len(reasons):
            await query.answer("কারণের তালিকা বদলেছে, আবার বেছে নিন।", show_alert=True)
            return
        ok, msg = await rv_settle(context, e, approve=False, note=reasons[idx])
        await query.answer(msg, show_alert=not ok)
        await rv_present(
            context, chat_id, kind, after=e, old_msg=query.message,
            notice=rv_notice(e, msg) if ok else None, tag=tag,
        )
        return

    if act in ("amt", "nw"):
        await query.answer()
        await rv_clear_extra(context, chat_id)
        adm_set_wait(context, "rvamt" if act == "amt" else "rvnote",
                     kind=kind, uid=uid, rts=ts, pwt=tag, mid=query.message.message_id)
        if act == "amt":
            prompt = (
                "💰 <b>কত টাকা দেবেন?</b>\nশুধু সংখ্যা লিখে পাঠান (যেমন <code>12</code> বা <code>7.5</code>)।\n"
                f"ডিফল্ট দাম: {adm_num(bulk_price(e))} টাকা"
            )
        else:
            prompt = "📝 <b>ইউজারকে কী কারণ জানাবেন?</b>\nলেখাটা পাঠান — রিজেক্টের মেসেজের সাথে ইউজারের কাছে যাবে।"
        pm = await context.bot.send_message(
            chat_id, prompt, parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([[ibtn("❌ বাতিল", f"rv:cn:{kind}:{uid}:{ts}", RED)]]),
        )
        context.bot_data.setdefault("rv_extra", []).append(pm.message_id)


async def rv_input(update, context, st, text):
    """অ্যাডমিন টাকা বা কারণ লিখে পাঠালে (adm_input থেকে ডাকা হয়)।"""
    msg = update.message
    mode, kind, uid, ts = st["mode"], st["kind"], st["uid"], st["rts"]
    amt = note = None
    if mode == "rvamt":
        try:
            amt = float(text.translate(BN_DIGITS).replace(",", "").replace("৳", "").strip())
        except ValueError:
            amt = None
        if amt is None or not (0 < amt <= 100000):
            st["ts"] = time.time()
            await msg.reply_text("⚠️ ঠিক সংখ্যা লিখুন (যেমন 12 বা 7.5)। বাতিল করতে ওপরের ❌ বাতিল চাপুন।")
            return
    else:
        note = text.strip()
        if not note or len(note) > 3000:
            st["ts"] = time.time()
            await msg.reply_text("⚠️ কারণ লিখে পাঠান (সর্বোচ্চ ৩০০০ অক্ষর)। বাতিল করতে ওপরের ❌ বাতিল চাপুন।")
            return
    adm_clear(context)
    chat_id = msg.chat_id
    e = rv_find(kind, uid, ts)
    if e is None or e.get("s") != "pending":
        notice = "এই জমাটি আগেই নিষ্পত্তি হয়ে গেছে।"
    else:
        ok, res = await rv_settle(context, e, approve=(mode == "rvamt"), price=amt, note=note)
        notice = rv_notice(e, res) if ok else res
    await rv_clear_extra(context, chat_id)
    try:
        await context.bot.delete_message(chat_id, st["mid"])
    except Exception:
        pass
    await rv_present(context, chat_id, kind, after=e, notice=notice, tag=st.get("pwt"))


# ============ 🗓️ ডেইলি রিপোর্ট (প্রতিদিন রাতে নিজে থেকে) ============
def parse_hhmm(text):
    m = re.fullmatch(r"\s*([01]?\d|2[0-3])[:.]([0-5]\d)\s*", str(text or "").translate(BN_DIGITS))
    return (int(m.group(1)), int(m.group(2))) if m else None


def _older_than_day(entries):
    """২৪ ঘণ্টার বেশি পুরনো কয়টি।"""
    limit = bd_now() - timedelta(hours=24)
    n = 0
    for e in entries:
        try:
            t = datetime.fromisoformat(str(e.get("t", "")))
        except ValueError:
            continue
        if t.tzinfo is None:
            t = t.replace(tzinfo=BD_TZ)
        if t <= limit:
            n += 1
    return n


def _backup_status_line():
    if "twin" in _backup["warned"] or "shrink" in _backup["warned"] or _backup.get("error"):
        return f"💾 ব্যাকআপ: 🔴 <b>বন্ধ আছে!</b> শেষ সফল: {_backup['last_ok'] or 'নেই'}"
    if _data_hash() == _backup["hash"]:
        return "💾 ব্যাকআপ: ✅ হালনাগাদ" + (f" (শেষ: {_backup['last_ok']})" if _backup["last_ok"] else "")
    if _backup["last_ok"]:
        return f"💾 ব্যাকআপ: ✅ চালু (শেষ: {_backup['last_ok']})"
    return "💾 ব্যাকআপ: 🟡 এখনও হয়নি"


def daily_alert_text(day):
    """রিপোর্টের উপরের অংশ: অ্যাডমিনের যা আগে দেখা দরকার।"""
    lines = ["🚨 <b>আগে এগুলো দেখুন</b> <i>(এই মুহূর্তের অবস্থা)</i>"]

    # ১. মোট দেনা
    bal = sum(max(0.0, float(s.get("balance", 0) or 0)) for s in user_data_db.values())
    wdp = sum(max(0.0, float(s.get("wd_pending", 0) or 0)) for s in user_data_db.values())
    lines.append(f"💰 মোট দেনা: <b>{adm_num(bal + wdp)}</b> টাকা "
                 f"(ব্যালেন্স {adm_num(bal)} + উইথড্র বাকি {adm_num(wdp)})")

    # ২. বিক্রির দাম সেট না থাকা
    d = datetime.strptime(day, "%Y-%m-%d").date()
    kinds = profit_calc(d, d)["kinds"]
    unset = [KIND_NAME[k] for k in KIND_ICON if float(sget(SELL_PRICE_KEY[k]) or 0) <= 0]
    if unset:
        lines.append(f"⚠️ বিক্রির দাম সেট নেই: <b>{', '.join(unset)}</b> (⚙️ দাম ও সেটিং থেকে দিন)")
    zero = sum(x["nosp"] for x in kinds.values())
    if zero:
        lines.append(f"⚠️ {zero} টি অনুমোদিত কাজের আয় ০ ধরা হয়েছে, তাই লাভ-ক্ষতি ভুল দেখাতে পারে")

    # ৩. ব্যাকআপ
    lines.append(_backup_status_line())

    # ৪. আটকে থাকা কাজ
    wd_old = _older_than_day(e for e in withdraw_log if e.get("st") == "pending")
    rv_old = _older_than_day(bulk_candidates())
    if wd_old or rv_old:
        lines.append(f"⏰ ২৪ ঘণ্টার বেশি আটকে: উইথড্র <b>{wd_old}</b> টি, রিভিউ <b>{rv_old}</b> টি")
    else:
        lines.append("⏰ ২৪ ঘণ্টার বেশি কিছু আটকে নেই ✅")

    # ৫. স্টক কম
    limit = int(sget("low_stock_limit") or 10)
    low = [f"{name} <b>{n}</b> টি" for name, n in (
        ("📧 জিমেইল", len(gmail_tasks)), ("📘 ফেসবুক", len(fb_accounts)),
        ("📷 ইনস্টাগ্রাম", len(instagram_tasks))) if n < limit]
    lines.append(("📦 স্টক কম: " + ", ".join(low)) if low else "📦 স্টক ঠিক আছে ✅")
    return "\n".join(lines)


def daily_report_text(day=None):
    day = day or bd_now().strftime("%Y-%m-%d")
    ents = [e for e in activity_log if e.get("d") == day]
    res = [e for e in activity_log if e.get("rd") == day]
    ok = [e for e in res if e.get("s") == "ok"]
    bad = [e for e in res if e.get("s") == "bad"]
    new_users = sum(1 for s in user_data_db.values() if s.get("joined") == day)
    req = [e for e in withdraw_log if str(e.get("t", ""))[:10] == day]
    paid = [e for e in withdraw_log if e.get("st") == "paid" and str(e.get("pt", ""))[:10] == day]
    canc = [e for e in withdraw_log if e.get("st") == "cancelled" and str(e.get("pt", ""))[:10] == day]
    pend_wd = [e for e in withdraw_log if e.get("st") == "pending"]
    kinds = {k: sum(1 for e in ents if e["k"] == k) for k in BULK_KINDS}
    pay_tasks = sum(float(e.get("pr", 0) or 0) for e in ok)
    dup_sub = [e for e in ents if e.get("x")]
    dup_wd = [e for e in req if e.get("dup")]
    pend_rev = len(bulk_candidates())

    def stock(n):
        return f"{n}" if n > 0 else "0 🔴"

    d = datetime.strptime(day, "%Y-%m-%d")
    return (
        f"🗓️ <b>ডেইলি রিপোর্ট — {d:%d-%m-%Y}</b>\n━━━━━━━━━━━━━━━━━━\n"
        f"{daily_alert_text(day)}\n━━━━━━━━━━━━━━━━━━\n"
        f"👥 নতুন ইউজার: <b>{new_users}</b> জন  |  মোট: <b>{len(load_registered_users())}</b>\n"
        f"🧑‍💻 কাজ করেছে: <b>{len({e['u'] for e in ents})}</b> জন\n\n"
        f"📥 <b>জমা পড়েছে: {len(ents)} টি</b>\n"
        f"📧 {kinds['gmail']}  📘 {kinds['fb']}  📷 {kinds['ig']}\n\n"
        f"✅ অনুমোদন: <b>{len(ok)}</b> টি (💰 {adm_num(pay_tasks)} টাকা)\n"
        f"❌ রিজেক্ট: <b>{len(bad)}</b> টি\n"
        f"⏳ রিভিউয়ের অপেক্ষায় (এখন): <b>{pend_rev}</b> টি\n\n"
        f"💸 <b>উইথড্র</b>\n"
        f"🆕 রিকোয়েস্ট: {len(req)} টি ({adm_num(sum(float(e['a']) for e in req))} টাকা)\n"
        f"✅ পেমেন্ট দেওয়া: {len(paid)} টি ({adm_num(sum(float(e['a']) for e in paid))} টাকা)\n"
        f"❌ বাতিল: {len(canc)} টি\n"
        f"⏳ এখনও বাকি: {len(pend_wd)} টি ({adm_num(sum(float(e['a']) for e in pend_wd))} টাকা)\n\n"
        f"🛡️ ডুপ্লিকেট সন্দেহ: জমা {len(dup_sub)} টি, উইথড্র {len(dup_wd)} টি\n"
        f"📦 স্টক — 📧 {stock(len(gmail_tasks))}  📘 {stock(len(fb_accounts))}  📷 {stock(len(instagram_tasks))}"
        + "\n\n" + profit_short_text(day)
    )


def daily_report_markup(day):
    return InlineKeyboardMarkup([
        [ibtn("📋 কে কয়টি জমা দিয়েছে", f"rep:{day}", BLUE)],
        [ibtn("📥 বাল্ক রিভিউ", "adm:rv", GREEN), ibtn("🛡️ ফ্রড চেক", "adm:fr")],
    ])


async def daily_report_loop(application):
    """প্রতি মিনিটে দেখে: সময় হলে এবং আজ পাঠানো না হয়ে থাকলে অ্যাডমিনকে রিপোর্ট পাঠায়।
    রাত ১২টা পেরোলে নতুন দিন, তাই রিস্টার্ট হলেও একই দিনের রিপোর্ট দুবার যায় না।"""
    await asyncio.sleep(20)
    while True:
        try:
            if bool(sget("daily_report")):
                n = bd_now()
                today = n.strftime("%Y-%m-%d")
                hm = parse_hhmm(sget("daily_report_time")) or (23, 55)
                if sget("daily_report_last") != today and (n.hour, n.minute) >= hm:
                    await application.bot.send_message(
                        ADMIN_ID, daily_report_text(today), parse_mode="HTML",
                        reply_markup=daily_report_markup(today),
                    )
                    settings["daily_report_last"] = today
                    save_settings()
        except Exception as e:
            logging.warning("Daily report failed: %s", e)
        await asyncio.sleep(60)


async def dailyreport_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/dailyreport — এখনই আজকের রিপোর্ট। /dailyreport 02-12 — অন্য দিনের (শুধু নতুন সিস্টেমের পরের দিনগুলোর পূর্ণ তথ্য থাকে)।"""
    if update.effective_user.id != ADMIN_ID:
        return
    day = bd_now().strftime("%Y-%m-%d")
    if context.args:
        d = parse_report_date(context.args[0])
        if d is None:
            await update.message.reply_text("ব্যবহার: /dailyreport  বা  /dailyreport 02-12")
            return
        day = d.strftime("%Y-%m-%d")
    await update.message.reply_text(
        daily_report_text(day), parse_mode="HTML", reply_markup=daily_report_markup(day)
    )


async def reporttime_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/reporttime 23:30 — ডেইলি রিপোর্টের সময় (বাংলাদেশ সময়)। /reporttime off — বন্ধ, /reporttime on — চালু।"""
    if update.effective_user.id != ADMIN_ID:
        return
    arg = (context.args[0].strip().lower() if context.args else "")
    if arg in ("off", "on"):
        settings["daily_report"] = arg == "on"
        save_settings()
        await update.message.reply_text(f"🗓️ ডেইলি রিপোর্ট এখন {'চালু ✅' if arg == 'on' else 'বন্ধ ❌'}")
        return
    hm = parse_hhmm(arg)
    if hm is None:
        await update.message.reply_text(
            f"ব্যবহার: /reporttime 23:30  (২৪ ঘণ্টার হিসাব, বাংলাদেশ সময়)\n"
            f"/reporttime off — বন্ধ  |  /reporttime on — চালু\n\n"
            f"এখন: {sget('daily_report_time')} ({'চালু' if sget('daily_report') else 'বন্ধ'})"
        )
        return
    settings["daily_report_time"] = f"{hm[0]:02d}:{hm[1]:02d}"
    settings["daily_report"] = True
    settings["daily_report_last"] = ""   # আজ সময় পেরিয়ে না গেলে আজই নতুন সময়ে যাবে
    save_settings()
    await update.message.reply_text(f"✅ ডেইলি রিপোর্ট প্রতিদিন রাত {settings['daily_report_time']} এ আসবে।")


# ---- অ্যাডমিন প্যানেলের বাটন (adm:rv.., adm:fr.., adm:dr) ----
# ============ 👥 ইউজার সক্রিয়তা, সার্চ ও কাজে ফেরানোর মেসেজ ============
# সক্রিয়  = গত N দিনে (ডিফল্ট ৭, প্যানেল থেকে বদলানো যায়) অন্তত একটি কাজ জমা দিয়েছে
# থেমে যাওয়া = আগে কাজ করেছে, কিন্তু গত N দিনে কিছু জমা দেয়নি      } দুটো মিলে "নিষ্ক্রিয়"
# কখনো কাজ করেনি = জয়েন করে N দিনের বেশি হয়েছে, তবু একটাও কাজ জমা দেয়নি }
# নতুন = জয়েন করে N দিন হয়নি এবং এখনো কাজ করেনি (এদের কাউকে মেসেজ পাঠানো হয় না, সময় দেওয়া হয়)
# ব্লক করা ও যাদের বটে মেসেজ পৌঁছায় না (বট ব্লক করেছে) তারা কোনো তালিকায় ধরা হয় না।
UG_TITLE = {
    "a": "🟢 সক্রিয় ইউজার",
    "i": "🔴 নিষ্ক্রিয় ইউজার",
    "d": "🟠 থেমে যাওয়া ইউজার",
    "n": "⚪ যারা কখনো কাজ করেননি",
    "w": "🆕 নতুন ইউজার",
}
UG_LABEL = {"a": "🟢 সক্রিয়", "d": "🟠 থেমে গেছে", "n": "⚪ কখনো কাজ করেননি", "w": "🆕 নতুন"}
UG_ICON = {"a": "🟢", "d": "🟠", "n": "⚪", "w": "🆕"}
UG_DAY_CHOICES = (3, 7, 14, 30)
NUDGE_COOLDOWN = 24 * 3600   # একই ইউজারকে ২৪ ঘণ্টায় দুবার মেসেজ নয় (ভুলে দুবার চাপলেও স্প্যাম হবে না)
_nudge_lock = asyncio.Lock()


def _ug_date(text):
    try:
        return datetime.strptime(str(text), "%Y-%m-%d").date()
    except Exception:
        return None


def ug_last_work_map():
    """ইউজার আইডি -> শেষ কাজ জমার তারিখ (YYYY-MM-DD)। অ্যাক্টিভিটি লগ + ইউজারের নিজের রেকর্ড দুটোই দেখে।"""
    m = {}
    for e in activity_log:
        u, d = e.get("u"), e.get("d")
        if u is not None and d and d > m.get(u, ""):
            m[u] = d
    for k, st in user_data_db.items():
        d = st.get("last_work")
        if d and str(k).lstrip("-").isdigit() and d > m.get(int(k), ""):
            m[int(k)] = d
    return m


def ug_status(uid, lw, days, today):
    """a=সক্রিয়, d=থেমে গেছে, n=কখনো কাজ করেনি, w=নতুন"""
    lwd = _ug_date(lw) if lw else None
    if lwd:
        return "a" if (today - lwd).days <= days else "d"
    j = _ug_date(user_data_db.get(str(uid), {}).get("joined"))
    if j and (today - j).days <= days:
        return "w"
    return "n"


def ug_segments():
    days = int(sget("active_days") or 7)
    today = bd_now().date()
    lw = ug_last_work_map()
    seg = {"a": [], "d": [], "n": [], "w": []}
    blocked = unreach = 0
    for uid in load_registered_users():
        if uid == ADMIN_ID:
            continue
        if uid in blocked_users:
            blocked += 1
            continue
        if user_data_db.get(str(uid), {}).get("unreachable"):
            unreach += 1
            continue
        seg[ug_status(uid, lw.get(uid), days, today)].append(uid)
    seg["a"].sort(key=lambda u: lw.get(u, ""), reverse=True)
    seg["d"].sort(key=lambda u: lw.get(u, ""), reverse=True)   # সবচেয়ে সম্প্রতি থেমেছে যারা, তারা আগে (ফেরানো সহজ)
    for k in ("n", "w"):
        seg[k].sort(key=lambda u: str(user_data_db.get(str(u), {}).get("joined") or ""), reverse=True)
    return seg, days, blocked, unreach, lw


def ug_pick(seg, code):
    return seg["d"] + seg["n"] if code == "i" else list(seg.get(code, []))


def ug_ago(date_text, today=None):
    d = _ug_date(date_text) if date_text else None
    if not d:
        return None
    n = (( today or bd_now().date()) - d).days
    return "আজ" if n <= 0 else ("গতকাল" if n == 1 else f"{n} দিন আগে")


def ug_overview():
    seg, days, blocked, unreach, _ = ug_segments()
    na, nd, nn, nw = len(seg["a"]), len(seg["d"]), len(seg["n"]), len(seg["w"])
    total = na + nd + nn + nw
    pct = f"{na * 100 // total}%" if total else "—"
    text = (
        "👥 <b>ইউজার সক্রিয়তা</b>\n"
        f"<i>সক্রিয় = গত {days} দিনে অন্তত একটি কাজ জমা দিয়েছে</i>\n\n"
        f"🟢 সক্রিয়: <b>{na}</b> জন ({pct})\n"
        f"🔴 নিষ্ক্রিয়: <b>{nd + nn}</b> জন\n"
        f"   ├ 🟠 আগে কাজ করত, এখন থেমে আছে: {nd}\n"
        f"   └ ⚪ কখনো কাজ করেনি: {nn}\n"
        f"🆕 নতুন (এখনো {days} দিন হয়নি): <b>{nw}</b> জন\n\n"
        f"🚫 ব্লক করা: {blocked} জন  |  📵 বটে মেসেজ পৌঁছায় না: {unreach} জন\n"
        "<i>(শেষের দুই দল কোনো তালিকা বা মেসেজে ধরা হয় না)</i>"
    )
    markup = InlineKeyboardMarkup([
        [ibtn("🟢 সক্রিয় তালিকা", "adm:ugl:a:0", GREEN), ibtn("🔴 নিষ্ক্রিয় তালিকা", "adm:ugl:i:0", RED)],
        [ibtn("🟠 থেমে যাওয়া", "adm:ugl:d:0"), ibtn("⚪ কখনো কাজ করেনি", "adm:ugl:n:0")],
        [ibtn("🆕 নতুন ইউজার", "adm:ugl:w:0")],
        [ibtn(f"📩 সক্রিয়দের উৎসাহের মেসেজ ({na})", "adm:ugm:a", GREEN)],
        [ibtn(f"📩 নিষ্ক্রিয়দের ফেরানোর মেসেজ ({nd + nn})", "adm:ugm:i", BLUE)],
        [ibtn("🔎 নাম / আইডি / নম্বর দিয়ে খুঁজুন", "adm:find", BLUE)],
        [ibtn(f"⏱️ সক্রিয়তার সময়: {days} দিন (বদলান)", "adm:ugt")],
        [ibtn("🏠 মেইন মেনু", "adm:home")],
    ])
    return text, markup


UG_PER_PAGE = 8


def ug_list_page(code, page):
    if code not in UG_TITLE:
        code = "a"
    seg, days, _, _, lw = ug_segments()
    ids = ug_pick(seg, code)
    pages = max(1, -(-len(ids) // UG_PER_PAGE))
    page = max(0, min(page, pages - 1))
    chunk = ids[page * UG_PER_PAGE:(page + 1) * UG_PER_PAGE]
    today = bd_now().date()
    lines = [f"{UG_TITLE[code]} — <b>{len(ids)}</b> জন  (পাতা {page + 1}/{pages})\n"]
    if not chunk:
        lines.append("কেউ নেই।")
    for i, uid in enumerate(chunk, 1):
        st = user_data_db.get(str(uid), {})
        un = f" @{esc(st['username'])}" if st.get("username") else ""
        if lw.get(uid):
            tail = f"শেষ কাজ: {ug_ago(lw[uid], today)}"
        elif st.get("joined"):
            tail = f"জয়েন: {esc(st['joined'])}"
        else:
            tail = "জয়েন তারিখ অজানা"
        tag = f"{UG_ICON[ug_status(uid, lw.get(uid), days, today)]} " if code == "i" else ""
        lines.append(
            f"{i}. {tag}<b>{esc(st.get('name') or 'নাম নেই')}</b>{un} · <code>{uid}</code>\n"
            f"     📅 {tail} · 💰 {adm_num(st.get('balance', 0))} টাকা · ✅ {st.get('completed', 0)}"
        )
    rows = []
    nums = [ibtn(str(i), f"adm:u:{uid}") for i, uid in enumerate(chunk, 1)]
    for k in range(0, len(nums), 4):
        rows.append(nums[k:k + 4])
    nav = []
    if page > 0:
        nav.append(ibtn("⬅️ আগের", f"adm:ugl:{code}:{page - 1}"))
    if page < pages - 1:
        nav.append(ibtn("পরের ➡️", f"adm:ugl:{code}:{page + 1}"))
    if nav:
        rows.append(nav)
    if code in ("a", "i"):
        rows.append([ibtn("📩 এদের মেসেজ পাঠান", f"adm:ugm:{code}", GREEN)])
    rows.append([ibtn("⬅️ সক্রিয়তা", "adm:ug"), ibtn("🏠 মেইন মেনু", "adm:home")])
    lines.append("\n👆 নম্বরের বাটনে চাপলে ইউজারের কার্ড খুলবে")
    return "\n".join(lines), InlineKeyboardMarkup(rows)


# ---- সার্চ: নাম, ইউজারনেম, আইডি, উইথড্রের নম্বর/তথ্য, জমা দেওয়া জিমেইল/UID ----
def adm_search_users(q):
    q = (q or "").strip()
    ql = q.lower().lstrip("@")
    qd = re.sub(r"\D", "", q.translate(BN_DIGITS))
    hits, seen = [], set()

    def add(uid):
        try:
            uid = int(uid)
        except Exception:
            return
        if uid not in seen and str(uid) in user_data_db:
            seen.add(uid)
            hits.append(uid)

    if qd and qd in user_data_db:          # হুবহু আইডি সবার আগে
        add(qd)
    if len(ql) >= 2:
        for uid, st in user_data_db.items():
            if ql in (st.get("name") or "").lower() or ql in (st.get("username") or "").lower():
                add(uid)
    if len(qd) >= 5:
        for uid in user_data_db:
            if qd in uid:
                add(uid)
    if len(qd) >= 6:                         # উইথড্রে দেওয়া বিকাশ/নগদ/রিচার্জ নম্বর
        for e in withdraw_log:
            if qd in re.sub(r"\D", "", str(e.get("info") or "")):
                add(e.get("u"))
    if len(ql) >= 4:                         # Binance অ্যাড্রেস, জমা দেওয়া জিমেইল/UID/ইউজারনেম
        for e in withdraw_log:
            if ql in str(e.get("info") or "").lower():
                add(e.get("u"))
        for e in activity_log:
            if ql in str(e.get("i") or "").lower():
                add(e.get("u"))
    return hits


def adm_search_result_view(q, ids):
    seg_days = int(sget("active_days") or 7)
    today = bd_now().date()
    lw = ug_last_work_map()
    shown = ids[:10]
    lines = [f"🔎 <b>{len(ids)} জন পাওয়া গেছে</b> — “{esc(q)}”\n"]
    for i, uid in enumerate(shown, 1):
        st = user_data_db.get(str(uid), {})
        icon = "🚫" if uid in blocked_users else UG_ICON[ug_status(uid, lw.get(uid), seg_days, today)]
        un = f" @{esc(st['username'])}" if st.get("username") else ""
        lines.append(f"{i}. {icon}{tag_badges(uid)} <b>{esc(st.get('name') or 'নাম নেই')}</b>{un} · <code>{uid}</code>")
    if len(ids) > len(shown):
        lines.append(f"\n… আরও {len(ids) - len(shown)} জন। আরও নির্দিষ্ট করে লিখলে কমে আসবে।")
    lines.append("\n👆 নম্বরের বাটনে চাপুন, অথবা অন্য কিছু লিখে আবার খুঁজুন")
    nums = [ibtn(str(i), f"adm:u:{uid}") for i, uid in enumerate(shown, 1)]
    rows = [nums[k:k + 5] for k in range(0, len(nums), 5)]
    rows.append([ibtn("👥 সক্রিয়তা", "adm:ug"), ibtn("❌ বন্ধ করুন", "adm:home", RED)])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


# ---- কাজে ফেরানোর / উৎসাহের মেসেজ ----
def ug_build_message(code, st, lang, custom=None):
    full = (st.get("name") or "").strip()
    name = full.split()[0] if full else tr(lang, "nudge_friend")
    if custom:
        return custom.replace("{name}", name)
    text = tr(
        lang, "nudge_active" if code == "a" else "nudge_inactive",
        name=name, price=format_amount(sget("gmail_price")),
    )
    bal = float(st.get("balance", 0) or 0)
    if code == "i" and bal > 0:
        text += "\n\n" + tr(lang, "nudge_balance", balance=format_amount(round(bal, 2)))
    return text


def ug_can_nudge(uid):
    return time.time() - float(user_data_db.get(str(uid), {}).get("nudged_at", 0) or 0) > NUDGE_COOLDOWN


def ug_msg_screen(code):
    seg, days, _, _, _ = ug_segments()
    base = ug_pick(seg, code)
    can = [u for u in base if ug_can_nudge(u)]
    sample = ug_build_message(code, {"name": "রহিম উদ্দিন", "balance": 25}, "bn")
    skipped = len(base) - len(can)
    text = (
        f"📩 <b>{UG_TITLE[code]}দের মেসেজ</b>\n\n"
        f"👥 পাঠানো হবে: <b>{len(can)}</b> জন"
        + (f"  (গত ২৪ ঘণ্টায় পেয়েছে বলে {skipped} জন বাদ)" if skipped else "")
        + "\n\n🔎 নমুনা — প্রত্যেকে নিজের ভাষায়, নিজের নাম বসানো মেসেজ পাবে:\n"
        "━━━━━━━━━━\n" + esc(sample) + "\n━━━━━━━━━━"
    )
    rows = []
    if can:
        rows.append([ibtn(f"🚀 এই মেসেজ পাঠান ({len(can)} জন)", f"adm:ugg:{code}", GREEN)])
    rows.append([ibtn("✏️ নিজের মেসেজ লিখুন", f"adm:ugw:{code}", BLUE)])
    rows.append([ibtn("⬅️ সক্রিয়তা", "adm:ug"), ibtn("🏠 মেইন মেনু", "adm:home")])
    return text, InlineKeyboardMarkup(rows)


async def _ug_send_one(bot, uid, text):
    for _ in range(2):
        try:
            await bot.send_message(chat_id=uid, text=text)
            return "ok"
        except RetryAfter as e:
            ra = e.retry_after
            await asyncio.sleep((ra.total_seconds() if hasattr(ra, "total_seconds") else float(ra)) + 1)
        except Forbidden:
            return "gone"      # ইউজার বট ব্লক করেছে / অ্যাকাউন্ট ডিলিট
        except Exception:
            return "fail"
    return "fail"


async def ug_send_run(application, admin_chat, code, custom=None):
    async with _nudge_lock:
        seg, *_ = ug_segments()
        base = ug_pick(seg, code)
        targets = [u for u in base if ug_can_nudge(u)]
        sent = gone = failed = 0
        for uid in targets:
            st = user_data_db.get(str(uid), {})
            res = await _ug_send_one(
                application.bot, uid, ug_build_message(code, st, st.get("lang", "bn"), custom)
            )
            if res == "ok":
                st["nudged_at"] = time.time()
                sent += 1
            elif res == "gone":
                st["unreachable"] = True
                gone += 1
            else:
                failed += 1
            await asyncio.sleep(0.05)
        save_user_stats()
        try:
            await application.bot.send_message(
                admin_chat,
                f"✅ {UG_TITLE[code]}দের মেসেজ পাঠানো শেষ!\n"
                f"📨 সফল: {sent} জন\n"
                f"📵 বট ব্লক করেছে (এখন থেকে বাদ): {gone} জন\n"
                f"❌ অন্য কারণে ব্যর্থ: {failed} জন\n"
                f"⏭️ ২৪ ঘণ্টার মধ্যে পেয়েছে বলে বাদ: {len(base) - len(targets)} জন",
            )
        except Exception:
            pass


async def touch_user(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """যে ইউজার আগে বট ব্লক করেছিল সে আবার বটে এলে তাকে আবার পৌঁছানো-যায় তালিকায় ফেরায়।"""
    u = update.effective_user
    if not u:
        return
    st = user_data_db.get(str(u.id))
    if st and st.get("unreachable"):
        st.pop("unreachable", None)
        save_user_stats()


async def activity_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    text, markup = ug_overview()
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=markup)


# ============ 🏷️ ইউজার ট্যাগ ও নোট ============
# অ্যাডমিন যেকোনো ইউজারকে ট্যাগ (বিশ্বস্ত / VIP / সন্দেহজনক ...) ও নোট দিয়ে রাখতে পারে।
# ইউজার কার্ড, /info, রিভিউ ও উইথড্র রিকোয়েস্টে এগুলো নিজে থেকে দেখা যায়।
# ডাটা থাকে ইউজারের স্ট্যাটসের ভেতরেই ("tags", "notes"), তাই /backup এ নিজে থেকে চলে আসে।
# কমান্ড: /tag /untag /note /notes /delnote /tags   (প্যানেলে: ইউজার কার্ড > 🏷️ ট্যাগ ও নোট)
TAG_DEFS = {
    "trust": ("⭐", "বিশ্বস্ত", ("trust", "trusted", "ভালো")),
    "vip": ("💎", "VIP", ("vip", "ভিআইপি")),
    "sus": ("🔴", "সন্দেহজনক", ("sus", "suspect", "suspicious", "সন্দেহ")),
    "fake": ("⚠️", "ফেক জমা দিয়েছে", ("fake", "ফেক")),
    "watch": ("👁️", "নজরে রাখুন", ("watch", "নজর", "নজরে")),
    "seller": ("🤝", "সেলার", ("seller", "sell", "বিক্রেতা")),
}
TAG_WARN = ("sus", "fake", "watch")          # এই ট্যাগ থাকলে রিভিউ/উইথড্রে লাল সতর্কতা দেখায়
TAG_CLASH = {"trust": ("sus", "fake"), "sus": ("trust",), "fake": ("trust",)}   # একসাথে থাকতে পারে না
NOTE_MAX = 20            # একজন ইউজারের সর্বোচ্চ নোট
NOTE_LEN = 300           # একটা নোটের সর্বোচ্চ অক্ষর
TAG_PER_PAGE = 10
TAG_ACTS = ("tg", "tgt", "tn", "tnl", "tnx", "tl", "tll", "atrun", "attg", "atr", "atu")


def tag_resolve(word):
    """লেখা (বাংলা/ইংরেজি) থেকে ট্যাগের কী বের করে; না মিললে None।"""
    w = (word or "").strip().lower()
    if not w:
        return None
    for k, (_ic, nm, al) in TAG_DEFS.items():
        if w == k or w == nm.lower() or w in al:
            return k
    return None


def user_tags(uid):
    st = user_data_db.get(str(uid)) or {}
    have = st.get("tags") or []
    return [k for k in TAG_DEFS if k in have]


def user_notes(uid):
    st = user_data_db.get(str(uid)) or {}
    return list(st.get("notes") or [])


def tag_badges(uid):
    """তালিকায় নামের পাশে বসানোর ছোট আইকন (ট্যাগ না থাকলে খালি)।"""
    ks = user_tags(uid)
    return "".join(TAG_DEFS[k][0] for k in ks)


def tag_line(uid):
    ks = user_tags(uid)
    if not ks:
        return ""
    auto = set((user_data_db.get(str(uid)) or {}).get("tag_auto") or [])
    return "🏷️ ট্যাগ: " + ", ".join(
        f"{TAG_DEFS[k][0]} {TAG_DEFS[k][1]}" + (" 🤖" if k in auto else "") for k in ks
    )


def tag_card_block(uid):
    """ইউজার কার্ড ও /info তে দেখানোর অংশ: ট্যাগ + সর্বশেষ নোট।"""
    out = []
    line = tag_line(uid)
    if line:
        out.append(line)
    notes = user_notes(uid)
    if notes:
        out.append(f"📝 নোট ({len(notes)} টি), সর্বশেষ: {esc(notes[-1]['x'][:150])}")
    return "\n".join(out)


def tag_warning(uid):
    """সন্দেহজনক/ফেক/নজরে ট্যাগ থাকলে লাল সতর্কতা; না থাকলে খালি।"""
    ks = [k for k in user_tags(uid) if k in TAG_WARN]
    if not ks:
        return ""
    whys = (user_data_db.get(str(uid)) or {}).get("tag_why") or {}
    names = ", ".join(
        f"{TAG_DEFS[k][0]} {TAG_DEFS[k][1]}" + (f" ({esc(whys[k])})" if whys.get(k) else "") for k in ks
    )
    out = f"🚨 <b>সতর্কতা:</b> এই ইউজারের ট্যাগ — {names}"
    notes = user_notes(uid)
    if notes:
        out += f"\n📝 সর্বশেষ নোট: {esc(notes[-1]['x'][:150])}"
    return out


def tag_alert_block(uid):
    """রিভিউ ও উইথড্র রিকোয়েস্টে দেখানোর অংশ: সতর্কতা থাকলে সেটা, নইলে সাধারণ ট্যাগ/নোট।"""
    return tag_warning(uid) or tag_card_block(uid)


def _st_put(st, key, vals):
    """তালিকা খালি হলে ফিল্ডটাই সরিয়ে দেয় (ডাটা ছোট থাকে)।"""
    if vals:
        st[key] = vals
    else:
        st.pop(key, None)


def tag_set(uid, key, on, manual=True, why=None, save=True):
    """ট্যাগ বসায়/সরায়। বিপরীত ট্যাগ (যেমন বিশ্বস্ত বনাম সন্দেহজনক) থাকলে সেটা সরিয়ে দেয়।
    manual=True (অ্যাডমিনের হাতে): ট্যাগটা 'লক' হয়, অটো সিস্টেম আর এটা ছোঁবে না।
    manual=False (অটো সিস্টেম): ট্যাগ 'tag_auto' এ গোনা হয় আর কারণ (why) সেভ থাকে।"""
    if key not in TAG_DEFS or str(uid) not in user_data_db:
        return False
    st = get_user_stats(uid)
    have = set(st.get("tags") or [])
    auto = set(st.get("tag_auto") or [])
    lock = set(st.get("tag_lock") or [])
    whys = dict(st.get("tag_why") or {})
    if on:
        have.add(key)
        for bad in TAG_CLASH.get(key, ()):
            if bad in have and (manual or bad not in lock):
                have.discard(bad)
                auto.discard(bad)
                whys.pop(bad, None)
    else:
        have.discard(key)
    if manual:
        lock.add(key)
        auto.discard(key)
        whys.pop(key, None)
    elif on:
        auto.add(key)
        if why:
            whys[key] = why
    else:
        auto.discard(key)
        whys.pop(key, None)
    _st_put(st, "tags", [k for k in TAG_DEFS if k in have])
    _st_put(st, "tag_auto", [k for k in TAG_DEFS if k in auto])
    _st_put(st, "tag_lock", [k for k in TAG_DEFS if k in lock])
    _st_put(st, "tag_why", {k: v for k, v in whys.items() if k in have})
    if save:
        save_user_stats()
    return True


def tag_add_note(uid, text):
    """(সফল?, বার্তা) ফেরত দেয়।"""
    text = (text or "").strip()
    if str(uid) not in user_data_db:
        return False, "ইউজার পাওয়া যায়নি।"
    if not text:
        return False, "নোটের লেখা খালি।"
    if len(text) > NOTE_LEN:
        return False, f"নোট অনেক বড় (সর্বোচ্চ {NOTE_LEN} অক্ষর, আপনারটা {len(text)})।"
    st = get_user_stats(uid)
    notes = st.setdefault("notes", [])
    if len(notes) >= NOTE_MAX:
        return False, f"একজনের সর্বোচ্চ {NOTE_MAX} টা নোট রাখা যায়। পুরনো কিছু মুছে আবার দিন।"
    notes.append({"t": bd_now().strftime("%Y-%m-%d %H:%M"), "x": text})
    save_user_stats()
    return True, "ok"


def tag_del_note(uid, idx):
    """idx ১ থেকে শুরু। মুছতে পারলে True।"""
    if str(uid) not in user_data_db:
        return False
    st = get_user_stats(uid)
    notes = st.get("notes") or []
    if not (1 <= idx <= len(notes)):
        return False
    notes.pop(idx - 1)
    st["notes"] = notes
    save_user_stats()
    return True


def tag_notes_text(tid, limit=None):
    notes = user_notes(tid)
    if not notes:
        return "📭 কোনো নোট নেই।"
    start = max(0, len(notes) - limit) if limit else 0
    lines = []
    for i in range(start, len(notes)):
        n = notes[i]
        lines.append(f"<b>{i + 1}.</b> <i>{esc(n.get('t', ''))}</i>\n{esc(n.get('x', ''))}")
    head = f"📝 <b>নোট ({len(notes)} টি)</b>"
    if start:
        head += f" — শেষের {len(notes) - start} টা দেখানো হচ্ছে, সব দেখতে /notes {tid}"
    return head + "\n\n" + "\n\n".join(lines)


def tag_screen(tid):
    st = user_data_db.get(str(tid)) or {}
    have = set(user_tags(tid))
    uname = f" (@{esc(st['username'])})" if st.get("username") else ""
    text = (
        f"🏷️ <b>ট্যাগ ও নোট</b>\n"
        f"👤 {esc(st.get('name') or 'নাম নেই')}{uname}\n🆔 <code>{tid}</code>\n\n"
        f"{tag_line(tid) or '🏷️ কোনো ট্যাগ নেই'}\n"
        f"{tag_auto_info(tid)}\n"
        f"{tag_notes_text(tid, limit=6)}\n\n"
        "👇 ট্যাগে চাপলে বসবে/উঠে যাবে (✅ = বসানো আছে)\n"
        "⚠️ হাতে বসালে/সরালে অটো সিস্টেম ওই ট্যাগ আর ছোঁবে না"
    )
    btns = [
        ibtn(("✅ " if k in have else "") + f"{ic} {nm}", f"adm:tgt:{tid}:{k}", GREEN if k in have else None)
        for k, (ic, nm, _al) in TAG_DEFS.items()
    ]
    rows = [btns[i:i + 2] for i in range(0, len(btns), 2)]
    notes_n = len(user_notes(tid))
    row = [ibtn("📝 নোট যোগ করুন", f"adm:tn:{tid}", BLUE)]
    if notes_n:
        row.append(ibtn(f"🗑️ নোট মুছুন ({notes_n})", f"adm:tnl:{tid}", RED))
    rows.append(row)
    if (user_data_db.get(str(tid)) or {}).get("tag_lock"):
        rows.append([ibtn("🤖 অটোর হাতে ছেড়ে দিন", f"adm:atu:{tid}", BLUE)])
    rows.append([ibtn("⬅️ ইউজার কার্ড", f"adm:u:{tid}"), ibtn("🏠 মেইন মেনু", "adm:home")])
    return text, InlineKeyboardMarkup(rows)


def tag_overview():
    users = user_data_db
    counts = {k: 0 for k in TAG_DEFS}
    with_notes = 0
    for uid, st in users.items():
        for k in (st.get("tags") or []):
            if k in counts:
                counts[k] += 1
        if st.get("notes"):
            with_notes += 1
    lines = ["🏷️ <b>ট্যাগ করা ইউজার</b>\n"]
    for k, (ic, nm, _al) in TAG_DEFS.items():
        lines.append(f"{ic} {nm}: <b>{counts[k]}</b> জন")
    lines.append(f"\n📝 নোট আছে এমন ইউজার: <b>{with_notes}</b> জন")
    lines.append(f"🤖 অটো ট্যাগ: <b>{'চালু ✅' if sget('auto_tag') else 'বন্ধ ❌'}</b> (প্রতি ৩০ মিনিটে নিজে যাচাই করে)")
    lines.append("\n👇 কোন তালিকা দেখতে চান?")
    btns = [
        ibtn(f"{ic} {nm} ({counts[k]})", f"adm:tll:{k}:0")
        for k, (ic, nm, _al) in TAG_DEFS.items()
    ]
    rows = [btns[i:i + 2] for i in range(0, len(btns), 2)]
    rows.append([ibtn("🤖 এখনই অটো যাচাই করুন", "adm:atrun", GREEN)])
    rows.append([
        ibtn(f"🤖 অটো: {'চালু ✅' if sget('auto_tag') else 'বন্ধ ❌'}", "adm:attg"),
        ibtn("📖 নিয়মগুলো", "adm:atr"),
    ])
    rows.append([ibtn("🏠 মেইন মেনু", "adm:home")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def tag_list_page(key, page):
    if key not in TAG_DEFS:
        return tag_overview()
    ic, nm, _al = TAG_DEFS[key]
    ids = [int(uid) for uid, st in user_data_db.items() if key in (st.get("tags") or [])]
    ids.sort(key=lambda u: float((user_data_db.get(str(u)) or {}).get("balance", 0) or 0), reverse=True)
    pages = max(1, -(-len(ids) // TAG_PER_PAGE))
    page = max(0, min(page, pages - 1))
    chunk = ids[page * TAG_PER_PAGE:(page + 1) * TAG_PER_PAGE]
    lines = [f"{ic} <b>{nm}</b> — {len(ids)} জন  (পাতা {page + 1}/{pages})\n"]
    if not chunk:
        lines.append("কেউ নেই।")
    for i, uid in enumerate(chunk, 1):
        st = user_data_db.get(str(uid), {})
        un = f" @{esc(st['username'])}" if st.get("username") else ""
        blk = " 🚫" if uid in blocked_users else ""
        lines.append(
            f"{i}. <b>{esc(st.get('name') or 'নাম নেই')}</b>{un}{blk} · <code>{uid}</code>\n"
            f"     💰 {adm_num(st.get('balance', 0))} টাকা · ✅ {st.get('completed', 0)}"
        )
    nums = [ibtn(str(i), f"adm:u:{uid}") for i, uid in enumerate(chunk, 1)]
    rows = [nums[k:k + 5] for k in range(0, len(nums), 5)]
    nav = []
    if page > 0:
        nav.append(ibtn("⬅️ আগে", f"adm:tll:{key}:{page - 1}"))
    if page < pages - 1:
        nav.append(ibtn("পরে ➡️", f"adm:tll:{key}:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([ibtn("🏷️ সব ট্যাগ", "adm:tl"), ibtn("🏠 মেইন মেনু", "adm:home")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def tag_callback(query, context, parts):
    act = parts[1]
    arg = parts[2] if len(parts) > 2 else ""
    if act == "tl":
        adm_clear(context)
        text, markup = tag_overview()
        await _adm_show(query, text, markup)
        return
    if act == "tll":
        page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
        text, markup = tag_list_page(arg, page)
        await _adm_show(query, text, markup)
        return
    if act == "atrun":
        res = auto_tag_run()
        text, markup = at_summary(res, manual=True)
        await _adm_show(query, text, markup)
        return
    if act == "attg":
        settings["auto_tag"] = not bool(sget("auto_tag"))
        save_settings()
        text, markup = tag_overview()
        await _adm_show(query, text, markup)
        return
    if act == "atr":
        await _adm_show(query, at_rules_text(), adm_back_markup([[ibtn("🏷️ ট্যাগ তালিকা", "adm:tl")]]))
        return
    if not arg.lstrip("-").isdigit() or str(int(arg)) not in user_data_db:
        await _adm_show(query, "⚠️ ইউজার পাওয়া যায়নি।", adm_back_markup())
        return
    tid = int(arg)
    if act == "atu":
        at_handover(tid)
        text, markup = tag_screen(tid)
        await _adm_show(query, "🤖 এই ইউজারের ট্যাগ এখন অটো সিস্টেম ঠিক করবে।\n\n" + text, markup)
    elif act == "tg":
        adm_clear(context)
        text, markup = tag_screen(tid)
        await _adm_show(query, text, markup)
    elif act == "tgt":
        key = parts[3] if len(parts) > 3 else ""
        if key in TAG_DEFS:
            tag_set(tid, key, key not in user_tags(tid))
        text, markup = tag_screen(tid)
        await _adm_show(query, text, markup)
    elif act == "tn":
        adm_set_wait(context, "unote", uid=tid)
        await _adm_show(
            query,
            f"📝 <b>নোট লিখুন</b>\n🆔 <code>{tid}</code>\n\n"
            f"যা মনে রাখতে চান লিখে পাঠান (সর্বোচ্চ {NOTE_LEN} অক্ষর):",
            InlineKeyboardMarkup([[ibtn("❌ বাতিল", f"adm:tg:{tid}", RED)]]),
        )
    elif act == "tnl":
        notes = user_notes(tid)
        if not notes:
            text, markup = tag_screen(tid)
            await _adm_show(query, text, markup)
            return
        nums = [ibtn(f"🗑️ {i}", f"adm:tnx:{tid}:{i}", RED) for i in range(1, len(notes) + 1)]
        rows = [nums[k:k + 5] for k in range(0, len(nums), 5)]
        rows.append([ibtn("⬅️ ফিরে যান", f"adm:tg:{tid}")])
        await _adm_show(
            query, tag_notes_text(tid) + "\n\n👇 যে নম্বরের নোট মুছতে চান তাতে চাপুন",
            InlineKeyboardMarkup(rows),
        )
    elif act == "tnx":
        idx = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
        tag_del_note(tid, idx)
        text, markup = tag_screen(tid)
        await _adm_show(query, "🗑️ নোট মুছে ফেলা হয়েছে।\n\n" + text, markup)


# ---- কমান্ড ----
TAG_HELP = (
    "🏷️ <b>ট্যাগ ও নোট</b>\n\n"
    "• <code>/tag [আইডি বা @ইউজারনেম]</code> — ট্যাগ/নোটের স্ক্রিন\n"
    "• <code>/tag [আইডি] [ট্যাগ...]</code> — ট্যাগ বসান (একসাথে একাধিকও চলবে)\n"
    "• <code>/untag [আইডি] [ট্যাগ...]</code> — ট্যাগ সরান\n"
    "• <code>/note [আইডি] [লেখা]</code> — নোট যোগ\n"
    "• <code>/notes [আইডি]</code> — সব নোট দেখুন\n"
    "• <code>/delnote [আইডি] [নম্বর]</code> — নোট মুছুন\n"
    "• <code>/tags</code> বা <code>/tags [ট্যাগ]</code> — ট্যাগ অনুযায়ী ইউজার তালিকা\n\n"
    "ট্যাগের নাম: " + ", ".join(f"{ic} {k}" for k, (ic, _nm, _al) in TAG_DEFS.items())
    + "\n(বাংলা নামেও চলবে, যেমন: <code>/tag 12345 সন্দেহ</code>)"
)


def _tag_target(args):
    """প্রথম আর্গুমেন্ট (আইডি/@ইউজারনেম) থেকে ইউজার আইডি বের করে।"""
    if not args:
        return None
    return adm_find_user(args[0])


async def tag_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    args = context.args or []
    if not args:
        await update.message.reply_text(TAG_HELP, parse_mode="HTML")
        return
    tid = _tag_target(args)
    if tid is None:
        await update.message.reply_text("⚠️ এই আইডি/ইউজারনেম দিয়ে কোনো ইউজার পাওয়া যায়নি।")
        return
    if len(args) == 1:
        text, markup = tag_screen(tid)
        await update.message.reply_text(text, parse_mode="HTML", reply_markup=markup)
        return
    done, bad = [], []
    for w in args[1:]:
        k = tag_resolve(w)
        if k and tag_set(tid, k, True):
            done.append(f"{TAG_DEFS[k][0]} {TAG_DEFS[k][1]}")
        else:
            bad.append(w)
    msg = ""
    if done:
        msg += "✅ ট্যাগ বসেছে: " + ", ".join(done) + "\n"
    if bad:
        msg += "⚠️ চেনা যায়নি: " + ", ".join(esc(b) for b in bad) + "\n"
    text, markup = tag_screen(tid)
    await update.message.reply_text(msg + "\n" + text, parse_mode="HTML", reply_markup=markup)


async def untag_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    args = context.args or []
    if len(args) < 2:
        await update.message.reply_text("ব্যবহার: /untag [আইডি] [ট্যাগ]\nউদাহরণ: /untag 12345 সন্দেহ")
        return
    tid = _tag_target(args)
    if tid is None:
        await update.message.reply_text("⚠️ এই আইডি/ইউজারনেম দিয়ে কোনো ইউজার পাওয়া যায়নি।")
        return
    done, bad = [], []
    for w in args[1:]:
        k = tag_resolve(w)
        if k and tag_set(tid, k, False):
            done.append(f"{TAG_DEFS[k][0]} {TAG_DEFS[k][1]}")
        else:
            bad.append(w)
    msg = ""
    if done:
        msg += "✅ ট্যাগ সরানো হয়েছে: " + ", ".join(done) + "\n"
    if bad:
        msg += "⚠️ চেনা যায়নি: " + ", ".join(esc(b) for b in bad) + "\n"
    text, markup = tag_screen(tid)
    await update.message.reply_text(msg + "\n" + text, parse_mode="HTML", reply_markup=markup)


async def note_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    args = context.args or []
    if len(args) < 2:
        await update.message.reply_text("ব্যবহার: /note [আইডি বা @ইউজারনেম] [নোটের লেখা]")
        return
    tid = _tag_target(args)
    if tid is None:
        await update.message.reply_text("⚠️ এই আইডি/ইউজারনেম দিয়ে কোনো ইউজার পাওয়া যায়নি।")
        return
    ok, why = tag_add_note(tid, " ".join(args[1:]))
    if not ok:
        await update.message.reply_text(f"⚠️ {why}")
        return
    text, markup = tag_screen(tid)
    await update.message.reply_text("✅ নোট যোগ হয়েছে।\n\n" + text, parse_mode="HTML", reply_markup=markup)


async def notes_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    tid = _tag_target(context.args or [])
    if tid is None:
        await update.message.reply_text("ব্যবহার: /notes [আইডি বা @ইউজারনেম]")
        return
    st = user_data_db.get(str(tid)) or {}
    head = f"👤 {esc(st.get('name') or 'নাম নেই')} (<code>{tid}</code>)\n{tag_line(tid)}\n\n"
    await update.message.reply_text(head + tag_notes_text(tid), parse_mode="HTML")


async def delnote_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    args = context.args or []
    tid = _tag_target(args)
    if tid is None or len(args) < 2 or not args[1].isdigit():
        await update.message.reply_text("ব্যবহার: /delnote [আইডি] [নোটের নম্বর]\n(নম্বর দেখতে /notes [আইডি])")
        return
    if tag_del_note(tid, int(args[1])):
        await update.message.reply_text("🗑️ নোট মুছে ফেলা হয়েছে।\n\n" + tag_notes_text(tid), parse_mode="HTML")
    else:
        await update.message.reply_text("⚠️ এই নম্বরের নোট পাওয়া যায়নি।")


async def tags_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    args = context.args or []
    if args:
        k = tag_resolve(args[0])
        if k:
            text, markup = tag_list_page(k, 0)
            await update.message.reply_text(text, parse_mode="HTML", reply_markup=markup)
            return
    text, markup = tag_overview()
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=markup)


# ============ 🤖 অটো ট্যাগ (বট নিজে ইউজার যাচাই করে ট্যাগ বসায়) ============
# প্রতি ৩০ মিনিটে (আর কেউ উইথড্র চাইলে তখনই) সবার কাজের রেকর্ড দেখে ট্যাগ ঠিক করে:
#   ⚠️ ফেক জমা / 🔴 সন্দেহজনক / 👁️ নজরে রাখুন  — রিজেক্ট রেট, অনুমোদনের পরে নষ্ট, ডুপ্লিকেট জমা,
#                                                 একই উইথড্র নম্বর একাধিক ইউজারের — এসব দেখে
#   ⭐ বিশ্বস্ত / 💎 VIP                          — অনেক কাজ, প্রায় রিজেক্টই নেই, কোনো ফ্রড চিহ্ন নেই
# অ্যাডমিন যে ট্যাগ নিজে হাতে বসিয়েছেন/সরিয়েছেন সেটা অটো কখনো বদলায় না।
# ট্যাগ সব সময় বদলানো যায়: নিয়ম নিচের AT তালিকায় (সংখ্যা বদলালেই হবে)।
AT_KEYS = ("fake", "sus", "watch", "trust", "vip")    # অটো যেসব ট্যাগ সামলায় (🤝 সেলার শুধু হাতে)
AT_INTERVAL = 1800                                    # কত সেকেন্ড পরপর যাচাই (৩০ মিনিট)
AT = {
    "fake_min": 5, "fake_rate": 0.60,   # কমপক্ষে ৫ টা নিষ্পত্তি হয়ে ৬০%+ রিজেক্ট/নষ্ট → ফেক
    "fake_late": 2,                     # অনুমোদনের পরে ২ টা নষ্ট ধরা পড়লে → ফেক
    "fake_dup": 3,                      # ৩ বার ডুপ্লিকেট জমা → ফেক
    "sus_min": 3, "sus_rate": 0.40,     # কমপক্ষে ৩ টা নিষ্পত্তি হয়ে ৪০%+ রিজেক্ট → সন্দেহজনক
    "sus_keep": 0.30,                   # একবার সন্দেহজনক হলে ৩০% এর নিচে নামলে তবেই ছাড়া পাবে
    "sus_dup": 2,                       # ২ বার ডুপ্লিকেট জমা → সন্দেহজনক
    "watch_min": 4, "watch_rate": 0.25, "watch_keep": 0.18,   # ২৫%+ রিজেক্ট → নজরে রাখুন
    "trust_min": 10, "trust_rate": 0.05, "trust_keep": 0.10,  # ১০+ কাজ, ৫% এর কম রিজেক্ট → বিশ্বস্ত
    "vip_ok": 40, "vip_rate": 0.03, "vip_keep_ok": 30, "vip_keep_rate": 0.06,   # ৪০+ ঠিক কাজ → VIP
}


def at_zero():
    return {"ok": 0, "bad": 0, "late": 0, "pend": 0, "dup": 0, "shared": False}


def at_metrics_all():
    """সব ইউজারের কাজের রেকর্ড এক পাসে গুনে ফেলে: {uid: {ok, bad, late, pend, dup, shared}}"""
    m = {}
    for e in activity_log:
        u = e.get("u")
        if u is None:
            continue
        r = m.setdefault(u, at_zero())
        s = e.get("s")
        if s == "ok":
            r["ok"] += 1
        elif s == "bad":
            r["bad"] += 1
        elif s == "late":
            r["late"] += 1
        elif s == "pending":
            r["pend"] += 1
        if e.get("x"):
            r["dup"] += 1
    owners = {}
    for e in withdraw_log:
        k = norm_wd_info(e.get("info"))
        if len(k) >= 5:
            owners.setdefault(k, set()).add(e.get("u"))
    for users in owners.values():
        if len(users) >= 2:
            for u in users:
                if u is not None:
                    m.setdefault(u, at_zero())["shared"] = True
    return m


def at_classify(r, had):
    """r = কাজের হিসাব, had = এখন অটোর বসানো ট্যাগগুলো (ঘনঘন ওঠানামা ঠেকাতে সহজ শর্তে ধরে রাখে)।
    ফেরত: {ট্যাগ: কারণ}"""
    ok, bad, late, dup = r["ok"], r["bad"], r["late"], r["dup"]
    settled = ok + bad + late
    badn = bad + late
    rate = (badn / settled) if settled else 0.0
    pct = int(round(rate * 100))
    rate_txt = f"রিজেক্ট রেট {pct}% ({badn}/{settled})"
    late_txt = f"অনুমোদনের পরে নষ্ট ধরা পড়েছে {late} টি"
    dup_txt = f"ডুপ্লিকেট জমা {dup} বার"
    want = {}
    if settled >= AT["fake_min"] and rate >= AT["fake_rate"]:
        want["fake"] = rate_txt
    elif late >= AT["fake_late"]:
        want["fake"] = late_txt
    elif dup >= AT["fake_dup"]:
        want["fake"] = dup_txt
    elif (settled >= AT["sus_min"] and rate >= AT["sus_rate"]) or (
        "sus" in had and settled >= AT["sus_min"] and rate >= AT["sus_keep"]
    ):
        want["sus"] = rate_txt
    elif late >= 1:
        want["sus"] = late_txt
    elif r.get("shared"):
        want["sus"] = "একই উইথড্র নম্বর একাধিক ইউজার ব্যবহার করেছে"
    elif dup >= AT["sus_dup"]:
        want["sus"] = dup_txt
    elif (settled >= AT["watch_min"] and rate >= AT["watch_rate"]) or (
        "watch" in had and settled >= AT["watch_min"] and rate >= AT["watch_keep"]
    ):
        want["watch"] = rate_txt
    if want:
        return want            # খারাপ চিহ্ন থাকলে বিশ্বস্ত/VIP কখনো না
    had_trust = "trust" in had
    clean = late == 0 and not r.get("shared") and dup <= (1 if had_trust else 0)
    if clean and settled >= AT["trust_min"] and rate <= (AT["trust_keep"] if had_trust else AT["trust_rate"]):
        want["trust"] = f"{ok} টি কাজ ঠিক, রিজেক্ট রেট মাত্র {pct}%"
        need_ok = AT["vip_keep_ok"] if "vip" in had else AT["vip_ok"]
        need_rate = AT["vip_keep_rate"] if "vip" in had else AT["vip_rate"]
        if ok >= need_ok and rate <= need_rate:
            want["vip"] = f"{ok} টি কাজ অনুমোদিত, রিজেক্ট রেট {pct}%"
    return want


def at_apply_user(uid, r, save=True):
    """একজনের ট্যাগ ঠিক করে। ফেরত: [("add"|"del"|"upd", ট্যাগ), ...]"""
    st = user_data_db.get(str(uid))
    if not st:
        return []
    lock = set(st.get("tag_lock") or [])
    want = at_classify(r, set(st.get("tag_auto") or []) & set(st.get("tags") or []))
    changes = []
    for k in AT_KEYS:
        cur = set(st.get("tags") or [])
        auto = set(st.get("tag_auto") or [])
        if k in want:
            if k in lock:
                continue                       # অ্যাডমিন নিজে ঠিক করেছে, ছোঁয়া নিষেধ
            if k in cur:
                if k in auto and (st.get("tag_why") or {}).get(k) != want[k]:
                    st.setdefault("tag_why", {})[k] = want[k]   # শুধু কারণের সংখ্যা হালনাগাদ
                    changes.append(("upd", k))
                continue
            if any(b in cur and b in lock for b in TAG_CLASH.get(k, ())):
                continue                       # অ্যাডমিনের হাতে বসানো উল্টো ট্যাগ আছে
            if tag_set(uid, k, True, manual=False, why=want[k], save=False):
                changes.append(("add", k))
        elif k in cur and k in auto and k not in lock:
            tag_set(uid, k, False, manual=False, save=False)
            changes.append(("del", k))
    if changes and save:
        save_user_stats()
    return changes


def auto_tag_run():
    """সবাইকে যাচাই করে ট্যাগ বসায়/সরায়। ব্লক করা ইউজার বাদ।"""
    metrics = at_metrics_all()
    res = {"checked": 0, "add": {k: [] for k in AT_KEYS}, "del": {k: [] for k in AT_KEYS}}
    dirty = False
    for uid_s in list(user_data_db.keys()):
        try:
            uid = int(uid_s)
        except ValueError:
            continue
        if uid in blocked_users:
            continue
        res["checked"] += 1
        for kind, k in at_apply_user(uid, metrics.get(uid) or at_zero(), save=False):
            dirty = True
            if kind in ("add", "del"):
                res[kind][k].append(uid)
    if dirty:
        save_user_stats()
    return res


def auto_tag_one(uid, force=False):
    """একজনকে এখনই যাচাই (যেমন উইথড্র চাওয়ার মুহূর্তে, যাতে ট্যাগ একদম টাটকা থাকে)।"""
    try:
        if not force and not bool(sget("auto_tag")):
            return
        if str(uid) not in user_data_db or (uid in blocked_users and not force):
            return
        at_apply_user(uid, at_metrics_all().get(uid) or at_zero())
    except Exception as e:
        logging.warning("auto_tag_one failed for %s: %s", uid, e)


def at_handover(uid):
    """অ্যাডমিনের লক খুলে এই ইউজারের ট্যাগ আবার অটোর হাতে দেয় (🤝 সেলার হাতেই থাকে)।"""
    st = user_data_db.get(str(uid))
    if not st:
        return
    auto = set(st.get("tag_auto") or []) | {k for k in (st.get("tags") or []) if k in AT_KEYS}
    _st_put(st, "tag_auto", [k for k in TAG_DEFS if k in auto])
    st.pop("tag_lock", None)
    save_user_stats()
    auto_tag_one(uid, force=True)


def tag_auto_info(uid):
    """ট্যাগ স্ক্রিনে: অটো ট্যাগের কারণ আর হাতে-ঠিক-করা ট্যাগের তালিকা (না থাকলে খালি)।"""
    st = user_data_db.get(str(uid)) or {}
    auto = set(st.get("tag_auto") or [])
    whys = st.get("tag_why") or {}
    out = []
    rows = [f"   {TAG_DEFS[k][0]} {esc(whys[k])}" for k in user_tags(uid) if k in auto and whys.get(k)]
    if rows:
        out.append("🤖 <b>অটো ট্যাগের কারণ:</b>\n" + "\n".join(rows))
    lock = [k for k in TAG_DEFS if k in (st.get("tag_lock") or [])]
    if lock:
        out.append("🔒 হাতে ঠিক করা (অটো ছোঁবে না): " + " ".join(TAG_DEFS[k][0] for k in lock))
    return ("\n".join(out) + "\n") if out else ""


def _at_who(uid):
    st = user_data_db.get(str(uid)) or {}
    return esc(st.get("name") or "নাম নেই")


def at_summary(res, manual=False):
    lines = ["🤖 <b>অটো ট্যাগ রিপোর্ট</b>", f"🔍 যাচাই করা হয়েছে: <b>{res['checked']}</b> জন\n"]
    changed = False
    for k in AT_KEYS:
        a, d = len(res["add"][k]), len(res["del"][k])
        if a or d:
            changed = True
            ic, nm, _al = TAG_DEFS[k]
            lines.append(f"{ic} {nm}: " + (f"<b>+{a}</b> নতুন" if a else "") + (" · " if a and d else "")
                         + (f"<b>−{d}</b> সরানো" if d else ""))
    if not changed:
        lines.append("✅ নতুন কোনো পরিবর্তন নেই।" if manual else "")
    shown = []
    for k in ("fake", "sus", "watch"):
        for uid in res["add"][k]:
            shown.append((k, uid))
    if shown:
        lines.append("\n🚨 <b>নতুন সতর্কতা:</b>")
        for k, uid in shown[:10]:
            why = ((user_data_db.get(str(uid)) or {}).get("tag_why") or {}).get(k, "")
            lines.append(f"• {TAG_DEFS[k][0]} <b>{_at_who(uid)}</b> <code>{uid}</code> — {esc(why)}")
        if len(shown) > 10:
            lines.append(f"… আরও {len(shown) - 10} জন (🏷️ ট্যাগ তালিকায় দেখুন)")
    btns = [ibtn(f"👤 {(_at_who(uid))[:14]}", f"adm:u:{uid}", RED) for _k, uid in shown[:6]]
    rows = [btns[i:i + 2] for i in range(0, len(btns), 2)]
    rows.append([ibtn("🏷️ ট্যাগ তালিকা", "adm:tl"), ibtn("🏠 মেইন মেনু", "adm:home")])
    return "\n".join(x for x in lines if x is not None), InlineKeyboardMarkup(rows)


def at_rules_text():
    p = lambda x: int(round(x * 100))
    return (
        "📖 <b>অটো ট্যাগের নিয়ম</b>\n\n"
        f"⚠️ <b>ফেক জমা</b> — {AT['fake_min']}+ কাজে {p(AT['fake_rate'])}%+ রিজেক্ট, "
        f"বা অনুমোদনের পরে {AT['fake_late']} টা নষ্ট, বা {AT['fake_dup']} বার ডুপ্লিকেট জমা\n"
        f"🔴 <b>সন্দেহজনক</b> — {AT['sus_min']}+ কাজে {p(AT['sus_rate'])}%+ রিজেক্ট, বা ১ টা পরে-নষ্ট, "
        f"বা একই উইথড্র নম্বর একাধিক ইউজারের, বা {AT['sus_dup']} বার ডুপ্লিকেট জমা\n"
        f"👁️ <b>নজরে রাখুন</b> — {AT['watch_min']}+ কাজে {p(AT['watch_rate'])}%+ রিজেক্ট\n"
        f"⭐ <b>বিশ্বস্ত</b> — {AT['trust_min']}+ কাজ, রিজেক্ট {p(AT['trust_rate'])}% এর বেশি নয়, "
        "কোনো ফ্রড চিহ্ন নেই\n"
        f"💎 <b>VIP</b> — বিশ্বস্ত + {AT['vip_ok']}+ অনুমোদিত কাজ, রিজেক্ট {p(AT['vip_rate'])}% এর বেশি নয়\n\n"
        "• খারাপ চিহ্ন থাকলে কেউ বিশ্বস্ত/VIP পাবে না\n"
        "• ভালো/খারাপ উঠে-নামে একটু সহজ শর্তে (যেমন বিশ্বস্ত থেকে রিজেক্ট ১০% এর বেশি হলে তবেই নামবে), "
        "যাতে ঘনঘন বদলে না যায়\n"
        "• আপনি যে ট্যাগ হাতে বসিয়েছেন/সরিয়েছেন, অটো সেটা কখনো বদলাবে না\n"
        "• ব্লক করা ইউজারকে অটো যাচাই করে না\n"
        "• নতুন কেউ সন্দেহজনক/ফেক হলে আপনাকে নিজে থেকে মেসেজ আসবে"
    )


async def auto_tag_loop(application):
    """প্রতি ৩০ মিনিটে সবাইকে যাচাই করে; নতুন খারাপ ট্যাগ বসলে অ্যাডমিনকে জানায়।"""
    await asyncio.sleep(90)
    while True:
        try:
            if bool(sget("auto_tag")):
                res = auto_tag_run()
                fresh = sum(len(res["add"][k]) for k in ("fake", "sus", "watch"))
                if fresh and bool(sget("auto_tag_notify")):
                    text, markup = at_summary(res)
                    await application.bot.send_message(ADMIN_ID, text, parse_mode="HTML", reply_markup=markup)
        except Exception as e:
            logging.warning("Auto tag failed: %s", e)
        await asyncio.sleep(AT_INTERVAL)


async def autotag_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/autotag — অবস্থা ও নিয়ম | /autotag run — এখনই যাচাই | /autotag on / off"""
    if update.effective_user.id != ADMIN_ID:
        return
    a = (context.args[0].strip().lower() if context.args else "")
    if a in ("on", "off"):
        settings["auto_tag"] = (a == "on")
        save_settings()
        await update.message.reply_text(f"🤖 অটো ট্যাগ এখন {'চালু ✅' if a == 'on' else 'বন্ধ ❌'}")
        return
    if a == "run":
        text, markup = at_summary(auto_tag_run(), manual=True)
        await update.message.reply_text(text, parse_mode="HTML", reply_markup=markup)
        return
    head = f"🤖 অটো ট্যাগ: <b>{'চালু ✅' if sget('auto_tag') else 'বন্ধ ❌'}</b>\n\n"
    await update.message.reply_text(
        head + at_rules_text() + "\n\n<code>/autotag run</code> — এখনই যাচাই\n"
        "<code>/autotag on</code> / <code>/autotag off</code>",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup([[ibtn("🤖 এখনই যাচাই করুন", "adm:atrun", GREEN)]]),
    )


ADM_EXTRA_ACTS = ("rv", "rvu", "rvf", "rvc", "rvg", "rvl", "rvlg", "fr", "frt", "dr", "ug", "ugl", "ugt", "ugm", "ugg", "ugw", "ugc") + TAG_ACTS


async def adm_extra_callback(query, context, parts):
    act = parts[1]
    if act in TAG_ACTS:
        await tag_callback(query, context, parts)
        return
    if act in ("rv", "rvl"):
        context.bot_data.pop("uid_job", None)
    if act in ("rv", "rvl") and (context.user_data.get("adm") or {}).get("mode") == "uidlist":
        adm_clear(context)
    if act == "rvl" and len(parts) > 2 and parts[2] in ("a", "x"):
        adm_set_wait(context, "uidlist", approve=parts[2] == "a", uids=[])
        await _adm_show(
            query,
            f"🆔 <b>{'✅ সম্পূর্ণ' if parts[2] == 'a' else '❌ রিজেক্ট'} করার ফেসবুক UID লিস্ট পাঠান</b>\n\n"
            "প্রতি লাইনে একটা UID। অনেক বেশি হলে .txt ফাইল দিন।\n"
            "আগে যাচাইয়ের ফল দেখাবে, আপনি কনফার্ম না করলে কিছু হবে না।",
            adm_cancel_markup(),
        )
    elif act == "rvlg":
        job = context.bot_data.get("uid_job")
        if not job or len(parts) < 3 or job["token"] != parts[2] or time.time() - job["ts"] > ADM_WAIT_TTL:
            await _adm_show(query, "⚠️ এই প্রিভিউ পুরনো। লিস্ট আবার দিন।", adm_back_markup([[ibtn("📥 বাল্ক মেনু", "adm:rv")]]))
            return
        if _bulk_lock.locked():
            await _adm_show(query, "⏳ আগের বাল্ক কাজ চলছে। শেষ হলে লিস্ট আবার দিন।", adm_back_markup())
            return
        context.bot_data.pop("uid_job", None)
        adm_clear(context)
        await _adm_show(query, f"⏳ {len(job['uids'])} টি জমার কাজ শুরু হয়েছে। শেষ হলে জানাব।", adm_back_markup())
        context.application.create_task(uid_job_run(context.application, query.message.chat_id, job))
    elif act == "rv":
        text, markup = bulk_overview()
        await _adm_show(query, text, markup)
    elif act == "rvu":
        page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        text, markup = bulk_users_page(page)
        await _adm_show(query, text, markup)
    elif act == "rvf":
        text, markup = bulk_flagged_text()
        await _adm_show(query, text, markup)
    elif act == "rvc" and len(parts) > 3 and parts[2] in ("a", "x"):
        text, markup = bulk_confirm(parts[2], parts[3])
        await _adm_show(query, text, markup)
    elif act == "rvg" and len(parts) > 3 and parts[2] in ("a", "x"):
        if _bulk_lock.locked():
            await _adm_show(query, "⏳ আগের বাল্ক কাজ এখনও চলছে। শেষ হলে জানাব।", adm_back_markup())
            return
        es = bulk_scope(parts[3], parts[2] == "a")
        if not es:
            await _adm_show(query, "📭 এখন কিছু নেই (হয়তো আগেই নিষ্পত্তি হয়েছে)।", adm_back_markup([[ibtn("📥 বাল্ক মেনু", "adm:rv")]]))
            return
        await _adm_show(
            query, f"⏳ {len(es)} টি জমার কাজ শুরু হয়েছে। শেষ হলে এখানে জানাব।", adm_back_markup()
        )
        context.application.create_task(bulk_job(context.application, query.message.chat_id, parts[2], parts[3]))
    elif act == "fr":
        text, markup = fraud_panel()
        await _adm_show(query, text, markup)
    elif act == "frt":
        settings["dup_guard"] = not bool(sget("dup_guard"))
        save_settings()
        text, markup = fraud_panel()
        await _adm_show(query, text, markup)
    elif act == "dr":
        settings["daily_report"] = not bool(sget("daily_report"))
        save_settings()
        await _adm_show(query, adm_home_text(), adm_home_markup())
    elif act == "ug":
        adm_clear(context)
        text, markup = ug_overview()
        await _adm_show(query, text, markup)
    elif act == "ugl":
        code = parts[2] if len(parts) > 2 else "a"
        page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
        text, markup = ug_list_page(code, page)
        await _adm_show(query, text, markup)
    elif act == "ugt":
        cur = int(sget("active_days") or 7)
        settings["active_days"] = UG_DAY_CHOICES[(UG_DAY_CHOICES.index(cur) + 1) % len(UG_DAY_CHOICES)] \
            if cur in UG_DAY_CHOICES else 7
        save_settings()
        text, markup = ug_overview()
        await _adm_show(query, text, markup)
    elif act == "ugm" and len(parts) > 2 and parts[2] in ("a", "i"):
        adm_clear(context)
        text, markup = ug_msg_screen(parts[2])
        await _adm_show(query, text, markup)
    elif act == "ugg" and len(parts) > 2 and parts[2] in ("a", "i"):
        if _nudge_lock.locked():
            await _adm_show(query, "⏳ আগের মেসেজ পাঠানো এখনও চলছে। শেষ হলে জানাব।", adm_back_markup())
            return
        await _adm_show(query, "⏳ মেসেজ পাঠানো শুরু হয়েছে, শেষ হলে এখানে জানাব।", adm_back_markup([[ibtn("⬅️ সক্রিয়তা", "adm:ug")]]))
        context.application.create_task(ug_send_run(context.application, query.message.chat_id, parts[2]))
    elif act == "ugw" and len(parts) > 2 and parts[2] in ("a", "i"):
        adm_set_wait(context, "ugtext", code=parts[2])
        await _adm_show(
            query,
            f"✏️ <b>{UG_TITLE[parts[2]]}দের নিজের মেসেজ</b>\n\nযা পাঠাতে চান লিখে পাঠান। "
            "লেখার মধ্যে <code>{name}</code> লিখলে প্রতিজনের নাম বসে যাবে।",
            InlineKeyboardMarkup([[ibtn("❌ বাতিল", f"adm:ugm:{parts[2]}", RED)]]),
        )
    elif act == "ugc" and len(parts) > 2 and parts[2] in ("a", "i"):
        st = context.user_data.get("adm") or {}
        if st.get("mode") != "ug_confirm" or st.get("code") != parts[2] or not st.get("text"):
            await _adm_show(query, "⚠️ পাঠানোর মতো মেসেজ নেই। আবার চেষ্টা করুন।", adm_back_markup([[ibtn("⬅️ সক্রিয়তা", "adm:ug")]]))
            return
        if _nudge_lock.locked():
            await _adm_show(query, "⏳ আগের মেসেজ পাঠানো এখনও চলছে। শেষ হলে জানাব।", adm_back_markup())
            return
        custom = st["text"]
        adm_clear(context)
        await _adm_show(query, "⏳ মেসেজ পাঠানো শুরু হয়েছে, শেষ হলে এখানে জানাব।", adm_back_markup([[ibtn("⬅️ সক্রিয়তা", "adm:ug")]]))
        context.application.create_task(ug_send_run(context.application, query.message.chat_id, parts[2], custom))


# ============ 🛠️ অ্যাডমিন প্যানেল (/admin) ============
# সব কাজ বাটন দিয়ে: পরিসংখ্যান, ইউজার ম্যানেজ, ব্রডকাস্ট, দাম/সেটিং, কাজ যোগ, রিপোর্ট, ব্যাকআপ।
# আগের সব কমান্ড (/add, /cut, /block ইত্যাদি) আগের মতোই কাজ করবে।
ADM_WAIT_TTL = 600  # লেখা চাওয়ার পর ১০ মিনিটের মধ্যে না লিখলে অবস্থা নিজে থেকে বাতিল


def adm_set_wait(context, mode, **extra):
    context.user_data["adm"] = {"mode": mode, "ts": time.time(), **extra}


def adm_clear(context):
    context.user_data.pop("adm", None)
    context.user_data.pop("nx", None)


def adm_num(x):
    try:
        x = float(x)
    except Exception:
        return 0
    return int(x) if x == int(x) else round(x, 2)


def adm_home_text():
    users = load_registered_users()
    _today = bd_now().strftime("%Y-%m-%d")
    _td = [e for e in activity_log if e["d"] == _today]
    _wp = [e for e in withdraw_log if e["st"] == "pending"]
    _sg = ug_segments()[0]
    return (
        "🛠️ <b>অ্যাডমিন প্যানেল</b>\n\n"
        f"🧑‍💻 আজ কাজ করেছে: <b>{len(set(e['u'] for e in _td))}</b> জন  |  অ্যাকাউন্ট: <b>{len(_td)}</b> টি\n"
        f"💸 অপেক্ষায় উইথড্র: <b>{len(_wp)}</b> টি ({adm_num(sum(float(e['a']) for e in _wp))} টাকা)\n\n"
        f"👥 ইউজার: <b>{len(users)}</b> জন  |  🚫 ব্লক: <b>{len(blocked_users)}</b> জন\n"
        f"🟢 সক্রিয়: <b>{len(_sg['a'])}</b>  |  🔴 নিষ্ক্রিয়: <b>{len(_sg['d']) + len(_sg['n'])}</b>\n"
        f"📧 জিমেইল কাজ: <b>{len(gmail_tasks)}</b>  |  📘 ফেসবুক স্টক: <b>{len(fb_accounts)}</b>  |  "
        f"📷 ইনস্টাগ্রাম: <b>{len(instagram_tasks)}</b>\n\n"
        "👇 যেটা করতে চান সেটার বাটনে চাপ দিন"
    )


def adm_home_markup():
    cn = bool(settings.get("cut_notify", True))
    n = len(bulk_candidates())
    buttons = [
        ibtn("📖 সব কমান্ড", "adm:mn:all", GREEN), ibtn("💳 ডিপোজিট সেটিং", "adm:dp", GREEN),
        ibtn("🎛️ কাজ চালু/বন্ধ", "wk:menu", RED), ibtn("💸 উইথড্র", "adm:wl:p:0", GREEN),
        ibtn(f"📋 একটা করে রিভিউ ({n})", "rv:menu", GREEN), ibtn(f"📥 বাল্ক রিভিউ ({n})", "adm:rv", GREEN),
        ibtn("💼 কার ব্যালেন্স কত", "adm:wb:w:0", GREEN), ibtn("🧑‍💻 আজকের কাজ", "adm:wh:today:0", GREEN),
        ibtn("💰 লাভ-ক্ষতি", "pl:today", GREEN), ibtn("🛒 Buy শপ", "shop:a:home", GREEN),
        ibtn("📊 পরিসংখ্যান", "adm:stats", BLUE), ibtn("🔎 ইউজার খুঁজুন", "adm:find", BLUE),
        ibtn("👥 সক্রিয় ইউজার", "adm:ug", GREEN), ibtn("🛡️ ফ্রড চেক", "adm:fr", RED),
        ibtn("📢 সবাইকে মেসেজ", "adm:bc", BLUE), ibtn("⚙️ দাম ও সেটিং", "adm:set", BLUE),
        ibtn("📧 জিমেইল কাজ", "adm:gm"), ibtn("📘 ফেসবুক স্টক", "adm:fb"),
        ibtn("📷 ইনস্টাগ্রাম", "adm:ig"), ibtn("🚫 ব্লক লিস্ট", "adm:bl"),
        ibtn("🏷️ ট্যাগ ও নোট", "adm:tl", BLUE), ibtn("💾 ব্যাকআপ", "adm:bk"),
        ibtn(f"🔔 কাটার মেসেজ {'✅' if cn else '❌'}", "adm:cn"),
        ibtn(f"🗓️ ডেইলি রিপোর্ট {'✅' if sget('daily_report') else '❌'}", "adm:dr"),
        ibtn("💬 মেসেজ ও নোটিশ", "adm:mn:msg", BLUE), ibtn("👤 ইউজার টুল", "adm:mn:usr", BLUE),
        ibtn("📦 কাজ ও স্টক", "adm:mn:work", BLUE), ibtn("📒 খাতা ও রিপোর্ট", "adm:mn:book", BLUE),
        ibtn("🎁 গিফট ও সুরক্ষা", "adm:mn:bonus", GREEN), ibtn("🛠️ সেটিং ও অন্যান্য", "adm:mn:cfg", BLUE),
    ]
    return InlineKeyboardMarkup([buttons[i:i + 2] for i in range(0, len(buttons), 2)])


def adm_back_markup(extra_rows=None):
    rows = list(extra_rows or [])
    rows.append([ibtn("🏠 মেইন মেনু", "adm:home")])
    return InlineKeyboardMarkup(rows)


def adm_cancel_markup():
    return InlineKeyboardMarkup([[ibtn("❌ বাতিল", "adm:home", RED)]])


def adm_stats_text():
    sts = list(user_data_db.values())
    bal = sum(float(s.get("balance", 0) or 0) for s in sts)
    wdp = sum(float(s.get("wd_pending", 0) or 0) for s in sts)
    done = sum(int(s.get("completed", 0) or 0) for s in sts)
    pend = sum(int(s.get("pending", 0) or 0) for s in sts)
    refs = sum(int(s.get("ref_count", 0) or 0) for s in sts)
    return (
        "📊 <b>পরিসংখ্যান</b>\n\n"
        f"👥 মোট ইউজার: <b>{len(load_registered_users())}</b> জন\n"
        f"🚫 ব্লক করা: <b>{len(blocked_users)}</b> জন\n"
        f"✅ মোট সম্পন্ন কাজ: <b>{done}</b>\n"
        f"⏳ পেন্ডিং কাজ: <b>{pend}</b>\n"
        f"👥 মোট রেফার: <b>{refs}</b>\n\n"
        f"💰 ইউজারদের মোট ব্যালেন্স: <b>{adm_num(bal)}</b> টাকা\n"
        f"💸 পেন্ডিং উইথড্র: <b>{adm_num(wdp)}</b> টাকা\n\n"
        f"📧 জিমেইল কাজ: {len(gmail_tasks)} টি\n"
        f"📘 ফেসবুক স্টক: {len(fb_accounts)} টি\n"
        f"📷 ইনস্টাগ্রাম কাজ: {len(instagram_tasks)} টি"
    )


def adm_top_text(n=10):
    rows = sorted(
        user_data_db.items(), key=lambda kv: float(kv[1].get("balance", 0) or 0), reverse=True
    )[:n]
    lines = [f"🏆 <b>ব্যালেন্স অনুযায়ী টপ {n}</b>\n"]
    for i, (uid, s) in enumerate(rows, 1):
        nm = esc(s.get("name") or "—")
        lines.append(f"{i}. <code>{uid}</code> {nm} — {adm_num(s.get('balance', 0))} টাকা")
    return "\n".join(lines)


def adm_find_user(text):
    """ইউজার আইডি (সংখ্যা) বা @ইউজারনেম দিয়ে ইউজার খোঁজে।"""
    t = text.strip()
    if t.lstrip("-").isdigit():
        return int(t) if t in user_data_db or str(int(t)) in user_data_db else None
    uname = t.lstrip("@").lower()
    if not uname:
        return None
    for uid, s in user_data_db.items():
        if (s.get("username") or "").lower() == uname:
            return int(uid)
    return None


def adm_user_card(tid):
    if str(tid) not in user_data_db:
        return None, None
    st = get_user_stats(tid)
    blocked = tid in blocked_users
    uname = f"@{esc(st['username'])}" if st.get("username") else "—"
    _lw = ug_last_work_map().get(tid)
    _stt = ug_status(tid, _lw, int(sget("active_days") or 7), bd_now().date())
    text = (
        f"👤 <b>{esc(st.get('name') or 'নাম নেই')}</b> ({uname})\n"
        f"🆔 <code>{tid}</code>\n\n"
        f"💰 ব্যালেন্স: <b>{adm_num(st['balance'])}</b> টাকা\n"
        f"💸 পেন্ডিং উইথড্র: {adm_num(st.get('wd_pending', 0))} টাকা\n"
        f"💵 মোট আয়: {adm_num(st.get('total_income', 0))} টাকা\n"
        f"✅ সম্পন্ন: {st['completed']}  |  ⏳ পেন্ডিং: {st['pending']}\n"
        f"👥 রেফার: {st['ref_count']} জন (আয় {adm_num(st['ref_earnings'])} টাকা)\n"
        f"🔗 রেফারকারী: {st.get('referred_by') or 'নেই'}\n"
        f"📧 জিমেইল সাবমিট: {st.get('gmail_submitted', 0)} | সম্পূর্ণ: {st.get('gmail_completed', 0)}\n"
        f"📅 শেষ কাজ: {ug_ago(_lw) or 'কখনো করেননি'}  |  সক্রিয়তা: {UG_LABEL[_stt]}\n"
        f"🔖 স্ট্যাটাস: {'🚫 ব্লক করা' if blocked else '✅ সক্রিয়'}"
    )
    _tb = tag_card_block(tid)
    if _tb:
        text += "\n\n" + _tb
    _tn = len(user_notes(tid)) + len(user_tags(tid))
    block_btn = (
        ibtn("✅ আনব্লক করুন", f"adm:uu:{tid}", GREEN)
        if blocked
        else ibtn("🚫 ব্লক করুন", f"adm:ub:{tid}", RED)
    )
    markup = InlineKeyboardMarkup([
        [ibtn("✅ কাজের টাকা দিন (/add)", f"adm:ua:{tid}", GREEN)],
        [ibtn("🎁 বোনাস/ফেরত", f"adm:ur:{tid}", BLUE), ibtn("➖ টাকা কাটুন", f"adm:uc:{tid}", RED)],
        [ibtn("✉️ মেসেজ পাঠান", f"adm:um:{tid}", BLUE), block_btn],
        [ibtn("📋 কাজের ইতিহাস", f"adm:uh:{tid}", GREEN),
         ibtn("🏷️ ট্যাগ ও নোট" + (f" ({_tn})" if _tn else ""), f"adm:tg:{tid}", BLUE)],
        [ibtn("🔄 রিফ্রেশ", f"adm:u:{tid}"), ibtn("🏠 মেইন মেনু", "adm:home")],
    ])
    return text, markup


async def _adm_show(query, text, markup=None, html=True):
    try:
        await query.edit_message_text(
            text, reply_markup=markup, parse_mode="HTML" if html else None
        )
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            raise


# ---- টাকা যোগ/ফেরত/কাটা (আগের /add, /refund, /cut এর হুবহু হিসাব) ----
async def adm_do_add(context, tid, amt):
    st = get_user_stats(tid)
    st["balance"] += amt
    st["total_income"] = float(st.get("total_income", 0)) + amt
    if st.get("gmail_credit", 0) > 0:
        st["gmail_credit"] -= 1
    else:
        if st["pending"] > 0:
            st["pending"] -= 1
            log_resolve_oldest(tid, amt)
        st["completed"] += 1
    if not st["has_completed_first_task"]:
        st["has_completed_first_task"] = True
    save_user_stats()
    await safe_send(context, tid, tr(get_lang(tid), "approved", amt=amt))


async def adm_do_refund(context, tid, amt):
    st = get_user_stats(tid)
    st["balance"] += amt
    st["total_income"] = float(st.get("total_income", 0)) + amt
    save_user_stats()
    await safe_send(context, tid, tr(get_lang(tid), "refund", amt=format_amount(amt)))


async def adm_do_cut(context, tid, amt):
    st = get_user_stats(tid)
    st["balance"] = max(0.0, st["balance"] - amt)
    st["total_income"] = max(0.0, float(st.get("total_income", 0)) - amt)
    save_user_stats()
    if bool(settings.get("cut_notify", True)):
        await safe_send(context, tid, tr(get_lang(tid), "cut", amt=amt))


def adm_gmail_menu():
    text = (
        "📧 <b>জিমেইল কাজ</b>\n\n"
        f"📦 এখন আছে: <b>{len(gmail_tasks)}</b> টি\n\n"
        "➕ যোগ করতে বাটন চাপুন, তারপর কাজের লেখা পাঠান (একটা মেসেজ = একটা কাজ)।"
    )
    markup = InlineKeyboardMarkup([
        [ibtn("➕ কাজ যোগ করুন", "adm:gma", GREEN)],
        [ibtn("📋 তালিকা দেখুন", "adm:gml", BLUE), ibtn("🗑️ সব মুছুন", "adm:gmc", RED)],
        [ibtn("🏠 মেইন মেনু", "adm:home")],
    ])
    return text, markup


# ---- কমান্ড ----
async def admin_panel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/admin — অ্যাডমিনের মেইন বাটন প্যানেল।"""
    if update.effective_user.id != ADMIN_ID:
        return
    adm_clear(context)
    await update.message.reply_text(
        adm_home_text(), parse_mode="HTML", reply_markup=adm_home_markup()
    )


# ---- বাটন ----
async def admin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if update.effective_user.id != ADMIN_ID:
        await query.answer()
        return
    parts = (query.data or "").split(":")
    act = parts[1] if len(parts) > 1 else "home"
    arg = parts[2] if len(parts) > 2 else None
    if act not in ("ub", "wp", "wc"):  # এগুলো নিজে উত্তর দেয় (সতর্কবার্তা/টোস্ট দেখানোর জন্য)
        await query.answer()
    if act == "dp":
        await dep_panel_callback(query, context, parts)
        return
    if act in ADM_EXTRA_ACTS:
        await adm_extra_callback(query, context, parts)
        return
    tid = int(arg) if arg and arg.lstrip("-").isdigit() else None

    if act == "home":
        adm_clear(context)
        await _adm_show(query, adm_home_text(), adm_home_markup())

    elif act == "wb":
        adm_clear(context)
        group = arg if arg in WB_TITLE else "w"
        page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
        text, markup = await wb_view(context, group, page)
        await _adm_show(query, text, markup)

    elif act == "wbf" and arg in WB_TITLE:
        await query.message.reply_document(
            document=io.BytesIO(wb_file_text(arg).encode("utf-8-sig")),
            filename=f"balance_{arg}_{bd_now():%Y-%m-%d}.txt",
            caption=WB_TITLE[arg],
        )

    elif act == "mn" and arg in ADM_MENUS:
        adm_clear(context)
        text, markup = adm_menu_view(arg)
        await _adm_show(query, text, markup)

    elif act in ("t", "tgo"):
        await adm_tool_press(query, context, arg, confirmed=(act == "tgo"))

    elif act == "stats":
        adm_clear(context)
        await _adm_show(
            query, adm_stats_text(),
            adm_back_markup([[ibtn("🏆 টপ ১০ ব্যালেন্স", "adm:top", BLUE)]]),
        )

    elif act == "top":
        await _adm_show(query, adm_top_text(), adm_back_markup([[ibtn("⬅️ পরিসংখ্যান", "adm:stats")]]))

    elif act == "find":
        adm_set_wait(context, "find")
        await _adm_show(
            query,
            "🔎 <b>ইউজার খুঁজুন</b>\n\nযেকোনো একটা লিখে পাঠান:\n"
            "• নাম (বা নামের অংশ)\n• @ইউজারনেম\n• User ID\n• উইথড্রে দেওয়া নম্বর (বিকাশ/নগদ/রিচার্জ)\n• জমা দেওয়া জিমেইল বা UID",
            adm_cancel_markup(),
        )

    elif act == "u" and tid is not None:
        adm_clear(context)
        text, markup = adm_user_card(tid)
        if text is None:
            await _adm_show(query, "⚠️ ইউজার পাওয়া যায়নি।", adm_back_markup())
        else:
            await _adm_show(query, text, markup)

    elif act in ("ua", "ur", "uc") and tid is not None:
        mode = {"ua": "add", "ur": "refund", "uc": "cut"}[act]
        title = {
            "add": "✅ কাজের টাকা দিন (পেন্ডিং কমবে, সম্পন্ন বাড়বে)",
            "refund": "🎁 বোনাস/ফেরত (শুধু ব্যালেন্সে টাকা যোগ)",
            "cut": "➖ টাকা কাটুন",
        }[mode]
        adm_set_wait(context, mode, uid=tid)
        await _adm_show(
            query,
            f"{title}\n🆔 <code>{tid}</code>\n\nকত টাকা? শুধু সংখ্যা লিখুন:",
            InlineKeyboardMarkup([[ibtn("❌ বাতিল", f"adm:u:{tid}", RED)]]),
        )

    elif act == "um" and tid is not None:
        adm_set_wait(context, "msg", uid=tid)
        await _adm_show(
            query,
            f"✉️ ইউজার <code>{tid}</code>-কে কী মেসেজ পাঠাবেন? লিখে পাঠান:",
            InlineKeyboardMarkup([[ibtn("❌ বাতিল", f"adm:u:{tid}", RED)]]),
        )

    elif act == "ub" and tid is not None:
        if tid == ADMIN_ID:
            await query.answer("❌ নিজেকে ব্লক করা যাবে না।", show_alert=True)
            return
        await query.answer()
        blocked_users.add(tid)
        save_blocked_users()
        await safe_send(context, tid, tr(get_lang(tid), "blocked"))
        text, markup = adm_user_card(tid)
        await _adm_show(query, text, markup)

    elif act == "uu" and tid is not None:
        blocked_users.discard(tid)
        save_blocked_users()
        await safe_send(context, tid, tr(get_lang(tid), "unblocked"))
        text, markup = adm_user_card(tid)
        await _adm_show(query, text, markup)

    elif act == "bc":
        adm_set_wait(context, "bc")
        await _adm_show(
            query,
            "📢 <b>সবাইকে মেসেজ</b>\n\nযা পাঠাতে চান সেটা এখন পাঠান — লেখা, ছবি, ভিডিও, ভয়েস, ফাইল "
            "যেকোনো কিছু। হুবহু সবার কাছে যাবে।\n\n(পাঠানোর আগে আপনাকে একবার নিশ্চিত করতে বলা হবে)",
            adm_cancel_markup(),
        )

    elif act == "bcgo":
        st = context.user_data.get("adm") or {}
        if st.get("mode") != "bc_confirm":
            await _adm_show(query, "⚠️ পাঠানোর মতো কিছু নেই। আবার চেষ্টা করুন।", adm_back_markup())
            return
        payload = {"chat": st["chat"], "mid": st["mid"]}
        adm_clear(context)
        await _adm_show(query, "⏳ সবাইকে পাঠানো শুরু হয়েছে, শেষ হলে জানাব।", adm_back_markup())
        context.application.create_task(
            _bc_run(context.application, query.message.chat_id, "copy", payload)
        )

    elif act == "set":
        adm_clear(context)
        rows = list(price_panel_markup().inline_keyboard)
        await query.message.reply_text(
            price_panel_text(), reply_markup=InlineKeyboardMarkup(rows)
        )

    elif act == "cn":
        settings["cut_notify"] = not bool(settings.get("cut_notify", True))
        save_settings()
        await _adm_show(query, adm_home_text(), adm_home_markup())

    elif act == "gm":
        adm_clear(context)
        text, markup = adm_gmail_menu()
        await _adm_show(query, text, markup)

    elif act == "gma":
        adm_set_wait(context, "gtask")
        await _adm_show(
            query,
            "📧 কাজের লেখা পাঠান (একটা মেসেজ = একটা কাজ)।\nএকের পর এক অনেকগুলো পাঠাতে পারেন, শেষ হলে নিচের বাটন চাপুন।",
            InlineKeyboardMarkup([[ibtn("✅ শেষ করুন", "adm:gm", GREEN)]]),
        )

    elif act == "gml":
        if not gmail_tasks:
            body = "কোনো কাজ নেই।"
        else:
            body = "\n".join(
                f"{i}. {esc(t[:70])}{'…' if len(t) > 70 else ''}"
                for i, t in enumerate(gmail_tasks[:20], 1)
            )
            if len(gmail_tasks) > 20:
                body += f"\n… আরও {len(gmail_tasks) - 20} টি"
        await _adm_show(
            query, f"📋 <b>জিমেইল কাজ ({len(gmail_tasks)} টি)</b>\n\n{body}",
            adm_back_markup([[ibtn("⬅️ জিমেইল মেনু", "adm:gm")]]),
        )

    elif act == "gmc":
        await _adm_show(
            query, f"⚠️ সব {len(gmail_tasks)} টি জিমেইল কাজ মুছে ফেলবেন? ফেরানো যাবে না।",
            InlineKeyboardMarkup([[
                ibtn("🗑️ হ্যাঁ, মুছুন", "adm:gmcy", RED), ibtn("❌ না", "adm:gm", GREEN),
            ]]),
        )

    elif act == "gmcy":
        gmail_tasks.clear()
        save_json_file(GMAIL_FILE, gmail_tasks)
        text, markup = adm_gmail_menu()
        await _adm_show(query, "🗑️ সব মুছে ফেলা হয়েছে।\n\n" + text, markup)

    elif act == "fb":
        adm_clear(context)
        await query.message.reply_text(
            fb_panel_text(), parse_mode="HTML", reply_markup=fb_panel_markup()
        )

    elif act == "ig":
        adm_clear(context)
        await query.message.reply_text(
            ig_panel_text(), parse_mode="HTML", reply_markup=ig_panel_markup()
        )

    elif act == "rep":
        adm_clear(context)
        await query.message.reply_text(
            report_summary_text("today"), parse_mode="HTML", reply_markup=report_markup("today")
        )

    elif act == "bl":
        adm_clear(context)
        ids = sorted(blocked_users)
        if not ids:
            await _adm_show(query, "🚫 <b>ব্লক লিস্ট</b>\n\nকেউ ব্লক নেই।", adm_back_markup())
            return
        rows = [[ibtn(f"✅ আনব্লক {u}", f"adm:bu:{u}", GREEN)] for u in ids[:20]]
        await _adm_show(
            query,
            f"🚫 <b>ব্লক লিস্ট ({len(ids)} জন)</b>\n\nআনব্লক করতে আইডির বাটনে চাপুন:",
            adm_back_markup(rows),
        )

    elif act == "bu" and tid is not None:
        blocked_users.discard(tid)
        save_blocked_users()
        await safe_send(context, tid, tr(get_lang(tid), "unblocked"))
        ids = sorted(blocked_users)
        rows = [[ibtn(f"✅ আনব্লক {u}", f"adm:bu:{u}", GREEN)] for u in ids[:20]]
        await _adm_show(
            query,
            f"✅ {tid} আনব্লক হয়েছে।\n\n🚫 <b>ব্লক লিস্ট ({len(ids)} জন)</b>"
            if ids else f"✅ {tid} আনব্লক হয়েছে।\n\nএখন কেউ ব্লক নেই।",
            adm_back_markup(rows),
        )

    elif act == "wh":
        adm_clear(context)
        spec = arg if arg in ("today", "yest", "7", "all") else "today"
        page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
        pages = adm_work_pages(spec)
        page = max(0, min(page, len(pages) - 1))
        await _adm_show(query, pages[page], adm_work_markup(spec, page, len(pages)))

    elif act == "uh" and tid is not None:
        await _adm_show(
            query, adm_user_history_text(tid),
            adm_back_markup([[ibtn("⬅️ ইউজার কার্ড", f"adm:u:{tid}")]]),
        )

    elif act == "wl":
        adm_clear(context)
        flt = arg if arg in WD_FILTERS else "p"
        page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
        text, chunk, page, pages = adm_wd_text(flt, page)
        await _adm_show(query, text, adm_wd_markup(flt, chunk, page, pages))

    elif act in ("wp", "wc") and tid is not None:
        flt = parts[3] if len(parts) > 3 and parts[3] in WD_FILTERS else "p"
        entry = next((e for e in withdraw_log if e["id"] == tid), None)
        if entry is None or entry["st"] != "pending":
            await query.answer("এই রিকোয়েস্ট আগেই সম্পন্ন করা হয়েছে।", show_alert=True)
        else:
            await adm_wd_apply(context, entry, paid=(act == "wp"))
            await query.answer("✅ পেমেন্ট সম্পন্ন, ইউজারকে জানানো হয়েছে" if act == "wp" else "❌ বাতিল, টাকা ফেরত গেছে")
        text, chunk, page, pages = adm_wd_text(flt, 0)
        await _adm_show(query, text, adm_wd_markup(flt, chunk, page, pages))

    elif act == "bk":
        raw = build_backup_bytes()
        await query.message.reply_document(
            document=io.BytesIO(raw),
            filename="bot_backup_" + bd_now().strftime("%Y%m%d_%H%M") + ".json.gz",
            caption=(
                f"💾 ব্যাকআপ ফাইল\n👥 ইউজার: {len(user_data_db)} জন\n"
                "ফিরিয়ে আনতে: এই ফাইলটা বটে পাঠিয়ে ক্যাপশনে /restore লিখুন।"
            ),
        )


# ---- অ্যাডমিনের পাঠানো লেখা/মেসেজ (প্যানেল কিছু চাইলে) ----
async def adm_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if msg is None or update.effective_user.id != ADMIN_ID:
        return
    st = context.user_data.get("adm")
    if not st:
        return  # প্যানেল কিছু চায়নি, সাধারণ হ্যান্ডলাররা কাজ করুক
    if time.time() - st.get("ts", 0) > ADM_WAIT_TTL:
        adm_clear(context)
        return
    mode = st["mode"]
    text = (msg.text or "").strip()

    if mode == "tool":
        if msg.text and is_menu_text(msg.text):   # নিচের মেনু বাটন চাপলে অপেক্ষা বাতিল
            adm_clear(context)
            return
        await adm_tool_input(update, context, st)
        raise ApplicationHandlerStop

    if mode == "depset":
        if msg.text and is_menu_text(msg.text):
            adm_clear(context)
            return
        m, field = st["m"], st["field"]
        if not text or len(text) > (200 if field == "num" else 2500):
            await msg.reply_text("⚠️ ছোট করে শুধু লেখা পাঠান।")
            raise ApplicationHandlerStop
        settings[("dep_num_" if field == "num" else "dep_text_") + m] = text
        save_settings()
        adm_clear(context)
        view, markup = dep_panel_view(m)
        await msg.reply_text("✅ সেভ হয়েছে।\n\n" + view, parse_mode="HTML", reply_markup=markup)
        raise ApplicationHandlerStop

    if mode in ("shopadd", "shopcost"):
        if await shop_admin_input(msg, context, st, text):
            raise ApplicationHandlerStop
        return

    if mode == "uidlist":
        if (msg.text and is_menu_text(msg.text)) or (msg.caption or "").startswith("/"):
            adm_clear(context)
            return
        await uid_input(msg, context, st)
        raise ApplicationHandlerStop

    if mode in ("rvamt", "rvnote"):
        await rv_input(update, context, st, text)
        raise ApplicationHandlerStop

    if mode == "find":
        ids = adm_search_users(text) if text else []
        if not ids:
            st["ts"] = time.time()
            await msg.reply_text(
                "⚠️ কাউকে পাওয়া যায়নি।\nনাম, @ইউজারনেম, User ID, উইথড্রের নম্বর বা জিমেইল লিখে আবার চেষ্টা করুন:",
                reply_markup=adm_cancel_markup(),
            )
        elif len(ids) == 1:
            adm_clear(context)
            card, markup = adm_user_card(ids[0])
            await msg.reply_text(card, parse_mode="HTML", reply_markup=markup)
        else:
            st["ts"] = time.time()   # আবার খুঁজতে চাইলে লিখতে পারবেন
            view, markup = adm_search_result_view(text, ids)
            await msg.reply_text(view, parse_mode="HTML", reply_markup=markup)
        raise ApplicationHandlerStop

    if mode == "unote":
        tid = st["uid"]
        if not text:
            await msg.reply_text("⚠️ শুধু লেখা পাঠান।")
            raise ApplicationHandlerStop
        ok, why = tag_add_note(tid, text)
        if not ok:
            st["ts"] = time.time()
            await msg.reply_text(
                f"⚠️ {why}", reply_markup=InlineKeyboardMarkup([[ibtn("❌ বাতিল", f"adm:tg:{tid}", RED)]])
            )
            raise ApplicationHandlerStop
        adm_clear(context)
        view, markup = tag_screen(tid)
        await msg.reply_text("✅ নোট যোগ হয়েছে।\n\n" + view, parse_mode="HTML", reply_markup=markup)
        raise ApplicationHandlerStop

    if mode == "ugtext":
        code = st["code"]
        if not text:
            await msg.reply_text("⚠️ শুধু লেখা পাঠান।")
            raise ApplicationHandlerStop
        if len(text) > 3500:
            await msg.reply_text("⚠️ মেসেজটা অনেক বড় (সর্বোচ্চ ৩৫০০ অক্ষর)। ছোট করে পাঠান।")
            raise ApplicationHandlerStop
        context.user_data["adm"] = {"mode": "ug_confirm", "ts": time.time(), "code": code, "text": text}
        seg, *_ = ug_segments()
        n = len([u for u in ug_pick(seg, code) if ug_can_nudge(u)])
        await msg.reply_text(
            f"📩 <b>{UG_TITLE[code]}দের</b> <b>{n}</b> জনকে এই মেসেজ যাবে:\n━━━━━━━━━━\n"
            f"{esc(text.replace('{name}', 'রহিম'))}\n━━━━━━━━━━\nপাঠাবেন?",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([[
                ibtn("🚀 হ্যাঁ, পাঠান", f"adm:ugc:{code}", GREEN), ibtn("❌ বাতিল", "adm:ug", RED),
            ]]),
        )
        raise ApplicationHandlerStop

    if mode in ("add", "refund", "cut"):
        tid = st["uid"]
        try:
            amt = to_num(text)
            if amt <= 0:
                raise ValueError
        except ValueError:
            await msg.reply_text(
                "⚠️ শুধু সংখ্যা লিখুন (০ এর বেশি):",
                reply_markup=InlineKeyboardMarkup([[ibtn("❌ বাতিল", f"adm:u:{tid}", RED)]]),
            )
            raise ApplicationHandlerStop
        amt = format_amount(amt)
        if mode == "add":
            await adm_do_add(context, tid, amt)
            done = f"✅ {amt} টাকা যোগ হয়েছে (কাজ অনুমোদন)।"
        elif mode == "refund":
            await adm_do_refund(context, tid, amt)
            done = f"✅ {amt} টাকা ফেরত/বোনাস দেওয়া হয়েছে।"
        else:
            await adm_do_cut(context, tid, amt)
            done = f"✅ {amt} টাকা কাটা হয়েছে।"
        adm_clear(context)
        card, markup = adm_user_card(tid)
        await msg.reply_text(done + "\n\n" + card, parse_mode="HTML", reply_markup=markup)
        raise ApplicationHandlerStop

    if mode == "msg":
        tid = st["uid"]
        if not text:
            await msg.reply_text("⚠️ শুধু লেখা পাঠান।")
            raise ApplicationHandlerStop
        ok = await safe_send(context, tid, tr(get_lang(tid), "admin_msg", text=text))
        adm_clear(context)
        card, markup = adm_user_card(tid)
        await msg.reply_text(
            ("✅ মেসেজ পাঠানো হয়েছে।" if ok else "❌ মেসেজ পাঠানো যায়নি।") + "\n\n" + card,
            parse_mode="HTML", reply_markup=markup,
        )
        raise ApplicationHandlerStop

    if mode == "bc":
        n = len([u for u in load_registered_users() if u not in blocked_users])
        context.user_data["adm"] = {
            "mode": "bc_confirm", "ts": time.time(), "chat": msg.chat_id, "mid": msg.message_id,
        }
        await msg.reply_text(
            f"📢 উপরের মেসেজটা <b>{n}</b> জন ইউজারকে যাবে। পাঠাবেন?",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([[
                ibtn("🚀 হ্যাঁ, পাঠান", "adm:bcgo", GREEN), ibtn("❌ বাতিল", "adm:home", RED),
            ]]),
        )
        raise ApplicationHandlerStop

    if mode == "gtask":
        if not text:
            await msg.reply_text("⚠️ শুধু লেখা পাঠান।")
            raise ApplicationHandlerStop
        gmail_tasks.append(text)
        save_json_file(GMAIL_FILE, gmail_tasks)
        st["ts"] = time.time()
        await msg.reply_text(
            f"✅ যোগ হয়েছে! মোট: {len(gmail_tasks)} টি।\nআরও থাকলে পাঠান, নইলে শেষ করুন:",
            reply_markup=InlineKeyboardMarkup([[ibtn("✅ শেষ করুন", "adm:gm", GREEN)]]),
        )
        raise ApplicationHandlerStop


# ============ 💰 লাভ-ক্ষতির হিসাব (নতুন: ঘটনা-ভিত্তিক, নির্ভুল) ============
# নিয়ম (প্রতিটি টাকা ঠিক যে দিন ঘটেছে সেই দিনেই ধরা হয়):
#  ✅ সম্পূর্ণ করলে  : সেই দিন  আয় +বিক্রির দাম,  খরচ +ইউজারকে দেওয়া দাম
#  ❌ রিজেক্ট করলে  : কোনো আয় নেই, কোনো খরচ নেই  → লাভ-ক্ষতি ০ (শুধু সংখ্যা গোনা হয়)
#  ⏳ অপেক্ষায়       : কিছুই ধরা হয় না
#  ⚠️ পরে নষ্ট হলে   : নষ্ট ধরার দিন  আয় −বিক্রির দাম,  খরচ −ইউজারের কাছ থেকে যত টাকা সত্যিই কাটা গেছে
#                     (ইউজারের ব্যালেন্স কম থাকলে যতটুকু কাটা গেছে ততটুকুই ফেরত ধরা হয়, বাকিটা ক্ষতি)
#  🎁 বোনাস (জয়েনিং/রেফারেল) আলাদা লাইনে দেখায়; /plbonus off দিলে নিট হিসাবে ধরা হয় না
#  ➕➖ /income ও /expense দিয়ে হাতে যোগ করা টাকা সেই দিনের হিসাবে যায়
# উইথড্রের টাকা আলাদা খরচ নয় (কাজের দামেই গোনা হয়ে গেছে), তাই দুবার ধরা হয় না।
BN_MONTHS = ["জানুয়ারি", "ফেব্রুয়ারি", "মার্চ", "এপ্রিল", "মে", "জুন",
             "জুলাই", "আগস্ট", "সেপ্টেম্বর", "অক্টোবর", "নভেম্বর", "ডিসেম্বর"]
BN_WEEK = ["সোম", "মঙ্গল", "বুধ", "বৃহ", "শুক্র", "শনি", "রবি"]   # Monday = 0


def ledger_add(typ, amt, note="", auto=False):
    n = bd_now()
    nid = max((int(x.get("i", 0)) for x in profit_ledger), default=0) + 1
    profit_ledger.append({
        "i": nid, "t": n.isoformat(timespec="seconds"), "d": n.strftime("%Y-%m-%d"),
        "y": typ, "a": float(amt), "n": note, **({"au": 1} if auto else {}),
    })
    save_json_file(PROFIT_FILE, profit_ledger)
    return nid


def pl_money(x):
    """১২৩৪.৫ → 1,234.50 ; পূর্ণসংখ্যা হলে দশমিক ছাড়া।"""
    x = round(float(x or 0), 2)
    if x == 0:
        return "0"
    if x == int(x):
        return f"{int(x):,}"
    return f"{x:,.2f}"


def pl_fix_legacy():
    """পুরনো অনুমোদিত কাজে বিক্রির দাম/খরচের দাম না থাকলে বর্তমান দাম বসিয়ে স্থায়ী করে দেয়,
    যাতে ভবিষ্যতে দাম বদলালে পুরনো হিসাব নড়ে না। (বর্তমান বিক্রির দাম ০ থাকলে বসানো হয় না)"""
    changed = False
    for e in activity_log:
        k = e.get("k")
        if k not in KIND_ICON or e.get("s") not in ("ok", "late"):
            continue
        if e.get("sp") is None:
            cur = float(sget(SELL_PRICE_KEY[k]) or 0)
            if cur > 0:
                e["sp"] = cur
                e["spe"] = 1      # আনুমানিক (সেই সময়ের দাম জানা ছিল না)
                changed = True
        if e.get("pr") is None:
            e["pr"] = float(sget(TASK_PRICE_KEY[k]) or 0)
            e["pre"] = 1
            changed = True
    if changed:
        save_json_file(ACTIVITY_FILE, activity_log)


def _pl_blank():
    return {
        "kinds": {k: {"n": 0, "inc": 0.0, "cost": 0.0, "late": 0, "rev": 0.0,
                      "rec": 0.0, "bad": 0, "nosp": 0} for k in (*KIND_ICON, "og")},
        "man_inc": 0.0, "bonus": 0.0, "man_exp": 0.0,
        "shop_n": 0, "shop_inc": 0.0, "shop_cost": 0.0,
    }


def profit_range(spec):
    """spec: today | yest | 7 | month | 6m | 1y | all | তারিখ  →  (শুরু, শেষ, শিরোনাম)"""
    today = bd_now().date()

    def month_start(back):
        y, m = today.year, today.month - 1 - back
        y += m // 12
        m = m % 12 + 1
        return today.replace(year=y, month=m, day=1)

    if spec == "month":
        return today.replace(day=1), today, f"এই মাস ({BN_MONTHS[today.month - 1]} {today.year})"
    if spec == "6m":
        a = month_start(5)
        return a, today, f"শেষ ৬ মাস ({BN_MONTHS[a.month - 1]} {a.year} থেকে আজ পর্যন্ত)"
    if spec == "1y":
        a = month_start(11)
        return a, today, f"শেষ ১ বছর ({BN_MONTHS[a.month - 1]} {a.year} থেকে আজ পর্যন্ত)"
    return report_range(spec)


def profit_calc(a, b):
    """a, b = তারিখ। return: দিন-ভিত্তিক হিসাব + মোট।"""
    pl_fix_legacy()
    sa, sb = a.strftime("%Y-%m-%d"), b.strftime("%Y-%m-%d")
    count_bonus = bool(settings.get("pl_count_bonus", True))
    days = {}

    def D(day):
        if day not in days:
            days[day] = _pl_blank()
        return days[day]

    for e in activity_log:
        k = e.get("k")
        if k not in KIND_ICON:
            continue
        st = e.get("s")
        rd = e.get("rd") or e.get("d")        # নিষ্পত্তির দিন (না থাকলে জমার দিন)
        sp = float(e.get("sp") or 0)
        pr = float(e.get("pr") or 0)
        if st == "ok" and rd and sa <= rd <= sb:
            kd = D(rd)["kinds"][k]
            kd["n"] += 1
            kd["inc"] += sp
            kd["cost"] += pr
            if sp <= 0:
                kd["nosp"] += 1
        if st == "late":
            ld = e.get("ld") or rd              # নষ্ট ধরার দিন
            if ld and sa <= ld <= sb:
                kd = D(ld)["kinds"][k]
                kd["late"] += 1
                # পুরো টাকা কাটা গেলে ০; না গেলে শুধু বাকিটুকু লস
                kd["cost"] += pr - float(e.get("lc") or 0)
        if st == "bad" and rd and sa <= rd <= sb:
            D(rd)["kinds"][k]["bad"] += 1       # রিজেক্ট: শুধু গণনা, টাকার হিসাব নেই

    # পুরাতন জিমেইল: যেদিন টাকা দেওয়া হয়েছে সেদিন খরচ, সম্পূর্ণ হলে আয়
    og_changed = False
    for r in old_gmail_db:
        st = r.get("s")
        ad, rd, ld = r.get("ad") or "", r.get("rd") or "", r.get("ld") or ""
        done = st == "ok" and "fin" in r
        if done and not r.get("sp"):
            cur = float(sget("sell_old_price") or 0)
            if cur > 0:
                r["sp"], og_changed = cur, True
        sp = float(r.get("sp") or 0)
        if r.get("adv") and st != "late" and sa <= ad <= sb:
            D(ad)["kinds"]["og"]["cost"] += float(r["adv"])
        if done and sa <= rd <= sb:
            kd = D(rd)["kinds"]["og"]
            kd["n"] += 1
            kd["inc"] += sp
            kd["cost"] += float(r["fin"])
            if sp <= 0:
                kd["nosp"] += 1
        if st == "late" and sa <= ld <= sb:
            kd = D(ld)["kinds"]["og"]
            kd["late"] += 1
            kd["cost"] += float(r.get("adv") or 0) + float(r.get("fin") or 0) - float(r.get("lc") or 0)
        if st == "bad" and sa <= rd <= sb:
            D(rd)["kinds"]["og"]["bad"] += 1
    if og_changed:
        og_save()

    for s in shop_sales():
        if sa <= s["d"] <= sb:
            dd = D(s["d"])
            dd["shop_n"] += 1
            dd["shop_inc"] += float(s.get("sp") or 0)
            dd["shop_cost"] += float(s.get("cp") or 0)

    for x in profit_ledger:
        d = str(x.get("d", ""))
        if not (sa <= d <= sb):
            continue
        amt = float(x.get("a") or 0)
        dd = D(d)
        if x.get("y") == "income":
            dd["man_inc"] += amt
        elif x.get("au"):
            dd["bonus"] += amt
        else:
            dd["man_exp"] += amt

    tot = _pl_blank()
    tot.update({"income": 0.0, "cost": 0.0, "net": 0.0, "work": 0.0,
                "profit_days": 0, "loss_days": 0, "profit_sum": 0.0, "loss_sum": 0.0,
                "best": None, "worst": None, "count_bonus": count_bonus})
    for day, x in days.items():
        work_inc = sum(kd["inc"] - kd["rev"] for kd in x["kinds"].values())
        work_cost = sum(kd["cost"] - kd["rec"] for kd in x["kinds"].values())
        x["work"] = round(work_inc - work_cost, 2)
        x["income"] = round(work_inc + x["man_inc"] + x["shop_inc"], 2)
        x["cost_total"] = round(work_cost + x["man_exp"] + x["shop_cost"] + (x["bonus"] if count_bonus else 0), 2)
        x["net"] = round(x["income"] - x["cost_total"], 2)
        tot["income"] += x["income"]
        tot["cost"] += x["cost_total"]
        tot["work"] += x["work"]
        for k, kd in x["kinds"].items():
            for f in kd:
                tot["kinds"][k][f] += kd[f]
        for f in ("man_inc", "bonus", "man_exp", "shop_n", "shop_inc", "shop_cost"):
            tot[f] += x[f]
        if x["net"] > 0:
            tot["profit_days"] += 1
            tot["profit_sum"] += x["net"]
        elif x["net"] < 0:
            tot["loss_days"] += 1
            tot["loss_sum"] += -x["net"]
        if tot["best"] is None or x["net"] > days[tot["best"]]["net"]:
            tot["best"] = day
        if tot["worst"] is None or x["net"] < days[tot["worst"]]["net"]:
            tot["worst"] = day
    for f in ("income", "cost", "work", "profit_sum", "loss_sum"):
        tot[f] = round(tot[f], 2)
    tot["net"] = round(tot["income"] - tot["cost"], 2)
    tot["days"] = days
    return tot


def _net_line(net):
    if net > 0:
        return f"📈 <b>নিট লাভ: {pl_money(net)} টাকা ✅</b>"
    if net < 0:
        return f"📉 <b>নিট ক্ষতি: {pl_money(-net)} টাকা ❌</b>"
    return "➖ <b>লাভও নেই ক্ষতিও নেই (০ টাকা)</b>"


def _pl_row(label, x):
    n = x["net"]
    if n > 0:
        head = f"📈 {label}: <b>লাভ {pl_money(n)}</b>"
    elif n < 0:
        head = f"📉 {label}: <b>ক্ষতি {pl_money(-n)}</b>"
    else:
        head = f"➖ {label}: ০"
    if x["income"] or x["cost_total"]:
        head += f" <i>(আয় {pl_money(x['income'])} − খরচ {pl_money(x['cost_total'])})</i>"
    return head


def _pl_has_activity(x):
    if x["income"] or x["cost_total"] or x["man_inc"] or x["man_exp"] or x["bonus"]:
        return True
    return any(kd["n"] or kd["late"] or kd["bad"] for kd in x["kinds"].values())


def _pl_group_months(days):
    out = {}
    for day, x in days.items():
        m = out.setdefault(day[:7], {"income": 0.0, "cost_total": 0.0, "net": 0.0})
        m["income"] += x["income"]
        m["cost_total"] += x["cost_total"]
        m["net"] += x["net"]
    for m in out.values():
        for f in m:
            m[f] = round(m[f], 2)
    return out


def pl_bonus_lines(c, a, b):
    """বোনাসের আগে লাভ → কার কত বোনাস বাদ গেল → আসল লাভ।"""
    sa, sb = a.strftime("%Y-%m-%d"), b.strftime("%Y-%m-%d")
    groups = {"জয়েনিং বোনাস": [0, 0.0], "রেফারেল বোনাস": [0, 0.0]}
    gift = [0, 0.0]
    for x in profit_ledger:
        if x.get("au") and x.get("y") != "income" and sa <= str(x.get("d", "")) <= sb:
            g = groups.get(x.get("n"), gift)
            g[0] += 1
            g[1] += float(x.get("a") or 0)
    # আয় − খরচ (বোনাস ছাড়া) = বোনাস কাটার আগের লাভ; তারপর ধাপে ধাপে বোনাস বাদ
    bonus_in_cost = c["bonus"] if c["count_bonus"] else 0
    cost = round(c["cost"] - bonus_in_cost, 2)
    before = round(c["income"] - cost, 2)

    def res(v):
        v = round(v, 2)
        return f"{'📈 লাভ' if v > 0 else '📉 ক্ষতি' if v < 0 else '➖ সমান'} {pl_money(abs(v))} টাকা"

    when = "আজ" if a == b == bd_now().date() else ("ওই দিন" if a == b else "এই সময়ে")
    out = [f"💵 মোট আয়: {pl_money(c['income'])} টাকা",
           f"💸 খরচ (বোনাস ছাড়া): {pl_money(cost)} টাকা",
           f"📊 <b>বোনাস কাটার আগে {res(before)}</b>"]
    left = before
    items = [("👤", "জয়েনিং বোনাস", "জন", groups["জয়েনিং বোনাস"]),
             ("🤝", "রেফারেল বোনাস", "টি", groups["রেফারেল বোনাস"])]
    if gift[0]:
        items.append(("🎁", "গিফট", "টি", gift))
    for icon, name, unit, (n, amt) in items:
        out += ["", f"{icon} {when} {name}: <b>{n}</b> {unit} = <b>{pl_money(amt)} টাকা</b>"]
        if not n:
            continue
        if c["count_bonus"]:
            left = round(left - amt, 2)
            out.append(f"      ➖ কেটে বাকি: {res(left)}")
    if not c["count_bonus"]:
        out += ["", "⚠️ বোনাস এখন কাটা হচ্ছে না। চালু করতে: /plbonus on"]
    total = round(sum(x[3][1] for x in items), 2)
    out += ["", f"➖ মোট বোনাস: <b>{pl_money(total)} টাকা</b>",
            "━━━━━━━━━━━━━━━━━━", "🧾 <b>শেষ ফলাফল</b>", _net_line(c["net"])]
    net = round(c["net"], 2)
    if net < 0:
        out.append(f"ℹ️ আয়ের চেয়ে {pl_money(-net)} টাকা বেশি খরচ হয়েছে"
                   + (" (বোনাসসহ)" if c["count_bonus"] and total else ""))
    return out


def profit_text(spec):
    r = profit_range(spec)
    if r is None:
        return None
    a, b, label = r
    c = profit_calc(a, b)
    multi = a != b
    lines = [f"💰 <b>লাভ-ক্ষতির হিসাব</b>", f"📆 {label}", "━━━━━━━━━━━━━━━━━━",
             *pl_bonus_lines(c, a, b), "━━━━━━━━━━━━━━━━━━"]

    # কোথা থেকে কত — যাতে ক্ষতি/লাভের কারণ পরিষ্কার বোঝা যায়
    work = c["work"]
    lines.append("")
    lines.append(("📦 কাজ থেকে: <b>লাভ " + pl_money(work) + "</b>") if work > 0 else
                 ("📦 কাজ থেকে: <b>ক্ষতি " + pl_money(-work) + "</b>") if work < 0 else
                 "📦 কাজ থেকে: ০")
    if c["shop_n"]:
        g = c["shop_inc"] - c["shop_cost"]
        lines.append(f"🛒 Buy শপ: <b>{c['shop_n']}</b> টি, বিক্রি {pl_money(c['shop_inc'])} − কেনা {pl_money(c['shop_cost'])} = "
                     f"<b>{'লাভ' if g >= 0 else 'ক্ষতি'} {pl_money(abs(g))}</b>")
        nocost = sum(1 for s in shop_sales() if a.strftime("%Y-%m-%d") <= s["d"] <= b.strftime("%Y-%m-%d") and not s.get("cp"))
        if nocost:
            lines.append(f"⚠️ {nocost} টি বিক্রির কেনা দাম সেট নেই (০ ধরা হয়েছে)")
    if c["man_inc"]:
        lines.append(f"➕ হাতে যোগ করা আয়: {pl_money(c['man_inc'])} টাকা")
    if c["man_exp"]:
        lines.append(f"➖ অন্যান্য খরচ: {pl_money(c['man_exp'])} টাকা")

    if multi:
        lines += ["", "📊 <b>লাভ ও ক্ষতি আলাদা</b>",
                  f"✅ লাভের দিন: <b>{c['profit_days']}</b> টি → মোট লাভ <b>{pl_money(c['profit_sum'])}</b> টাকা",
                  f"❌ ক্ষতির দিন: <b>{c['loss_days']}</b> টি → মোট ক্ষতি <b>{pl_money(c['loss_sum'])}</b> টাকা"]
        if c["best"] and c["days"][c["best"]]["net"] > 0:
            d = datetime.strptime(c["best"], "%Y-%m-%d")
            lines.append(f"🏆 সেরা দিন: {d:%d-%m-%Y} (লাভ {pl_money(c['days'][c['best']]['net'])})")
        if c["worst"] and c["days"][c["worst"]]["net"] < 0:
            d = datetime.strptime(c["worst"], "%Y-%m-%d")
            lines.append(f"🔻 সবচেয়ে খারাপ দিন: {d:%d-%m-%Y} (ক্ষতি {pl_money(-c['days'][c['worst']]['net'])})")

    # প্রতিটি জিনিসের আলাদা লাভ-ক্ষতি
    def item_line(name, n, inc, cost):
        g = round(inc - cost, 2)
        res = (f"✅ লাভ <b>{pl_money(g)}৳</b>" if g > 0 else
               f"❌ ক্ষতি <b>{pl_money(-g)}৳</b>" if g < 0 else "➖ ০৳")
        out = f"{name}: {res}"
        if n or inc or cost:
            out += f"\n      <i>{n} টি • আয় {pl_money(inc)} − খরচ {pl_money(cost)}</i>"
        return out

    lines += ["", "🗂️ <b>আলাদা আলাদা হিসাব</b>"]
    unset, bad_total = [], 0
    for k, name in (("tt", "🎵 টিকটক"), ("ig", "📷 ইনস্টাগ্রাম"), ("fb", "📘 ফেসবুক"),
                    ("gmail", "📧 নতুন জিমেইল"), ("og", "📮 পুরাতন জিমেইল")):
        d = c["kinds"][k]
        bad_total += d["bad"]
        lines.append(item_line(name, d["n"], d["inc"] - d["rev"], d["cost"] - d["rec"]))
        if d["late"]:
            lines.append(f"      ⚠️ পরে নষ্ট: {d['late']} টি")
        if d["nosp"]:
            unset.append(f"{name} {d['nosp']} টি")
    sa, sb = a.strftime("%Y-%m-%d"), b.strftime("%Y-%m-%d")
    for cat, name in (("px", "🌐 প্রক্সি"), ("hm", "📨 হটমেইল"), ("om", "📩 আউটলুক মেইল")):
        sales = [s for s in shop_sales() if sa <= s["d"] <= sb
                 and SHOP_PRODUCTS.get(s.get("p"), ("",))[0] == cat]
        lines.append(item_line(name, len(sales), sum(float(s.get("sp") or 0) for s in sales),
                               sum(float(s.get("cp") or 0) for s in sales)))
    if bad_total:
        lines.append(f"❌ রিজেক্ট: {bad_total} টি (টাকার হিসাবে ধরা হয় না)")

    # দিন / মাস অনুযায়ী তালিকা
    rows = []
    if multi:
        if spec in ("6m", "1y", "all"):
            ms = _pl_group_months(c["days"])
            for key in sorted(ms):
                y, m = int(key[:4]), int(key[5:7])
                rows.append(_pl_row(f"{BN_MONTHS[m - 1]} {y}", ms[key]))
            title = "🗓️ <b>মাস অনুযায়ী</b>"
        else:
            d0 = a
            while d0 <= b:
                key = d0.strftime("%Y-%m-%d")
                x = c["days"].get(key)
                if x is None:
                    x = dict(_pl_blank(), income=0.0, cost_total=0.0, net=0.0)
                if spec == "7" or _pl_has_activity(x):
                    rows.append(_pl_row(f"{d0:%d-%m} ({BN_WEEK[d0.weekday()]})", x))
                d0 += timedelta(days=1)
            title = "🗓️ <b>দিন অনুযায়ী</b>"
        if rows:
            lines += ["", title]
            lines += rows

    if unset:
        lines += ["", f"⚠️ {' '.join(unset)} অ্যাকাউন্টের বিক্রির দাম সেট ছিল না, তাই আয় ০ ধরা হয়েছে (এ কারণে ক্ষতি দেখাচ্ছে)। "
                      f"দাম সেট করুন: ⚙️ দাম ও সেটিং"]

    text = "\n".join(lines)
    if len(text) > 3900 and rows:     # টেলিগ্রামের সীমা: সবচেয়ে পুরনো সারি ছেঁটে ফেলা
        while len("\n".join(lines)) > 3850 and rows:
            idx = lines.index(rows.pop(0))
            lines.pop(idx)
        lines.append("… <i>(জায়গার অভাবে পুরনো সারি বাদ)</i>")
        text = "\n".join(lines)
    return text


def profit_short_text(day):
    d = datetime.strptime(day, "%Y-%m-%d").date()
    c = profit_calc(d, d)
    out = "💰 <b>লাভ-ক্ষতি</b>\n" + "\n".join(pl_bonus_lines(c, d, d))
    late = sum(kd["late"] for kd in c["kinds"].values())
    if late:
        out += f"\n⚠️ আজ পরে নষ্ট: {late} টি"
    return out


# ============ ❓ কেন লস হলো + 📨 হটমেইল লাভ-ক্ষতি ============
PL_ITEMS = {
    "tt": "🎵 টিকটক", "ig": "📷 ইনস্টাগ্রাম", "fb": "📘 ফেসবুক",
    "gmail": "📧 নতুন জিমেইল", "og": "📮 পুরাতন জিমেইল",
    "hm": "📨 হটমেইল", "om": "📩 আউটলুক", "px": "🌐 প্রক্সি",
    "other": "🧾 বোনাস ও অন্যান্য",
}
PL_SHOP = ("hm", "om", "px")


def _pl_result(g):
    g = round(g, 2)
    if g > 0:
        return f"✅ লাভ {pl_money(g)}৳"
    if g < 0:
        return f"❌ লস {pl_money(-g)}৳"
    return "➖ ০৳"


def _pl_sales(cat, a, b):
    sa, sb = a.strftime("%Y-%m-%d"), b.strftime("%Y-%m-%d")
    return [x for x in shop_sales() if sa <= x["d"] <= sb
            and SHOP_PRODUCTS.get(x.get("p"), ("",))[0] == cat]


def _pl_item_net(c, key, a, b):
    if key in PL_SHOP:
        return round(sum(float(x.get("sp") or 0) - float(x.get("cp") or 0) for x in _pl_sales(key, a, b)), 2)
    if key == "other":
        return round(c["man_inc"] - c["man_exp"] - (c["bonus"] if c["count_bonus"] else 0), 2)
    d = c["kinds"][key]
    return round((d["inc"] - d["rev"]) - (d["cost"] - d["rec"]), 2)


def _pl_examples(rows, limit=8):
    out = [f"   • {esc(r)}" for r in rows[:limit]]
    if len(rows) > limit:
        out.append(f"   • … আরও {len(rows) - limit} টি")
    return out


def pl_reasons(c, key, a, b):
    """একটি আইটেমে কোন কোন কারণে টাকা কমেছে তার তালিকা।"""
    sa, sb = a.strftime("%Y-%m-%d"), b.strftime("%Y-%m-%d")
    out = []

    def inside(day):
        return bool(day) and sa <= day <= sb

    if key in PL_SHOP:
        sales = _pl_sales(key, a, b)
        low = [x for x in sales if float(x.get("cp") or 0) > float(x.get("sp") or 0)]
        if low:
            loss = sum(float(x["cp"]) - float(x.get("sp") or 0) for x in low)
            out.append(f"📉 <b>কেনা দামের চেয়ে কমে বিক্রি:</b> {len(low)} টি, লস {pl_money(loss)}৳")
            out += _pl_examples([f"{x['d']} • কেনা {pl_money(x['cp'])}৳, বিক্রি {pl_money(x.get('sp'))}৳" for x in low])
        nocost = sum(1 for x in sales if not x.get("cp"))
        if nocost:
            out.append(f"⚠️ <b>কেনা দাম দেওয়া নেই:</b> {nocost} টি। আসল লাভ কম হতে পারে।")
        return out

    if key == "other":
        if c["bonus"] and c["count_bonus"]:
            out.append(f"🎁 <b>জয়েনিং ও রেফারেল বোনাস:</b> খরচ {pl_money(c['bonus'])}৳")
        rows = [f"{x.get('d')} • {pl_money(x.get('a'))}৳ • {x.get('n') or 'কারণ লেখা নেই'}"
                for x in profit_ledger
                if inside(str(x.get("d", ""))) and x.get("y") != "income" and not x.get("au")]
        if rows:
            out.append(f"➖ <b>হাতে যোগ করা খরচ:</b> {pl_money(c['man_exp'])}৳")
            out += _pl_examples(rows)
        return out

    late, nosp, low = [], [], []
    late_loss = low_loss = nosp_loss = 0.0
    if key == "og":
        waiting = [r for r in old_gmail_db if r.get("s") == "adv" and inside(r.get("ad"))]
        if waiting:
            money = sum(float(r.get("adv") or 0) for r in waiting)
            out.append(f"⏳ <b>অ্যাডভান্স দেওয়া, কাজ এখনো শেষ হয়নি:</b> {len(waiting)} টি, {pl_money(money)}৳ "
                       "(শেষ করে বিক্রি ধরলে এই লস উঠে আসতে পারে)")
        for r in old_gmail_db:
            sp = float(r.get("sp") or 0)
            paid = float(r.get("adv") or 0) + float(r.get("fin") or 0)
            if r.get("s") == "late" and inside(r.get("ld")) and paid - float(r.get("lc") or 0) > 0.005:
                back = float(r.get("lc") or 0)
                lost = max(paid - back, 0)
                late_loss += lost
                late.append(f"{r.get('e')} • দেওয়া {pl_money(paid)}৳, ফেরত {pl_money(back)}৳")
            if r.get("s") == "ok" and "fin" in r and inside(r.get("rd")):
                if sp <= 0:
                    nosp.append(str(r.get("e")))
                    nosp_loss += paid
                elif sp < paid:
                    low.append(f"{r.get('e')} • কেনা {pl_money(paid)}৳, বিক্রি {pl_money(sp)}৳")
                    low_loss += paid - sp
    else:
        for e in activity_log:
            if e.get("k") != key or e.get("s") not in ("ok", "late"):
                continue
            sp, pr = float(e.get("sp") or 0), float(e.get("pr") or 0)
            name = e.get("i") or e.get("f") or f"User {e.get('u')}"
            if e.get("s") == "ok" and inside(e.get("rd") or e.get("d")):
                if sp <= 0:
                    nosp.append(name)
                    nosp_loss += pr
                elif sp < pr:
                    low.append(f"{name} • কেনা {pl_money(pr)}৳, বিক্রি {pl_money(sp)}৳")
                    low_loss += pr - sp
            if (e.get("s") == "late" and inside(e.get("ld") or e.get("rd") or e.get("d"))
                    and pr - float(e.get("lc") or 0) > 0.005):
                back = float(e.get("lc") or 0)
                late_loss += max(pr - back, 0)
                why = f" • কারণ: {e['why']}" if e.get("why") else ""
                late.append(f"{name} • দেওয়া {pl_money(pr)}৳, ফেরত {pl_money(back)}৳{why}")

    if late:
        out.append(f"⚠️ <b>আইডি নষ্ট, কিন্তু পুরো টাকা কাটা যায়নি:</b> {len(late)} টি, লস {pl_money(late_loss)}৳")
        out += _pl_examples(late)
    if nosp:
        out.append(f"❗ <b>বিক্রির দাম সেট করা ছিল না:</b> {len(nosp)} টি, খরচ {pl_money(nosp_loss)}৳ কিন্তু আয় ০")
        out += _pl_examples(nosp)
    if low:
        out.append(f"📉 <b>কেনা দামের চেয়ে কমে বিক্রি:</b> {len(low)} টি, লস {pl_money(low_loss)}৳")
        out += _pl_examples(low)
    return out


def pl_why_view(spec, key=""):
    r = profit_range(spec)
    if r is None:
        return None
    a, b, label = r
    c = profit_calc(a, b)
    back = [ibtn("⬅️ লাভ-ক্ষতিতে ফিরুন", f"pl:{spec}")]

    if key in PL_ITEMS:
        net = _pl_item_net(c, key, a, b)
        reasons = pl_reasons(c, key, a, b)
        lines = [f"❓ <b>{PL_ITEMS[key]}</b>", f"📆 {label}", f"<b>{_pl_result(net)}</b>", "━━━━━━━━━━━━━━"]
        if reasons:
            lines += reasons
        else:
            lines.append("👍 এই সময়ে লসের কোনো কারণ পাওয়া যায়নি।")
        rows = [[ibtn("⬅️ সব আইটেম", f"plw:{spec}:")], back]
    else:
        lines = ["❓ <b>কোথায় লস হয়েছে?</b>", f"📆 {label}", "👇 কারণ দেখতে আইটেমে চাপ দিন", ""]
        rows = []
        for k, name in PL_ITEMS.items():
            net = _pl_item_net(c, k, a, b)
            lines.append(f"{name}: <b>{_pl_result(net)}</b>")
            mark = "❌" if net < 0 else "⚠️" if pl_reasons(c, k, a, b) else "✅"
            btn = ibtn(f"{mark} {name}", f"plw:{spec}:{k}", RED if net < 0 else None)
            if rows and len(rows[-1]) < 2:
                rows[-1].append(btn)
            else:
                rows.append([btn])
        rows.append(back)

    while len("\n".join(lines)) > 3900:
        lines.pop()
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def pl_shop_view(spec):
    """হটমেইল, আউটলুক, প্রক্সি: কয়টা বিক্রি, কত টাকায় কেনা, কত টাকায় বিক্রি, লাভ-ক্ষতি।"""
    r = profit_range(spec)
    if r is None:
        return None
    a, b, label = r
    sa, sb = a.strftime("%Y-%m-%d"), b.strftime("%Y-%m-%d")
    lines = ["🛒 <b>মেইল ও প্রক্সির হিসাব</b>", f"📆 {label}"]
    tn, ti, te, nocost, idle = 0, 0.0, 0.0, 0, []
    for pid, (_cat, name) in SHOP_PRODUCTS.items():
        sales = [x for x in shop_sales() if x.get("p") == pid and sa <= x["d"] <= sb]
        if not sales:
            idle.append(name)
            continue
        inc = sum(float(x.get("sp") or 0) for x in sales)
        exp = sum(float(x.get("cp") or 0) for x in sales)
        miss = sum(1 for x in sales if not x.get("cp"))
        tn, ti, te, nocost = tn + len(sales), ti + inc, te + exp, nocost + miss
        lines += ["", f"<b>{name}</b>: {len(sales)} টি বিক্রি",
                  f"কেনা {pl_money(exp)}৳ • বিক্রি {pl_money(inc)}৳ • <b>{_pl_result(inc - exp)}</b>"]
        if miss:
            lines.append(f"⚠️ {miss} টির কেনা দাম দেওয়া নেই")
    lines += ["", "━━━━━━━━━━━━━━", f"📦 মোট বিক্রি: <b>{tn}</b> টি",
              f"🧾 মোট কেনা: <b>{pl_money(te)}৳</b>", f"💰 মোট বিক্রি: <b>{pl_money(ti)}৳</b>",
              f"<b>{_pl_result(ti - te)}</b>"]
    if nocost:
        lines.append("❗ কেনা দাম না দেওয়া পর্যন্ত এই লাভ আসলের চেয়ে বেশি দেখাবে।")
    if idle:
        lines += ["", "<i>বিক্রি হয়নি: " + ", ".join(idle) + "</i>"]

    def p(title, key):
        return ibtn(title, f"plm:{key}", BLUE if key == spec else None)
    return "\n".join(lines), InlineKeyboardMarkup([
        [p("আজ", "today"), p("গতকাল", "yest"), p("৭ দিন", "7")],
        [p("এই মাস", "month"), p("সব সময়", "all")],
        [ibtn("🧾 কেনা দাম দিন / বদলান", "shop:a:home", GREEN)],
        [ibtn("💰 সব লাভ-ক্ষতি", "pl:today"), ibtn("🏠 মেইন মেনু", "adm:home")],
    ])


async def pl_extra_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if update.effective_user.id != ADMIN_ID:
        return
    parts = (query.data or "").split(":")
    if parts[0] == "plm":
        view = pl_shop_view(parts[1])
    else:
        view = pl_why_view(parts[1], parts[2] if len(parts) > 2 else "")
    if view is None:
        return
    try:
        await query.edit_message_text(view[0], parse_mode="HTML", reply_markup=view[1])
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            await query.message.reply_text(view[0], parse_mode="HTML", reply_markup=view[1])


def profit_markup(spec):
    def b(t, s):
        return ibtn(t, f"pl:{s}", BLUE if spec == s else None)
    return InlineKeyboardMarkup([
        [b("📅 আজ", "today"), b("গতকাল", "yest"), b("৭ দিন", "7")],
        [b("এই মাস", "month"), b("৬ মাস", "6m"), b("১ বছর", "1y")],
        [b("সব সময়", "all")],
        [ibtn("❓ কেন লস হলো?", f"plw:{spec}:", RED)],
        [ibtn("🛒 মেইল ও প্রক্সির হিসাব", "plm:today", GREEN)],
        [ibtn("🛒 Buy পণ্যের কেনা দাম", "shop:a:home", GREEN)],
        [ibtn("🏠 মেইন মেনু", "adm:home")],
    ])


async def profit_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/profit — আজকের লাভ-ক্ষতি। /profit yest | 7 | month | 6m | 1y | all | 02-12"""
    if update.effective_user.id != ADMIN_ID:
        return
    spec = (context.args[0].strip().lower() if context.args else "today")
    spec = {"gotokal": "yest", "yesterday": "yest", "week": "7", "6": "6m", "year": "1y", "12m": "1y"}.get(spec, spec)
    text = profit_text(spec)
    if text is None:
        await update.message.reply_text("ব্যবহার: /profit  বা  /profit yest | 7 | month | 6m | 1y | all | 02-12")
        return
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=profit_markup(spec))


async def profit_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if update.effective_user.id != ADMIN_ID:
        await query.answer()
        return
    await query.answer()
    spec = (query.data or "pl:today").split(":", 1)[1]
    text = profit_text(spec)
    if text is None:
        return
    try:
        await query.edit_message_text(text, parse_mode="HTML", reply_markup=profit_markup(spec))
    except BadRequest:
        pass   # একই লেখা আবার চাপলে টেলিগ্রাম এরর দেয়; ঠিক আছে


async def plbonus_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/plbonus on|off — বোনাস খরচ নিট লাভ-ক্ষতিতে ধরা হবে কি না"""
    if update.effective_user.id != ADMIN_ID:
        return
    arg = (context.args[0].lower() if context.args else "")
    if arg in ("on", "off"):
        settings["pl_count_bonus"] = (arg == "on")
        save_json_file(SETTINGS_FILE, settings)
    now = bool(settings.get("pl_count_bonus", True))
    await update.message.reply_text(
        f"🎁 বোনাস খরচ নিট হিসাবে: {'✅ ধরা হচ্ছে' if now else '❌ ধরা হচ্ছে না'}\n"
        "বদলাতে: /plbonus on  অথবা  /plbonus off")


def _parse_ledger_args(args):
    if not args:
        return None
    try:
        amt = to_num(args[0].translate(BN_DIGITS))
    except ValueError:
        return None
    if amt <= 0:
        return None
    return amt, " ".join(args[1:]).strip()


async def income_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/income 500 পুরনো জিমেইল বিক্রি — হাতে আয় যোগ"""
    if update.effective_user.id != ADMIN_ID:
        return
    r = _parse_ledger_args(context.args)
    if not r:
        await update.message.reply_text("ব্যবহার: /income [টাকা] [কিসের আয়]\nউদাহরণ: /income 500 পুরনো জিমেইল বিক্রি")
        return
    nid = ledger_add("income", r[0], r[1] or "আয়")
    await update.message.reply_text(f"✅ আয় যোগ হয়েছে: {adm_num(r[0])} টাকা (আইডি {nid})\nভুল হলে /delentry {nid}")


async def expense_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/expense 200 প্রক্সি/সিম খরচ — হাতে খরচ যোগ"""
    if update.effective_user.id != ADMIN_ID:
        return
    r = _parse_ledger_args(context.args)
    if not r:
        await update.message.reply_text("ব্যবহার: /expense [টাকা] [কিসের খরচ]\nউদাহরণ: /expense 200 প্রক্সি খরচ")
        return
    nid = ledger_add("expense", r[0], r[1] or "খরচ")
    await update.message.reply_text(f"✅ খরচ যোগ হয়েছে: {adm_num(r[0])} টাকা (আইডি {nid})\nভুল হলে /delentry {nid}")


async def ledger_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/ledger — আজকের খাতার এন্ট্রি। /ledger all — সর্বশেষ ২৫টি"""
    if update.effective_user.id != ADMIN_ID:
        return
    show_all = bool(context.args and context.args[0].lower() == "all")
    today = bd_now().strftime("%Y-%m-%d")
    rows = [x for x in profit_ledger if show_all or x.get("d") == today][-25:]
    if not rows:
        await update.message.reply_text("📭 খাতায় কোনো এন্ট্রি নেই।")
        return
    out = ["📒 <b>খাতা</b>\n"]
    for x in rows:
        sign = "➕" if x["y"] == "income" else "➖"
        out.append(f"{x['i']}. {sign} {adm_num(x['a'])} টাকা — {esc(x.get('n') or '')} <i>({x['d'][5:]})</i>{' 🤖' if x.get('au') else ''}")
    out.append("\n🤖 = অটো (বোনাস)। মুছতে: /delentry [আইডি]")
    await update.message.reply_text("\n".join(out), parse_mode="HTML")


async def delentry_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/delentry 5 — খাতার একটি এন্ট্রি মোছে"""
    if update.effective_user.id != ADMIN_ID:
        return
    try:
        nid = int(context.args[0])
    except Exception:
        await update.message.reply_text("ব্যবহার: /delentry [আইডি] (আইডি দেখতে /ledger)")
        return
    for i, x in enumerate(profit_ledger):
        if int(x.get("i", -1)) == nid:
            profit_ledger.pop(i)
            save_json_file(PROFIT_FILE, profit_ledger)
            await update.message.reply_text(f"🗑️ আইডি {nid} মুছে ফেলা হয়েছে।")
            return
    await update.message.reply_text("⚠️ এই আইডি পাওয়া যায়নি।")



# ============ 💼 কাজের টাকা: কার ব্যালেন্সে কত ============
# কাজ করেছে   = অ্যাডমিন অন্তত একটি কাজ সম্পূর্ণ করেছেন (বা /add দিয়ে কাজের টাকা দিয়েছেন)
# শুধু রেফার  = নিজে কোনো কাজ করেনি, রেফার বোনাস পেয়েছে
# কাজ ছাড়া   = কাজও নেই, রেফার আয়ও নেই (যেমন শুধু জয়েনিং বোনাস, বা /refund দিয়ে দেওয়া টাকা)
WB_PAGE = 15
WB_TITLE = {"w": "💼 কাজ করে টাকা পাওয়া ইউজার", "r": "🎁 শুধু রেফার থেকে আয়", "n": "🪙 কাজ ছাড়া ব্যালেন্স (জয়েন বোনাস ইত্যাদি)"}
WB_TAB = {"w": "💼 কাজের", "r": "🎁 রেফার", "n": "🪙 কাজ ছাড়া"}


def wb_group(st):
    if any(int(st.get(k, 0) or 0) > 0 for k in ("completed", "gmail_completed", "fb_completed")):
        return "w"
    if float(st.get("ref_earnings", 0) or 0) > 0:
        return "r"
    return "n"


def wb_rows():
    """ব্যালেন্স আছে এমন ইউজারদের তিন ভাগে সাজায় (বেশি ব্যালেন্স আগে)। ডাটা বদলায় না।"""
    groups = {"w": [], "r": [], "n": []}
    for uid, st in user_data_db.items():
        bal = round(float(st.get("balance", 0) or 0), 2)
        if bal <= 0 or str(uid) == str(ADMIN_ID):
            continue
        groups[wb_group(st)].append((int(uid), bal, st))
    for rows in groups.values():
        rows.sort(key=lambda r: (-r[1], r[0]))
    return groups


async def wb_fill_names(context, rows):
    """যাদের নাম সেভ নেই, টেলিগ্রাম থেকে এনে সেভ করে (শুধু যে পাতা দেখা হচ্ছে)।"""
    missing = [(uid, st) for uid, _b, st in rows if not st.get("name") and not st.get("username")]
    if not missing:
        return
    chats = await asyncio.gather(*(context.bot.get_chat(uid) for uid, _ in missing), return_exceptions=True)
    changed = False
    for (_uid, st), chat in zip(missing, chats):
        if isinstance(chat, BaseException):
            continue
        name = " ".join(x for x in (chat.first_name, chat.last_name) if x)
        if name or chat.username:
            st["name"], st["username"] = name, chat.username or ""
            changed = True
    if changed:
        save_user_stats()


async def wb_view(context, group, page):
    groups = wb_rows()
    rows = groups[group]
    pages = max(1, (len(rows) + WB_PAGE - 1) // WB_PAGE)
    page = max(0, min(page, pages - 1))
    chunk = rows[page * WB_PAGE:(page + 1) * WB_PAGE]
    await wb_fill_names(context, chunk)

    lines = [
        f"<b>{WB_TITLE[group]}</b>",
        f"👥 <b>{len(rows)}</b> জন  |  💰 মোট ব্যালেন্স: <b>{adm_num(sum(r[1] for r in rows))}</b> টাকা",
    ]
    if group == "w":
        lines.append("<i>এদের পুরো ব্যালেন্স দেখানো হচ্ছে (আগে পাওয়া বোনাস থাকলে সেটাসহ)।</i>")
    if not rows:
        lines.append("\n📭 এই তালিকায় এখন কেউ নেই।")
    for i, (uid, bal, st) in enumerate(chunk, page * WB_PAGE + 1):
        name = esc((st.get("name") or "নাম নেই")[:40])
        uname = f" (@{esc(st['username'])})" if st.get("username") else ""
        wd = float(st.get("wd_pending", 0) or 0)
        extra = f"  |  ⏳ উইথড্রে: {adm_num(wd)}" if wd > 0 else ""
        blocked = " 🚫" if uid in blocked_users else ""
        lines.append(
            f"\n{i}. <b>{name}</b>{uname}{blocked}\n"
            f"     💰 <b>{adm_num(bal)}</b> টাকা{extra}\n"
            f"     🆔 <code>{uid}</code>"
        )
    if chunk:
        lines.append("\n👇 নম্বরে চাপলে ইউজার কার্ড খুলবে")

    nums = [ibtn(str(i), f"adm:u:{r[0]}") for i, r in enumerate(chunk, page * WB_PAGE + 1)]
    kb = [nums[i:i + 5] for i in range(0, len(nums), 5)]
    nav = []
    if page > 0:
        nav.append(ibtn("◀️ আগে", f"adm:wb:{group}:{page - 1}"))
    if pages > 1:
        nav.append(ibtn(f"📄 {page + 1}/{pages}", f"adm:wb:{group}:{page}"))
    if page < pages - 1:
        nav.append(ibtn("পরে ▶️", f"adm:wb:{group}:{page + 1}"))
    if nav:
        kb.append(nav)
    kb.append([
        ibtn(f"{'✅ ' if k == group else ''}{WB_TAB[k]} ({len(groups[k])})", f"adm:wb:{k}:0", GREEN if k == group else None)
        for k in ("w", "r", "n")
    ])
    kb.append([ibtn("📥 পুরো লিস্ট ফাইলে", f"adm:wbf:{group}", BLUE)])
    kb.append([ibtn("🔄 রিফ্রেশ", f"adm:wb:{group}:{page}"), ibtn("🏠 মেইন মেনু", "adm:home")])
    return "\n".join(lines), InlineKeyboardMarkup(kb)


def wb_file_text(group):
    rows = wb_rows()[group]
    out = [WB_TITLE[group], f"মোট: {len(rows)} জন | {adm_num(sum(r[1] for r in rows))} টাকা",
           bd_now().strftime("%Y-%m-%d %H:%M"), ""]
    for i, (uid, bal, st) in enumerate(rows, 1):
        uname = f" (@{st['username']})" if st.get("username") else ""
        out.append(f"{i}. {st.get('name') or 'নাম নেই'}{uname} | UID: {uid} | {adm_num(bal)} টাকা")
    return "\n".join(out)


# ============ 🧰 অ্যাডমিন প্যানেল: সব কমান্ড বাটনে ============
# বাটন চাপলে আগের কমান্ডের কোডই চলে, তাই হিসাব ও আচরণ হুবহু একই থাকে।
# key: (বাটনের নাম, হ্যান্ডলার, কমান্ড, কী লিখতে হবে (None = সাথে সাথে চলে), নিশ্চিত করতে হবে কি না)
_UID = "User_ID"


def adm_tools():
    rej = "User_ID [UID/জিমেইল/@ইউজারনেম] [কারণ]\n(চাইলে ছবি/ভিডিওর ক্যাপশনে একইভাবে লিখে পাঠান)"
    bad = "User_ID [UID/জিমেইল/@ইউজারনেম] [কারণ]"
    return {
        "msg": ("✉️ ইউজারকে মেসেজ", admin_send_message, "/msg", "User_ID লেখা\n(ছবি/ভয়েস/ভিডিও হলে ক্যাপশনে লিখুন)", False),
        "aimsg": ("⚡ Ai মেসেজ", admin_ai_message, "/aimsg", "User_ID লেখা", False),
        "notice": ("📢 নোটিশ", notice_command, "/notice", "নোটিশের লেখা\n(ছবি/ভয়েস/ভিডিও হলে ক্যাপশনে লিখুন)", False),
        "online": ("🟢 অনলাইন নোটিশ", online_notice, "/online", None, True),
        "paid": ("🧾 পেমেন্ট প্রুফ পাঠান", None, "/paid", "পেমেন্টের ছবি পাঠান, ক্যাপশনে লিখুন: User_ID [বার্তা]", False),

        "info": ("ℹ️ ইউজারের তথ্য", user_info, "/info", _UID, False),
        "users": ("👥 মোট ইউজার", total_users, "/users", None, False),
        "add": ("✅ কাজের টাকা দিন", add_balance, "/add", "User_ID টাকা", False),
        "cut": ("➖ টাকা কাটুন", cut_balance, "/cut", "User_ID টাকা", False),
        "refund": ("🎁 টাকা ফেরত", refund_balance, "/refund", "User_ID টাকা", False),
        "gift": ("🏆 গিফটের টাকা দিন", gift_cmd, "/gift", "User_ID টাকা [বার্তা]", False),
        "block": ("🚫 ব্লক করুন", block_user_cmd, "/block", _UID, False),
        "unblock": ("🔓 আনব্লক করুন", unblock_user_cmd, "/unblock", _UID, False),
        "tag": ("🏷️ ট্যাগ দিন", tag_cmd, "/tag", "User_ID ট্যাগ", False),
        "untag": ("ট্যাগ সরান", untag_cmd, "/untag", "User_ID ট্যাগ", False),
        "note": ("📝 নোট লিখুন", note_cmd, "/note", "User_ID লেখা", False),
        "notes": ("📒 নোট দেখুন", notes_cmd, "/notes", _UID, False),
        "delnote": ("🗑️ নোট মুছুন", delnote_cmd, "/delnote", "User_ID নোট-নম্বর", False),
        "autotag": ("🤖 অটো ট্যাগ", autotag_cmd, "/autotag", None, False),

        "fblist": ("📋 FB স্টক তালিকা", list_fb_accounts, "/fblist", None, False),
        "delfb": ("🗑️ FB নম্বর ধরে মুছুন", del_fb_account, "/delfb", "নম্বর (একাধিক হলে: 1 4 7)", False),
        "fbpass": ("🔑 FB পাসওয়ার্ড", change_fb_pass_cmd, "/fbpass", "all নতুনপাস  অথবা  নম্বর নতুনপাস", False),
        "clearfb": ("⚠️ সব FB মুছুন", clear_fb_accounts, "/clearfb", None, True),
        "addig": ("➕ IG ইউজারনেম", add_ig_usernames_cmd, "/addig", "ইউজারনেমগুলো (স্পেস বা আলাদা লাইনে)", False),
        "addigtask": ("➕ IG কাজ", add_ig_task, "/addigtask", "কাজের বিবরণ", False),
        "iglist": ("📋 IG তালিকা", list_ig_tasks, "/iglist", None, False),
        "delig": ("🗑️ IG নম্বর ধরে মুছুন", del_ig_task, "/delig", "নম্বর (একাধিক হলে: 1 4 7)", False),
        "igpass": ("🔑 IG পাসওয়ার্ড", change_ig_pass_cmd, "/igpass", "all নতুনপাস  অথবা  নম্বর নতুনপাস", False),
        "clearigtasks": ("⚠️ সব IG মুছুন", clear_ig_tasks, "/clearigtasks", None, True),
        "addtiktokname": ("➕ Tiktok নাম", add_tiktok_names_cmd, "/addtiktokname", "নামগুলো (প্রতি লাইনে একটি)", False),
        "addtiktokpass": ("➕ Tiktok পাসওয়ার্ড", add_tiktok_passwords_cmd, "/addtiktokpass", "পাসওয়ার্ডগুলো (প্রতি লাইনে একটি)", False),
        "tiktokstock": ("📦 Tiktok স্টক", tiktok_stock_cmd, "/tiktokstock", None, False),
        "cleartiktok": ("⚠️ সব Tiktok মুছুন", clear_tiktok_stock_cmd, "/cleartiktok", None, True),
        "addtask": ("➕ জিমেইল কাজ", add_task, "/addtask", "কাজের বিবরণ", False),
        "cleartasks": ("⚠️ সব জিমেইল মুছুন", clear_tasks, "/cleartasks", None, True),
        "rejectg": ("❌ জিমেইল রিজেক্ট", reject_gmail, "/rejectg", rej, False),
        "rejectfb": ("❌ FB রিজেক্ট", reject_facebook, "/rejectfb", rej, False),
        "rejectig": ("❌ IG রিজেক্ট", reject_instagram, "/rejectig", rej, False),
        "badg": ("⚠️ জিমেইল পরে নষ্ট", late_bad_gmail, "/badg", bad, False),
        "badfb": ("⚠️ FB পরে নষ্ট", late_bad_facebook, "/badfb", bad, False),
        "badig": ("⚠️ IG পরে নষ্ট", late_bad_instagram, "/badig", bad, False),
        "reasons": ("📝 রিজেক্টের কারণ", reasons_cmd, "/reasons", None, False),
        "addreason": ("➕ কারণ যোগ", addreason_cmd, "/addreason", "কারণের লেখা", False),
        "delreason": ("🗑️ কারণ মুছুন", delreason_cmd, "/delreason", "কারণের নম্বর", False),

        "income": ("➕ আয় যোগ", income_cmd, "/income", "টাকা কিসের-আয়", False),
        "expense": ("➖ খরচ যোগ", expense_cmd, "/expense", "টাকা কিসের-খরচ", False),
        "ledger": ("📒 আজকের খাতা", ledger_cmd, "/ledger", None, False),
        "ledgerall": ("📚 পুরো খাতা", ledger_cmd, "/ledger all", None, False),
        "delentry": ("🗑️ এন্ট্রি মুছুন", delentry_cmd, "/delentry", "এন্ট্রির আইডি", False),
        "plbonus": ("🎁 বোনাস হিসাবে ধরা", plbonus_cmd, "/plbonus", "on  অথবা  off", False),
        "dailyreport": ("🗓️ ডেইলি রিপোর্ট দেখুন", dailyreport_cmd, "/dailyreport", None, False),
        "reporttime": ("⏰ রিপোর্টের সময়", reporttime_cmd, "/reporttime", "যেমন 23:30  অথবা  on / off", False),

        "setrefgmail": ("👥 রেফারে কয়টি জিমেইল", set_ref_gmail, "/setrefgmail", "সংখ্যা", False),
        "supmsg": ("👮 সাপোর্ট বার্তা লিখুন", set_support_message, "/setsupportmsg", "পুরো বার্তা", False),
        "supreset": ("♻️ সাপোর্ট বার্তা ডিফল্ট", reset_support_message, "/resetsupportmsg", None, False),
        "reftext": ("✏️ রেফারেলের লেখা", set_referral_text, "/setreferraltext", "অতিরিক্ত লেখা", False),
        "refclear": ("🧹 রেফারেল লেখা মুছুন", clear_referral_text, "/clearreferraltext", None, False),
        "setemoji": ("😀 ইমোজি সেট", set_emoji_cmd, "/setemoji", "নাম (check/troll/siren/cry) তারপর কাস্টম ইমোজি বা off", False),
        "emojiid": ("🔢 ইমোজি আইডি", emoji_id_cmd, "/emojiid", "কাস্টম ইমোজি পাঠান", False),
        "wdicon": ("🖼️ উইথড্র লোগো", set_wd_icon, "/wdicon", "bkash/nagad/recharge/binance তারপর কাস্টম ইমোজি বা off", False),
        "restore": ("♻️ ব্যাকআপ ফিরিয়ে আনুন", None, "/restore", "ব্যাকআপ ফাইলটা পাঠান", False),
        "prices": (CMD_HELP["prices"], prices_panel, "/prices", None, False),
        "showprices": (CMD_HELP["showprices"], prices_panel, "/showprices", None, False),
        "admin": (CMD_HELP["admin"], admin_panel_cmd, "/admin", None, False),
        "commands": (CMD_HELP["commands"], commands_cmd, "/commands", None, False),
        "bonus": (CMD_HELP["bonus"], nx_panel_cmd, "/bonus", None, False),
        "activity": (CMD_HELP["activity"], activity_cmd, "/activity", None, False),
        "tags": (CMD_HELP["tags"], tags_cmd, "/tags", None, False),
        "deposits": (CMD_HELP["deposits"], deposits_cmd, "/deposits", None, False),
        "review": (CMD_HELP["review"], review_cmd, "/review", None, False),
        "bulk": (CMD_HELP["bulk"], bulk_cmd, "/bulk", None, False),
        "fraud": (CMD_HELP["fraud"], fraud_cmd, "/fraud", None, False),
        "fbpanel": (CMD_HELP["fbpanel"], fb_panel_cmd, "/fbpanel", None, False),
        "igpanel": (CMD_HELP["igpanel"], ig_panel_cmd, "/igpanel", None, False),
        "shop": (CMD_HELP["shop"], shop_cmd, "/shop", None, False),
        "report": (CMD_HELP["report"], report_cmd, "/report", None, False),
        "profit": (CMD_HELP["profit"], profit_cmd, "/profit", None, False),
        "export": (CMD_HELP["export"], export_cmd, "/export", None, False),
        "backup": (CMD_HELP["backup"], backup_command, "/backup", None, False),
        "backupcheck": (CMD_HELP["backupcheck"], backupcheck_command, "/backupcheck", None, False),
        "start": (CMD_HELP["start"], start, "/start", None, False),
        "profile": (CMD_HELP["profile"], profile_command, "/profile", None, False),
        "leaderboard": (CMD_HELP["leaderboard"], lb_cmd, "/leaderboard", None, False),
        "language": (CMD_HELP["language"], language_cmd, "/language", None, False),
        "mypurchases": (CMD_HELP["mypurchases"], mypurchases_cmd, "/mypurchases", None, False),
        "cancel": (CMD_HELP["cancel"], adm_cancel_tool, "/cancel", None, False),
        "setdeposit": (CMD_HELP["setdeposit"], dep_panel_cmd, "/setdeposit", None, False),
        "setprice": (CMD_HELP["setprice"], set_price, "/setprice", "নাম টাকা  (যেমন: gmail 16)", False),
        "cutnotice": (CMD_HELP["cutnotice"], cut_notice_setting, "/cutnotice", "on  অথবা  off", False),
        "depcancel": (CMD_HELP["depcancel"], dep_cancel_cmd, "/depcancel", "ডিপোজিট আইডি", False),
        "depunblock": (CMD_HELP["depunblock"], dep_unblock_cmd, "/depunblock", "User_ID", False),
        "rejecttt": (CMD_HELP["rejecttt"], reject_tiktok, "/rejecttt", "User_ID [ইউজারনেম] [কারণ]", False),
        "badtt": (CMD_HELP["badtt"], late_bad_tiktok, "/badtt", "User_ID [ইউজারনেম] [কারণ]", False),
        "addfb": (CMD_HELP["addfb"], add_fb_account, "/addfb", "নাম | পদবি | পাসওয়ার্ড  (প্রতি লাইনে একটি)", False),
        "addstock": (CMD_HELP["addstock"], addstock_cmd, "/addstock", "পণ্যের কোড  (যেমন: hm)", False),
        "setcost": (CMD_HELP["setcost"], setcost_cmd, "/setcost", "কোড টাকা  (যেমন: hm 0.50)", False),
        "buyhistory": (CMD_HELP["buyhistory"], buyhistory_cmd, "/buyhistory", "User_ID", False),
        "bc": (CMD_HELP["bc"], bc_command, "/bc", "সবার কাছে যে মেসেজ যাবে (ছবি হলে ক্যাপশনে)", False),
        "setsupportuser": (CMD_HELP["setsupportuser"], set_support_username, "/setsupportuser", "সাপোর্টের ইউজারনেম", False),
    }


# ---- প্রতিটি কমান্ড/বাটন কী কাজে লাগে (মেনুতে নামের নিচে দেখায়) ----
ADM_TOOL_DESC = {
    # 💬 মেসেজ ও নোটিশ
    "msg": "একজন ইউজারকে সরাসরি মেসেজ (লেখা/ছবি/ভয়েস/ভিডিও) পাঠায়",
    "aimsg": "ইউজারকে মেসেজ পাঠায়, সবার উপরে \"Ai মেসেজ ⚡\" লেখা দেখায়",
    "notice": "সব ইউজারকে একসাথে নোটিশ পাঠায়",
    "online": "সবাইকে জানায় যে বট এখন অনলাইনে আছে",
    "paid": "পেমেন্টের ছবি ইউজারকে প্রুফ হিসেবে পাঠায়",
    # 👤 ইউজার টুল
    "info": "একজন ইউজারের ব্যালেন্স, কাজ ও পুরো তথ্য দেখায়",
    "users": "বটে মোট কতজন ইউজার আছে দেখায়",
    "add": "কাজ সম্পূর্ণ ধরে ইউজারের ব্যালেন্সে টাকা যোগ করে (পেন্ডিং কমে)",
    "cut": "ইউজারের ব্যালেন্স থেকে টাকা কাটে",
    "refund": "বোনাস/ফেরত হিসেবে শুধু ব্যালেন্সে টাকা যোগ করে",
    "block": "ইউজারকে ব্লক করে, সে আর বট চালাতে পারবে না",
    "unblock": "ব্লক করা ইউজারকে আবার চালু করে",
    "tag": "ইউজারকে ট্যাগ (লেবেল) দেয়",
    "untag": "ইউজার থেকে ট্যাগ সরায়",
    "note": "ইউজারের নামে নিজের জন্য নোট লিখে রাখে",
    "notes": "ইউজারের সব নোট দেখায়",
    "delnote": "ইউজারের একটা নোট মুছে ফেলে",
    "autotag": "নিয়ম মেনে ইউজারদের নিজে থেকে ট্যাগ দেয় (চালু/বন্ধ/এখনই যাচাই)",
    # 📦 কাজ ও স্টক
    "addtask": "জিমেইলের নতুন কাজ যোগ করে",
    "cleartasks": "জিমেইলের সব কাজ মুছে ফেলে",
    "fblist": "ফেসবুক স্টকের অ্যাকাউন্টের তালিকা দেখায়",
    "delfb": "নম্বর দিয়ে ফেসবুক স্টক থেকে অ্যাকাউন্ট মুছে",
    "fbpass": "ফেসবুক স্টকের পাসওয়ার্ড বদলায় (সবার বা একটার)",
    "clearfb": "ফেসবুক স্টকের সব অ্যাকাউন্ট মুছে ফেলে",
    "iglist": "ইনস্টাগ্রামের ইউজারনেমের তালিকা দেখায়",
    "addig": "ইনস্টাগ্রামের নতুন ইউজারনেম যোগ করে",
    "addigtask": "ইনস্টাগ্রামের নতুন কাজ যোগ করে",
    "delig": "নম্বর দিয়ে ইনস্টাগ্রাম কাজ মুছে",
    "igpass": "ইনস্টাগ্রামের পাসওয়ার্ড বদলায় (সবার বা একটার)",
    "clearigtasks": "ইনস্টাগ্রামের সব কাজ মুছে ফেলে",
    "addtiktokname": "Tiktok স্টকে নাম যোগ করে (প্রতি লাইনে একটি, আগের ব্যবহৃত নাম বাদ যায়)",
    "addtiktokpass": "Tiktok স্টকে পাসওয়ার্ড যোগ করে (প্রতি লাইনে একটি, আগের ব্যবহৃত পাসওয়ার্ড বাদ যায়)",
    "tiktokstock": "Tiktok স্টকে কতটি নাম/পাসওয়ার্ড আছে আর কতটি ব্যবহৃত হয়েছে দেখায়",
    "cleartiktok": "স্টকে বাকি থাকা সব Tiktok নাম ও পাসওয়ার্ড মুছে ফেলে (ব্যবহৃতগুলো থাকে)",
    "rejectg": "জিমেইল জমা রিজেক্ট করে ইউজারকে কারণ জানায়",
    "rejectfb": "ফেসবুক জমা রিজেক্ট করে ইউজারকে কারণ জানায়",
    "rejectig": "ইনস্টাগ্রাম জমা রিজেক্ট করে ইউজারকে কারণ জানায়",
    "badg": "সম্পূর্ণ হওয়া জিমেইল পরে নষ্ট হলে টাকা কাটে ও ইউজারকে জানায়",
    "badfb": "সম্পূর্ণ হওয়া ফেসবুক পরে নষ্ট হলে টাকা কাটে ও ইউজারকে জানায়",
    "badig": "সম্পূর্ণ হওয়া ইনস্টাগ্রাম পরে নষ্ট হলে টাকা কাটে ও ইউজারকে জানায়",
    "reasons": "রিজেক্টের তৈরি কারণগুলোর তালিকা দেখায়",
    "addreason": "রিজেক্টের জন্য নতুন কারণ যোগ করে",
    "delreason": "রিজেক্টের একটা কারণ মুছে ফেলে",
    # 📒 খাতা ও রিপোর্ট
    "income": "হাতে আয় যোগ করে (লাভ-ক্ষতির হিসাবে ধরা হয়)",
    "expense": "হাতে খরচ যোগ করে (লাভ-ক্ষতির হিসাবে ধরা হয়)",
    "ledger": "আজকের আয়-খরচের খাতা দেখায়",
    "ledgerall": "এ পর্যন্ত সব আয়-খরচের খাতা দেখায়",
    "delentry": "খাতার একটা ভুল এন্ট্রি মুছে ফেলে",
    "plbonus": "বোনাস খরচ নিট লাভ-ক্ষতিতে ধরা হবে কিনা ঠিক করে (on/off)",
    "dailyreport": "এখনই আজকের (বা অন্য দিনের) রিপোর্ট দেখায়",
    "reporttime": "ডেইলি রিপোর্ট কয়টায় আসবে ঠিক করে, বা বন্ধ/চালু করে",
    # 🛠️ সেটিং ও অন্যান্য
    "setrefgmail": "রেফার করা ইউজার কয়টি জিমেইল জমা দিলে রেফারকারী বোনাস পাবে তা ঠিক করে",
    "supmsg": "ইউজার সাপোর্ট বাটনে চাপলে যে বার্তা দেখবে তা লেখে",
    "supreset": "সাপোর্ট বার্তা আগের ডিফল্টে ফিরিয়ে দেয়",
    "reftext": "রেফারেল বার্তার নিচে অতিরিক্ত লেখা যোগ করে",
    "refclear": "রেফারেলের অতিরিক্ত লেখা মুছে ফেলে",
    "setemoji": "বটের মেসেজের ইমোজি (check/troll/siren/cry) বদলায়",
    "emojiid": "কাস্টম ইমোজির আইডি বের করে দেয়",
    "wdicon": "উইথড্র বাটনে বিকাশ/নগদ ইত্যাদির লোগো বসায়",
    "restore": "ব্যাকআপ ফাইল দিয়ে আগের সব ডাটা ফিরিয়ে আনে",
    "gift": "লিডারবোর্ড/পুরস্কারের টাকা ইউজারের ব্যালেন্সে যোগ করে এবং ইউজারকে মেসেজ দেয়। কাজের গণনা বদলায় না (/add এর মতো কাজ সংখ্যা বাড়ায় না)",
}

# যেসব বাটন সরাসরি অন্য প্যানেল খোলে, সেগুলোর বর্ণনা
ADM_BTN_DESC = {
    "adm:bc": "সব ইউজারকে একসাথে মেসেজ পাঠানোর প্যানেল",
    "adm:find": "নাম/ইউজারনেম/আইডি/নম্বর দিয়ে ইউজার খুঁজে কার্ড খোলে",
    "adm:bl": "ব্লক করা ইউজারদের তালিকা, সেখান থেকে আনব্লকও করা যায়",
    "adm:ug": "কে সক্রিয়, কে নিষ্ক্রিয় দেখায়, তাদের মেসেজও দেওয়া যায়",
    "adm:tl": "সব ট্যাগ ও কোন ট্যাগে কে আছে দেখায়",
    "adm:fr": "একই ইউজারের সন্দেহজনক/ডুপ্লিকেট কাজ ধরার ফ্রড চেক",
    "adm:gm": "জিমেইল কাজ যোগ, তালিকা ও মোছার মেনু",
    "adm:fb": "ফেসবুক স্টক যোগ, তালিকা ও পরিচালনার প্যানেল",
    "adm:ig": "ইনস্টাগ্রাম ইউজারনেম ও পাসওয়ার্ডের প্যানেল",
    "rv:menu": "জমা পড়া কাজ একটা একটা করে দেখে সম্পূর্ণ/রিজেক্ট করা, পরে নষ্ট ও ফাইল ডাউনলোডও এখানে",
    "adm:rv": "অনেকগুলো জমা একসাথে সম্পূর্ণ/রিজেক্ট করার বাল্ক রিভিউ",
    "pl:today": "আজকের আয়-খরচ ও নিট লাভ-ক্ষতি দেখায়",
    "adm:rep": "কাজের রিপোর্ট: কে কত কাজ জমা দিয়েছে",
    "adm:bk": "ডাটার ব্যাকআপ নিন বা আগের ব্যাকআপ দেখুন",
    "nx:a:lb": "শুধু নাম বসান, ইউজাররা 🏆 লিডারবোর্ডে দেখবে। সেরা কর্মীর তালিকাও এখানে",
    "nx:a:fl": "কেউ খুব দ্রুত বাটন/মেসেজ স্প্যাম করলে কিছুক্ষণ থামিয়ে দেয়",
    "nx:a:sk": "স্টক কমলে/শেষ হলে আপনাকে মেসেজ, আর কাজ আসলে অপেক্ষারত ইউজারকে মেসেজ",
    "nx:a:ex": "ইউজার, উইথড্র, কাজের লগ ও খাতা CSV ফাইলে নামান (Excel এ খোলে)",
}


def adm_menu_text(menu):
    title, rows = ADM_MENUS[menu]
    tools = adm_tools()
    out = [f"<b>{title}</b>", "━━━━━━━━━━"]
    for row in rows:
        for c in row:
            if isinstance(c, str):
                key = c[2:]
                label, _h, cmd, _a, confirm = tools[key]
                line = f"▪️ <b>{esc(label)}</b>"
                if cmd and cmd.startswith("/"):
                    line += f" <code>{esc(cmd)}</code>"
                d = ADM_TOOL_DESC.get(key)
                if d:
                    line += f"\n    ↳ {esc(d)}"
                if confirm:
                    line += " ⚠️"
            else:
                line = f"▪️ <b>{esc(c[0])}</b>"
                d = ADM_BTN_DESC.get(c[1])
                if d:
                    line += f"\n    ↳ {esc(d)}"
            out.append(line)
    out.append("━━━━━━━━━━\n👇 যেটা করতে চান সেটার বাটনে চাপ দিন")
    return "\n".join(out)


# (শিরোনাম, সারিগুলো) — "t:key" = উপরের টুল, বাকিগুলো আগের প্যানেলের বাটন
ADM_MENUS = {
    "msg": ("💬 মেসেজ ও নোটিশ", [
        ["t:msg", "t:aimsg"], [("📢 সবাইকে মেসেজ", "adm:bc"), "t:notice"], ["t:online", "t:paid"]]),
    "usr": ("👤 ইউজার টুল", [
        ["t:info", "t:users"], ["t:add", "t:cut"], ["t:refund", ("🔎 খুঁজুন", "adm:find")],
        ["t:block", "t:unblock"], [("🚫 ব্লক লিস্ট", "adm:bl"), ("👥 সক্রিয়তা", "adm:ug")],
        ["t:tag", "t:untag"], ["t:note", "t:notes"], ["t:delnote", "t:autotag"],
        [("🏷️ ট্যাগ তালিকা", "adm:tl"), ("🛡️ ফ্রড চেক", "adm:fr")]]),
    "work": ("📦 কাজ ও স্টক", [
        [("📧 জিমেইল মেনু", "adm:gm"), "t:addtask"], ["t:cleartasks"],
        [("📘 ফেসবুক প্যানেল", "adm:fb"), "t:fblist"], ["t:delfb", "t:fbpass"], ["t:clearfb"],
        [("📷 ইনস্টা প্যানেল", "adm:ig"), "t:iglist"], ["t:addig", "t:addigtask"],
        ["t:delig", "t:igpass"], ["t:clearigtasks"],
        [("📋 একটা একটা রিভিউ", "rv:menu"), ("📥 বাল্ক রিভিউ", "adm:rv")],
        ["t:rejectg", "t:rejectfb"], ["t:rejectig", "t:badg"], ["t:badfb", "t:badig"],
        ["t:addtiktokname", "t:addtiktokpass"], ["t:tiktokstock", "t:cleartiktok"],
        ["t:reasons", "t:addreason"], ["t:delreason"]]),
    "book": ("📒 খাতা ও রিপোর্ট", [
        [("💰 লাভ-ক্ষতি", "pl:today"), ("📊 কাজের রিপোর্ট", "adm:rep")],
        ["t:income", "t:expense"], ["t:ledger", "t:ledgerall"], ["t:delentry", "t:plbonus"],
        ["t:dailyreport", "t:reporttime"]]),
    "bonus": ("🎁 গিফট, লিডারবোর্ড ও সুরক্ষা", [
        [("🏆 লিডারবোর্ড", "nx:a:lb")],
        [("🛡️ ফ্লাড কন্ট্রোল", "nx:a:fl"), ("📦 স্টক অ্যালার্ট", "nx:a:sk")],
        [("📤 CSV এক্সপোর্ট", "nx:a:ex"), "t:gift"]]),
    "cfg": ("🛠️ সেটিং ও অন্যান্য", [
        ["t:setrefgmail", "t:wdicon"], ["t:supmsg", "t:supreset"], ["t:reftext", "t:refclear"],
        ["t:setemoji", "t:emojiid"], [("💾 ব্যাকআপ", "adm:bk"), "t:restore"]]),
}


TOOL_ALIAS = {"setsupportmsg": "supmsg", "resetsupportmsg": "supreset",
              "setreferraltext": "reftext", "clearreferraltext": "refclear"}
CAT_MENUS = []
for _i, (_title, _items) in enumerate(ADMIN_COMMAND_GROUPS):
    _keys = ["t:" + TOOL_ALIAS.get(c, c) for c, _d in _items]
    ADM_MENUS[f"g{_i}"] = (_title, [_keys[j:j + 2] for j in range(0, len(_keys), 2)])
    CAT_MENUS.append((_title, f"adm:mn:g{_i}"))
ADM_MENUS["all"] = ("📖 সব কমান্ড — বিভাগ বেছে নিন",
                    [CAT_MENUS[j:j + 2] for j in range(0, len(CAT_MENUS), 2)])
for _k, _v in CMD_HELP.items():
    ADM_TOOL_DESC.setdefault(TOOL_ALIAS.get(_k, _k), _v)


async def adm_cancel_tool(update: Update, context: ContextTypes.DEFAULT_TYPE):
    adm_clear(context)
    await update.message.reply_text("✅ প্যানেলের অপেক্ষা বাতিল। অন্য কোনো ধাপ চললে /cancel লিখুন।")


def adm_menu_of(key):
    return next((m for m, (_t, rows) in ADM_MENUS.items() if any(f"t:{key}" in r for r in rows)), None)


def adm_menu_view(menu):
    title, rows = ADM_MENUS[menu]
    tools = adm_tools()
    flat = [
        ibtn(tools[c[2:]][0], f"adm:t:{c[2:]}") if isinstance(c, str) else ibtn(c[0], c[1], BLUE)
        for row in rows for c in row
    ]
    kb = [flat[i:i + 2] for i in range(0, len(flat), 2)]
    return adm_menu_text(menu)[:4000], adm_back_markup(kb)


def adm_after_markup(key):
    menu = adm_menu_of(key)
    return InlineKeyboardMarkup([
        [ibtn("🔁 আবার", f"adm:t:{key}"), ibtn("⬅️ ফিরে যান", f"adm:mn:{menu}")],
        [ibtn("🏠 মেইন মেনু", "adm:home")],
    ])


class _CmdMessage:
    """আসল মেসেজের উপর কমান্ডের লেখা বসিয়ে দেয়; বাকি সব (reply_text, ছবি ইত্যাদি) আসল মেসেজ থেকেই আসে।"""

    def __init__(self, real, text=None, caption=None, shift=0, user=None):
        self._real = real
        self.from_user = user or real.from_user
        self.text = text
        self.caption = caption
        source = (real.caption_entities if caption is not None else real.entities) or ()
        moved = tuple(
            MessageEntity(e.type, e.offset + shift, e.length, custom_emoji_id=e.custom_emoji_id)
            for e in source if e.type == "custom_emoji"
        )
        self.entities = moved if caption is None else ()
        self.caption_entities = moved if caption is not None else ()

    def __getattr__(self, name):
        return getattr(self._real, name)


async def adm_call(context, message, handler, text=None, caption=None, shift=0, user=None):
    proxy = _CmdMessage(message, text=text, caption=caption, shift=shift, user=user)
    update = SimpleNamespace(
        message=proxy, effective_message=proxy,
        effective_user=user or message.from_user, effective_chat=message.chat,
    )
    context.args = (text if text is not None else caption or "").split()[1:]
    await handler(update, context)


async def adm_tool_press(query, context, key, confirmed=False):
    tool = adm_tools().get(key)
    if tool is None:
        return
    label, handler, cmd, ask, confirm = tool
    adm_clear(context)
    context.user_data.pop("fb_add_mode", None)
    context.user_data.pop("ig_pw_mode", None)
    back = f"adm:mn:{adm_menu_of(key)}"
    if key == "addig":
        context.user_data["ig_pw_mode"] = "add"
        await _adm_show(
            query, "<b>➕ IG ইউজারনেম যোগ</b>\n\nইউজারনেম পাঠান (প্রতি লাইনে একটা, বা .txt ফাইল)।\n"
            "আলাদা পাসওয়ার্ড চাইলে: <code>নাম|পাসওয়ার্ড</code>\nশেষ হলে ✅ চাপুন।",
            ig_mode_markup(),
        )
        return
    if ask is not None:
        adm_set_wait(context, "tool", key=key)
        await _adm_show(
            query, f"<b>{label}</b>\n" + (f"ℹ️ {esc(ADM_TOOL_DESC[key])}\n" if key in ADM_TOOL_DESC else "")
            + f"\n✍️ এখন লিখে পাঠান:\n{esc(ask)}",
            InlineKeyboardMarkup([[ibtn("❌ বাতিল", back, RED)]]),
        )
    elif confirm and not confirmed:
        await _adm_show(
            query, f"⚠️ <b>{label}</b>\n" + (f"ℹ️ {esc(ADM_TOOL_DESC[key])}\n" if key in ADM_TOOL_DESC else "")
            + "\nআপনি কি নিশ্চিত?",
            InlineKeyboardMarkup([[ibtn("✅ হ্যাঁ", f"adm:tgo:{key}", RED), ibtn("❌ না", back, GREEN)]]),
        )
    else:
        if confirm:  # দুবার চাপলে যেন দুবার না চলে
            await _adm_show(query, f"⏳ {label} চলছে...")
        await adm_call(context, query.message, handler, text=cmd, user=query.from_user)
        await query.message.reply_text("👇", reply_markup=adm_after_markup(key))


async def adm_tool_input(update, context, st):
    msg = update.message
    key = st["key"]
    tool = adm_tools().get(key)
    if tool is None:
        adm_clear(context)
        return
    _label, handler, cmd, _ask, _confirm = tool
    media_handler = {
        "msg": media_to_user, "notice": media_notice, "rejectg": reject_gmail_media,
        "rejectfb": reject_facebook_media, "rejectig": reject_instagram_media,
        "rejecttt": reject_tiktok_media, "bc": bc_media,
    }.get(key)
    has_media = bool(msg.photo or msg.video or msg.voice or msg.audio or msg.document)

    wrong = None
    if key == "paid":
        handler_to_run = handle_admin_photo if msg.photo else None
        wrong = "⚠️ ছবি পাঠান, ক্যাপশনে লিখুন: User_ID [বার্তা]"
    elif key == "restore":
        handler_to_run = restore_command if msg.document else None
        wrong = "⚠️ ব্যাকআপ ফাইলটা পাঠান।"
    elif has_media:
        handler_to_run = media_handler
        wrong = "⚠️ এখানে শুধু লেখা পাঠান।"
    else:
        handler_to_run = handler if msg.text else None
        wrong = "⚠️ লেখা পাঠান।"
    if handler_to_run is None:
        st["ts"] = time.time()
        await msg.reply_text(
            wrong, reply_markup=InlineKeyboardMarkup([[ibtn("❌ বাতিল", f"adm:mn:{adm_menu_of(key)}", RED)]])
        )
        return

    raw = (msg.caption if has_media else msg.text) or ""
    prefix = "" if raw.startswith(cmd) else cmd + " "
    adm_clear(context)
    if has_media:
        await adm_call(context, msg, handler_to_run, caption=prefix + raw, shift=len(prefix), user=msg.from_user)
    else:
        await adm_call(context, msg, handler_to_run, text=prefix + raw, shift=len(prefix), user=msg.from_user)
    await msg.reply_text("👇", reply_markup=adm_after_markup(key))


async def adm_drop_tool_wait(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """অ্যাডমিন অন্য কমান্ড দিলে বা অন্য বাটন চাপলে টুলের অপেক্ষা বাতিল, যাতে পরের লেখা ভুল জায়গায় না যায়।"""
    user = update.effective_user
    if user is None or user.id != ADMIN_ID:
        return
    text = (update.message.text or "") if update.message is not None else ""
    data = (update.callback_query.data or "") if update.callback_query is not None else None
    leaving = text.startswith("/") or (bool(text) and is_menu_text(text))
    for flag, prefix in (("ig_pw_mode", "igadm_"), ("fb_add_mode", "fbadm_")):
        if leaving or (data is not None and not data.startswith(prefix)):
            context.user_data.pop(flag, None)
    if (context.user_data.get("adm") or {}).get("mode") not in ("tool", "uidlist"):
        return
    command = update.message is not None and (update.message.text or "").startswith("/")
    if command or update.callback_query is not None:
        adm_clear(context)


# ============ 🔁 রিস্টার্টেও অসমাপ্ত কাজ মনে রাখা ============
SESSION_KEYS = (
    "current_task_text", "current_task_type", "last_task_msg_id", "current_assigned_task_idx",
    "ig_2fa_key", "ig_screen", "fb_account", "fb_uid", "step", "og",
)
RESUME_STEPS = (PROOF_SUBMIT, FB_UID, FB_COOKIES, IG_2FA)
_restored_users = set()     # এই চালুতে যাদের কাজ ফেরানো হয়ে গেছে
_resume_users = set()       # রিস্টার্টের পর যাদের পরের লেখা আগের ধাপে যাবে


async def session_restore(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if user is None:
        return
    if user.id not in _restored_users:
        _restored_users.add(user.id)
        saved = sessions.get(str(user.id)) or {}
        for k in SESSION_KEYS:
            if k in saved:
                context.user_data.setdefault(k, saved[k])
        if context.user_data.get("step") in RESUME_STEPS:
            _resume_users.add(user.id)
    # রিস্টার্টের পর ইউজার অন্য মেনু বা কমান্ডে গেলে আগের ধাপ আর ধরে রাখা হয় না
    text = update.message.text if update.message else None
    if user.id in _resume_users and text and (text.startswith("/") or is_menu_text(text)):
        _resume_users.discard(user.id)
        context.user_data.pop("step", None)


async def session_save(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if user is None:
        return
    key = str(user.id)
    data = {k: context.user_data[k] for k in SESSION_KEYS if context.user_data.get(k) is not None}
    old = sessions.get(key) or {}
    if data.get("fb_account"):
        same = old.get("fb_account") == data["fb_account"]
        data["fb_ts"] = old.get("fb_ts") if same and old.get("fb_ts") else time.time()
    if data == old:
        return
    if data:
        sessions[key] = data
    else:
        sessions.pop(key, None)
    save_json_file(SESSION_FILE, sessions)


class ResumeFilter(filters.MessageFilter):
    def filter(self, message):
        return bool(message.from_user) and message.from_user.id in _resume_users


async def resume_step(update: Update, context: ContextTypes.DEFAULT_TYPE):
    _resume_users.discard(update.effective_user.id)
    step = context.user_data.get("step")
    msg = update.message
    if step == PROOF_SUBMIT:
        return await receive_proof(update, context)
    if msg.text is not None:
        func = {FB_UID: receive_fb_uid, FB_COOKIES: receive_fb_cookies, IG_2FA: receive_ig_2fa}.get(step)
        if func:
            return await func(update, context)
    return ConversationHandler.END


def track_steps(conv):
    """কথোপকথনের কোন ধাপে আছে সেটা user_data তে রাখে, যাতে রিস্টার্টের পর সেখান থেকে চালু হয়।"""
    def wrap(func):
        async def run(update, context):
            result = await func(update, context)
            if update.effective_user:
                _resume_users.discard(update.effective_user.id)
            if result in RESUME_STEPS:
                context.user_data["step"] = result
            elif result is not None:
                context.user_data.pop("step", None)
            return result
        return run

    handlers = list(conv.entry_points) + list(conv.fallbacks)
    for group in conv.states.values():
        handlers += list(group)
    for h in handlers:
        h.callback = wrap(h.callback)


async def release_stale_fb(application):
    """অনেকক্ষণ ধরে পড়ে থাকা ফেসবুক অ্যাকাউন্ট স্টকে ফিরিয়ে দেয়।"""
    limit = time.time() - float(sget("fb_hold_hours")) * 3600
    freed = []
    for key, data in list(sessions.items()):
        if not data.get("fb_account") or data.get("fb_ts", 0) > limit:
            continue
        fb_accounts.append(data["fb_account"])
        live = application.user_data.get(int(key))
        for k in ("fb_account", "fb_uid", "fb_ts", "step"):
            data.pop(k, None)
            if live is not None:
                live.pop(k, None)
        if not data:
            sessions.pop(key, None)
        _resume_users.discard(int(key))
        freed.append(int(key))
    if freed:
        save_json_file(FB_ACCOUNTS_FILE, fb_accounts)
        save_json_file(SESSION_FILE, sessions)
    for uid in freed:
        try:
            await application.bot.send_message(uid, tr(get_lang(uid), "fb_expired"))
        except Exception:
            pass
    return len(freed)


async def fb_hold_loop(application):
    while True:
        await asyncio.sleep(900)
        try:
            await release_stale_fb(application)
        except Exception as ex:
            logging.warning("FB release failed: %s", ex)


# ============ 📥 অ্যাকাউন্ট ফাইল ডাউনলোড ============
VAULT_KEEP = 4000       # সর্বোচ্চ এতগুলো অ্যাকাউন্টের কুকি/2FA রাখে
EXPORT_KINDS = ("ig", "fb", "tt")


def vault_put(e, **data):
    if not e:
        return
    try:
        account_vault[rv_key(e)] = data
        if len(account_vault) > VAULT_KEEP:
            dead = {rv_key(x) for x in activity_log if x.get("s") in ("bad", "late")}
            for k in [k for k in account_vault if k in dead] + list(account_vault):
                if len(account_vault) <= VAULT_KEEP:
                    break
                account_vault.pop(k, None)
        save_json_file(VAULT_FILE, account_vault)
    except Exception as ex:
        logging.warning("vault_put failed: %s", ex)


def account_secret(e):
    """ফেসবুকের কুকি বা ইনস্টাগ্রামের 2FA কী; না পেলে ""।"""
    v = account_vault.get(rv_key(e)) or {}
    d = review_details.get(rv_key(e)) or {}
    if e["k"] == "ig":
        return v.get("k") or d.get("k2") or ""
    text = v.get("c") or d.get("doc") or ""
    if not text:
        m = re.search(r"Cookies:\n<code>(.*?)</code>", d.get("text", ""), re.S)
        text = html.unescape(m.group(1)) if m else ""
    return " ".join(text.split())      # এক অ্যাকাউন্ট = এক লাইন


def export_entries(kind, sel):
    es = [e for e in activity_log if e.get("k") == kind and e.get("s") == "ok"]
    if sel.startswith("p"):
        return [e for e in es if rv_tag(rv_pw(e)) == sel[1:]]
    if sel.startswith("d"):
        return [e for e in es if e.get("d", "").replace("-", "") == sel[1:]]
    return es


def export_menu():
    rows = [[ibtn(
        f"{KIND_ICON[k]} {KIND_NAME[k]} ({len(export_entries(k, 'all'))})", f"rv:ex:{k}", GREEN
    )] for k in EXPORT_KINDS]
    rows.append([ibtn("🔙 রিভিউ মেনু", "rv:menu")])
    return "📥 <b>অ্যাকাউন্ট ফাইল</b>\n\nশুধু <b>সম্পূর্ণ করা</b> অ্যাকাউন্ট ফাইলে আসবে। কোন ধরন?", InlineKeyboardMarkup(rows)


def export_kind_menu(kind):
    es = export_entries(kind, "all")
    back = [ibtn("🔙 পেছনে", "rv:ex")]
    if not es:
        return "📭 এখনও কোনো সম্পূর্ণ করা অ্যাকাউন্ট নেই।", InlineKeyboardMarkup([back])
    pws, days = {}, {}
    for e in reversed(es):                  # নতুনগুলো আগে
        pw = rv_pw(e)
        pws[pw] = pws.get(pw, 0) + 1
        days[e.get("d", "")] = days.get(e.get("d", ""), 0) + 1
    rows = [[ibtn(f"📦 সব একসাথে — {len(es)} টি", f"rv:ef:{kind}:all", GREEN)]]
    for pw, n in list(pws.items())[:10]:
        rows.append([ibtn(f"🔑 {(pw or 'পাসওয়ার্ড জানা নেই')[:28]} — {n} টি", f"rv:ef:{kind}:p{rv_tag(pw)}")])
    day_btns = [
        ibtn(f"📅 {rv_day(d)} — {n}", f"rv:ef:{kind}:d{d.replace('-', '')}")
        for d, n in sorted(days.items(), reverse=True)[:6]
    ]
    rows += [day_btns[i:i + 2] for i in range(0, len(day_btns), 2)]
    rows.append(back)
    return f"{KIND_ICON[kind]} <b>{KIND_NAME[kind]}</b> — পাসওয়ার্ড বা জমার তারিখ বেছে নিন 👇", InlineKeyboardMarkup(rows)


def export_lines(kind, es):
    lines, missing = [], 0
    for e in es:
        secret = account_secret(e)
        missing += not secret
        ident = str(e.get("i") or "-")
        if kind == "ig":
            ident = ident.lstrip("@")
        lines.append(f"{ident}|{rv_pw(e) or '-'}|{secret or '-'}")
    return lines, missing


async def export_send(context, chat_id, kind, sel):
    es = export_entries(kind, sel)
    if not es:
        await context.bot.send_message(chat_id, "📭 এই তালিকায় কিছু নেই।")
        return
    lines, missing = export_lines(kind, es)
    fmt = "UID|পাসওয়ার্ড|কুকি" if kind == "fb" else "ইউজারনেম|পাসওয়ার্ড|2FA কী"
    caption = f"{KIND_ICON[kind]} {len(lines)} টি অ্যাকাউন্ট\nপ্রতি লাইনে: {fmt}"
    if missing:
        caption += f"\n⚠️ {missing} টির কুকি/2FA সেভ নেই (লাইনের শেষে '-')"
    await context.bot.send_document(
        chat_id,
        document=io.BytesIO("\n".join(lines).encode("utf-8")),
        filename=f"{kind}_accounts_{bd_now().strftime('%Y%m%d_%H%M')}.txt",
        caption=caption,
    )


# ============ ✅✅ পাসওয়ার্ড ধরে সব সম্পূর্ণ / রিজেক্ট ============
def pw_bulk_entries(kind, approve, tag, cutoff):
    """cutoff এর পরে আসা নতুন জমা ধরা হয় না; অনুমোদনে সন্দেহজনক ও ব্লক করা ইউজার বাদ।"""
    es = [e for e in rv_list(kind, tag) if rv_token(e) <= cutoff]
    if approve:
        es = [e for e in es if not e.get("x") and e["u"] not in blocked_users]
    return es


def pw_bulk_confirm(kind, mode, tag):
    cutoff = rv_token({"t": bd_now().isoformat(timespec="seconds")})
    approve = mode == "a"
    es = pw_bulk_entries(kind, approve, tag, cutoff)
    back = ibtn("↩️ না", f"rv:go:{kind}:{tag}")
    if not es:
        return "📭 এই কাজের জন্য কিছু নেই (সন্দেহজনকগুলো একটা একটা করে দেখুন)।", InlineKeyboardMarkup([[back]])
    pw = esc(rv_pw(es[0]) or "পাসওয়ার্ড জানা নেই")
    if approve:
        skipped = len(rv_list(kind, tag)) - len(es)
        text = (
            f"✅ <code>{pw}</code> এর <b>{len(es)} টি</b> অ্যাকাউন্ট সম্পূর্ণ করবেন?\n\n"
            f"💰 ব্যালেন্সে মোট <b>+{adm_num(sum(bulk_price(e) for e in es))}</b> টাকা যোগ হবে"
            + (f"\n⚠️ {skipped} টি (সন্দেহজনক/ব্লক) বাদ থাকবে" if skipped else "")
        )
    else:
        text = f"❌ <code>{pw}</code> এর <b>{len(es)} টি</b> অ্যাকাউন্ট রিজেক্ট করবেন?\n\nকোনো টাকা যোগ হবে না।"
    return text, InlineKeyboardMarkup([[
        ibtn("✅ হ্যাঁ, করুন", f"rv:bg:{kind}:{mode}:{tag}:{cutoff}", GREEN if approve else RED), back,
    ]])


async def pw_bulk_job(application, chat_id, kind, approve, tag, cutoff):
    class _Ctx:
        bot = application.bot
    try:
        async with _bulk_lock:
            done, skipped, money = await bulk_apply(_Ctx, pw_bulk_entries(kind, approve, tag, cutoff), approve)
        text = (
            f"{'✅ সম্পূর্ণ' if approve else '❌ রিজেক্ট'} করা শেষ: {done} টি"
            + (f"\n⏭️ বাদ: {skipped} টি" if skipped else "")
            + (f"\n💰 মোট যোগ হয়েছে: {adm_num(money)} টাকা" if approve else "")
        )
    except Exception as ex:
        logging.error("Password bulk failed: %s", ex)
        text = f"❌ কাজ মাঝপথে থেমে গেছে: {ex}\nতালিকা খুলে বাকিগুলো আবার দেখুন।"
    await application.bot.send_message(
        chat_id, text, reply_markup=InlineKeyboardMarkup([[ibtn("🔑 পাসওয়ার্ড তালিকা", f"rv:pl:{kind}")]])
    )


# ============ 📝 রেডিমেড রিজেক্ট কারণ ============
def rv_reason_markup(e, tag=None):
    tok = f"{e['k']}:{e['u']}:{rv_token(e)}"
    rows = [
        [ibtn(f"❌ {r[:40]}", f"rv:nr:{tok}:{tag or ''}:{i}")]
        for i, r in enumerate(settings.get("reject_reasons") or [])
    ]
    tail = f":{tag}" if tag else ""
    rows.append([ibtn("✍️ নিজে লিখুন", f"rv:nw:{tok}{tail}", BLUE), ibtn("↩️ পেছনে", f"rv:bk:{tok}{tail}")])
    return InlineKeyboardMarkup(rows)


def reasons_text():
    rs = settings.get("reject_reasons") or []
    body = "\n".join(f"{i}. {r}" for i, r in enumerate(rs, 1)) or "(কোনো কারণ নেই)"
    return f"📝 রিজেক্টের রেডিমেড কারণ:\n\n{body}\n\nযোগ করতে: /addreason কারণের লেখা\nমুছতে: /delreason নম্বর"


async def reasons_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id == ADMIN_ID:
        await update.message.reply_text(reasons_text())


async def addreason_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    text = (update.message.text or "").partition(" ")[2].strip()
    rs = list(settings.get("reject_reasons") or [])
    if not text or len(rs) >= 10:
        await update.message.reply_text("ব্যবহার: /addreason কারণের লেখা (সর্বোচ্চ ১০টি)")
        return
    settings["reject_reasons"] = rs + [text[:200]]
    save_settings()
    await update.message.reply_text(reasons_text())


async def delreason_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    arg = (update.message.text or "").partition(" ")[2].strip().translate(BN_DIGITS)
    rs = list(settings.get("reject_reasons") or [])
    if not arg.isdigit() or not 1 <= int(arg) <= len(rs):
        await update.message.reply_text("ব্যবহার: /delreason নম্বর\n\n" + reasons_text())
        return
    rs.pop(int(arg) - 1)
    settings["reject_reasons"] = rs
    save_settings()
    await update.message.reply_text(reasons_text())


# ============ 📂 ইউজার: আমার জমা ============
TR.update({
    "fb_expired": {
        "bn": "⌛ আপনার ফেসবুক কাজের সময় শেষ হয়ে গেছে। চাইলে আবার নতুন কাজ নিন।",
        "en": "⌛ Your Facebook task has expired. You can take a new task.",
        "ar": "⌛ انتهت مهلة مهمة فيسبوك. يمكنك أخذ مهمة جديدة.",
        "hi": "⌛ आपके Facebook काम का समय खत्म हो गया है। आप नया काम ले सकते हैं।",
    },
    "my_btn": {"bn": "📂 আমার সব জমা", "en": "📂 All my submissions", "ar": "📂 كل أعمالي", "hi": "📂 मेरी सभी जमा"},
    "my_all": {"bn": "সব", "en": "All", "ar": "الكل", "hi": "सभी"},
    "my_p": {"bn": "⏳ রিভিউতে", "en": "⏳ Pending", "ar": "⏳ قيد المراجعة", "hi": "⏳ लंबित"},
    "my_o": {"bn": "✅ সম্পূর্ণ", "en": "✅ Approved", "ar": "✅ مقبول", "hi": "✅ स्वीकृत"},
    "my_b": {"bn": "❌ রিজেক্ট", "en": "❌ Rejected", "ar": "❌ مرفوض", "hi": "❌ अस्वीकृत"},
    "my_why": {"bn": "কারণ", "en": "Reason", "ar": "السبب", "hi": "कारण"},
    "my_empty": {"bn": "এই তালিকায় কিছু নেই।", "en": "Nothing here yet.", "ar": "لا يوجد شيء بعد.", "hi": "यहाँ कुछ नहीं है।"},
})
MY_FILTERS = {"a": None, "p": ("pending",), "o": ("ok",), "b": ("bad", "late")}
MY_PAGE = 8


def my_button(lang):
    return InlineKeyboardMarkup([[ibtn(tr(lang, "my_btn"), "my:a:0", BLUE)]])


def my_view(uid, flt, page, lang):
    mine = [e for e in activity_log if e.get("u") == uid][::-1]
    items = [e for e in mine if MY_FILTERS[flt] is None or e.get("s") in MY_FILTERS[flt]]
    pages = max(1, (len(items) + MY_PAGE - 1) // MY_PAGE)
    page = max(0, min(page, pages - 1))
    out = [f"{tr(lang, 'my_btn')} — {len(items)}  ({page + 1}/{pages})", ""]
    for e in items[page * MY_PAGE:(page + 1) * MY_PAGE]:
        ident = str(e.get("i") or e.get("f") or "-")
        out.append(f"{STATUS_ICON.get(e.get('s'), '⏳')} {KIND_ICON.get(e.get('k'), '📄')} {ident[:30]} · {e.get('d', '')}")
        if e.get("why") and e.get("s") == "bad":
            out.append(f"      ↳ {tr(lang, 'my_why')}: {e['why'][:200]}")
    if not items:
        out.append(tr(lang, "my_empty"))
    names = {"a": "my_all", "p": "my_p", "o": "my_o", "b": "my_b"}
    tabs = [ibtn(tr(lang, names[k]), f"my:{k}:0", BLUE if k == flt else None) for k in MY_FILTERS]
    rows = [tabs[:2], tabs[2:]]
    nav = []
    if page > 0:
        nav.append(ibtn("◀️", f"my:{flt}:{page - 1}"))
    if page < pages - 1:
        nav.append(ibtn("▶️", f"my:{flt}:{page + 1}"))
    if nav:
        rows.append(nav)
    return "\n".join(out), InlineKeyboardMarkup(rows)


async def my_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    parts = (query.data or "").split(":")
    if len(parts) != 3 or parts[1] not in MY_FILTERS or not parts[2].isdigit():
        return
    uid = update.effective_user.id
    text, markup = my_view(uid, parts[1], int(parts[2]), get_lang(uid))
    try:
        await query.edit_message_text(text, reply_markup=markup)
    except BadRequest:
        pass



# ============ 📮 পুরাতন জিমেইল (৫০% অ্যাডভান্স সিস্টেম) ============
# ইউজার: পুরাতন জিমেইল (দাম) → জিমেইল → পাসওয়ার্ড → 📥 জমা দিন
# অ্যাডমিন: ❌ রিজেক্ট / 💸 50% অ্যাডভান্স → (⚠️ পরে নষ্ট হয়ে গেছে / ✅ 50% অ্যাড)
# অবস্থা (s): pending → adv → ok  |  pending → bad  |  adv/ok → late
OG_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@gmail\.com$", re.I)
GM_PW_RE = re.compile(r"(?i)(?:password|pass|pw|পাসওয়ার্ড)\s*[:：=\-]+\s*(\S+)")
_og_lock = asyncio.Lock()
OG_STATUS = {
    "pending": "⏳ রিভিউ বাকি",
    "adv": "💸 50% অ্যাডভান্স দেওয়া হয়েছে — বাকি অংশ যাচাই চলছে",
    "ok": "✅ পুরো টাকা দেওয়া হয়েছে",
    "bad": "❌ রিজেক্ট করা হয়েছে",
    "late": "⚠️ পরে নষ্ট হয়েছে",
}


def gm_task_password(text):
    """জিমেইল কাজের লেখা থেকে পাসওয়ার্ড বের করে (না পেলে খালি)।"""
    m = GM_PW_RE.search(text or "")
    return m.group(1) if m else ""


def og_price_txt(lang, price):
    s = f"{float(price):.2f}"
    return s.translate(str.maketrans("0123456789", "০১২৩৪৫৬৭৮৯")) if lang == "bn" else s


def og_save():
    save_json_file(OLD_GMAIL_FILE, old_gmail_db)


def og_find(rid):
    for r in old_gmail_db:
        if r.get("id") == rid:
            return r
    return None


def og_review_items():
    return [r for r in old_gmail_db if r.get("s") in ("pending", "adv")]


def og_cancel_kb(lang):
    return ReplyKeyboardMarkup([[kb_btn(L("cancel_task", lang), RED)]], resize_keyboard=True)


def og_prompt(lang, og):
    step = og.get("step")
    if step == "pass":
        return tr(lang, "og_ask_pass", email=og.get("email", ""))
    if step == "ready":
        return tr(lang, "og_ready", email=og.get("email", ""), pw=og.get("pw", ""))
    return tr(lang, "og_ask_email", price=og_price_txt(lang, sget("old_gmail_price")))


async def og_text_input(update, context, og, lang):
    """ইউজার জিমেইল / পাসওয়ার্ড লিখলে।"""
    user = update.effective_user
    text = (update.message.text or "").strip()
    step = og.get("step")
    if step == "email":
        email = text.replace(" ", "").lower()
        if not OG_EMAIL_RE.match(email):
            await update.message.reply_text(tr(lang, "og_bad_email"), reply_markup=og_cancel_kb(lang))
            return
        if any(r["e"] == email and r["s"] in ("pending", "adv", "ok") for r in old_gmail_db):
            await update.message.reply_text(tr(lang, "og_dup"), reply_markup=og_cancel_kb(lang))
            return
        context.user_data["og"] = {"step": "pass", "email": email}
        await update.message.reply_text(tr(lang, "og_ask_pass", email=email), reply_markup=og_cancel_kb(lang))
        return
    if step == "pass":
        if not text or len(text) > 100:
            await update.message.reply_text(tr(lang, "og_ask_pass", email=og.get("email", "")), reply_markup=og_cancel_kb(lang))
            return
        context.user_data["og"] = {"step": "ready", "email": og.get("email", ""), "pw": text}
        await update.message.reply_text(
            tr(lang, "og_ready", email=og.get("email", ""), pw=text), reply_markup=get_task_keyboard(lang)
        )
        return
    # ready অবস্থায় অন্য কিছু লিখলে আবার বাটন দেখানো
    await update.message.reply_text(og_prompt(lang, og), reply_markup=get_task_keyboard(lang))


def og_text(r):
    price = float(r.get("price", 0))
    half = round(price / 2, 2)
    uname = f" (@{esc(r['un'])})" if r.get("un") else ""
    out = (
        "📮 <b>পুরাতন জিমেইল জমা</b>\n━━━━━━━━━━\n"
        f"👤 ইউজার: {esc(r.get('n') or 'অজানা')}{uname}\n"
        f"🆔 আইডি: <code>{r['u']}</code>\n"
        f"📧 জিমেইল: <code>{esc(r['e'])}</code>\n"
        f"🔑 পাসওয়ার্ড: <code>{esc(r['p'])}</code>\n"
        f"💰 মোট দাম: {price:.2f}৳ (50% = {half:.2f}৳)\n"
        f"🕒 জমা: {esc(r.get('t', '')[:16].replace('T', ' '))}\n"
        f"📌 অবস্থা: {OG_STATUS.get(r['s'], r['s'])}"
    )
    paid = float(r.get("adv", 0)) + float(r.get("fin", 0))
    if paid > 0:
        out += f"\n💵 এ পর্যন্ত দেওয়া হয়েছে: {paid:.2f}৳"
    if r.get("x"):
        out += "\n⚠️ <b>ডুপ্লিকেট সন্দেহ</b> — এই জিমেইল আরেকজনও জমা দিয়েছে"
    try:
        _tw = tag_alert_block(r["u"])
        if _tw:
            out += "\n\n" + _tw
    except Exception:
        pass
    return out


def og_markup(r, panel=False):
    s, rid = r["s"], r["id"]
    sfx = ":p" if panel else ""
    rows = []
    if s == "pending":
        rows.append([ibtn("❌ রিজেক্ট", f"ogx:{rid}{sfx}", RED), ibtn("💸 50% অ্যাডভান্স", f"ogadv:{rid}{sfx}", GREEN)])
    elif s == "adv":
        rows.append([ibtn("⚠️ পরে নষ্ট হয়ে গেছে", f"ogbad:{rid}{sfx}", RED), ibtn("✅ 50% অ্যাড", f"ogfin:{rid}{sfx}", GREEN)])
    elif s == "ok" and not panel:
        rows.append([ibtn("⚠️ পরে নষ্ট হয়ে গেছে", f"ogbad:{rid}", RED)])
    if panel:
        rows.append([ibtn("⏭ পরেরটা", f"og:go:{rid}"), ibtn("🔙 রিভিউ মেনু", "rv:menu")])
    return InlineKeyboardMarkup(rows) if rows else None


async def og_submit(update, context):
    """ইউজার 📥 জমা দিন চাপলে সব তথ্য অ্যাডমিনের কাছে যায়।"""
    user = update.effective_user
    lang = get_lang(user.id)
    og = context.user_data.get("og") or {}
    email, pw = og.get("email"), og.get("pw")
    if og.get("step") != "ready" or not email or not pw:
        await update.message.reply_text(og_prompt(lang, og), reply_markup=og_cancel_kb(lang))
        return
    if any(r["e"] == email and r["s"] in ("pending", "adv", "ok") for r in old_gmail_db):
        context.user_data.pop("og", None)
        await update.message.reply_text(tr(lang, "og_dup"), reply_markup=get_main_keyboard(lang))
        return
    n = bd_now()
    r = {
        "id": max([x.get("id", 0) for x in old_gmail_db], default=0) + 1,
        "u": user.id,
        "n": getattr(user, "full_name", None) or getattr(user, "first_name", None) or "",
        "un": getattr(user, "username", None) or "",
        "e": email, "p": pw,
        "t": n.isoformat(timespec="seconds"), "d": n.strftime("%Y-%m-%d"),
        "s": "pending",
        "price": float(sget("old_gmail_price")),     # জমার সময়ের দাম
        "adv": 0.0, "fin": 0.0,
    }
    if any(x["e"] == email and x["u"] != user.id and x["s"] in ("pending", "adv", "ok") for x in old_gmail_db):
        r["x"] = 1
    old_gmail_db.append(r)
    og_save()
    st = get_user_stats(user.id)
    st["og_submitted"] = int(st.get("og_submitted", 0)) + 1
    st["last_work"] = n.strftime("%Y-%m-%d")
    save_user_stats()
    context.user_data.pop("og", None)
    await notify_admin(context, og_text(r), reply_markup=og_markup(r))
    await update.message.reply_text(tr(lang, "og_submitted"), reply_markup=get_main_keyboard(lang))
    try:    # জমার পর: ফোন থেকে জিমেইল রিমুভ করার সতর্কবার্তা
        await update.message.reply_text(tr(lang, "og_remove_warn", email=email), parse_mode="HTML")
    except Exception:
        pass


def _og_today():
    return bd_now().strftime("%Y-%m-%d")


async def og_do_reject(context, r):
    if r["s"] != "pending":
        return False, "এই জমাটির অবস্থা আগেই বদলে গেছে।"
    r["s"], r["rd"] = "bad", _og_today()
    og_save()
    lang = get_lang(r["u"])
    sent = await safe_send(context, r["u"], tr(lang, "gmail_bad") + "\n\n" + acc_line(lang, "gmail", r["e"]))
    return True, "❌ <b>রিজেক্ট করা হয়েছে</b> (ইউজারকে মেসেজ গেছে)" + ("" if sent else "\n⚠️ ইউজারকে মেসেজ যায়নি")


OG_HOLD_DAYS = 3    # জমার কত দিন পর প্রথম ৫০%
OG_FINAL_DAYS = 6   # জমার কত দিন পর বাকি ৫০%


async def og_do_adv(context, r):
    if r["s"] != "pending":
        return False, "এই জমাটির অবস্থা আগেই বদলে গেছে।"
    age = bd_now() - datetime.fromisoformat(r["t"])
    if age < timedelta(days=OG_HOLD_DAYS):
        ready = datetime.fromisoformat(r["t"]) + timedelta(days=OG_HOLD_DAYS)
        return False, f"⏳ নিরাপত্তার জন্য {ready:%d-%m %H:%M} এর পর অ্যাডভান্স দিন।"
    half = round(float(r["price"]) / 2, 2)
    st = get_user_stats(r["u"])
    st["balance"] = float(st.get("balance", 0)) + half
    st["total_income"] = float(st.get("total_income", 0)) + half
    r["s"], r["adv"], r["ad"] = "adv", half, _og_today()
    save_user_stats()
    og_save()
    sent = await safe_send(context, r["u"], tr(get_lang(r["u"]), "og_advance", email=r["e"], amt=f"{half:.2f}"))
    return True, f"💸 <b>50% অ্যাডভান্স দেওয়া হয়েছে</b> (+{half:.2f}৳, ইউজারকে মেসেজ গেছে)" + ("" if sent else "\n⚠️ ইউজারকে মেসেজ যায়নি")


async def og_do_fin(context, r):
    if r["s"] != "adv":
        return False, "এই জমাটির অবস্থা আগেই বদলে গেছে।"
    ready = datetime.fromisoformat(r["t"]) + timedelta(days=OG_FINAL_DAYS)
    if bd_now() < ready:
        return False, f"⏳ বাকি ৫০% {ready:%d-%m %H:%M} এর পর দিন।"
    rest = round(float(r["price"]) - float(r["adv"]), 2)
    st = get_user_stats(r["u"])
    st["balance"] = float(st.get("balance", 0)) + rest
    st["total_income"] = float(st.get("total_income", 0)) + rest
    st["completed"] = int(st.get("completed", 0)) + 1
    st["has_completed_first_task"] = True
    r["s"], r["fin"], r["rd"] = "ok", rest, _og_today()
    r["sp"] = float(sget("sell_old_price") or 0)
    save_user_stats()
    og_save()
    total = float(r["adv"]) + rest
    sent = await safe_send(context, r["u"], tr(get_lang(r["u"]), "og_final", email=r["e"], amt=f"{rest:.2f}", total=f"{total:.2f}"))
    return True, f"✅ <b>বাকি 50% দেওয়া হয়েছে</b> (+{rest:.2f}৳, মোট {total:.2f}৳, ইউজারকে মেসেজ গেছে)" + ("" if sent else "\n⚠️ ইউজারকে মেসেজ যায়নি")


async def og_do_late(context, r):
    """পরে নষ্ট: ইউজারকে এই কাজের যত টাকা দেওয়া হয়েছিল সব কেটে নেয়।"""
    if r["s"] not in ("adv", "ok"):
        return False, "⚠️ এই জমাটির অবস্থা আগেই বদলে গেছে (আগেই নষ্ট ধরা হয়েছে হতে পারে) — আবার টাকা কাটা হয়নি।"
    cut = round(float(r.get("adv", 0)) + float(r.get("fin", 0)), 2)
    st = get_user_stats(r["u"])
    was_ok = r["s"] == "ok"
    bal = float(st.get("balance", 0))
    cut_done = min(cut, bal)
    st["debt"] = round(float(st.get("debt", 0) or 0) + cut - cut_done, 4)
    st["balance"] = max(0.0, bal - cut)
    st["total_income"] = max(0.0, float(st.get("total_income", 0)) - cut)
    if was_ok and int(st.get("completed", 0)) > 0:
        st["completed"] = int(st["completed"]) - 1
    r["s"], r["ld"], r["lc"] = "late", _og_today(), float(cut_done)
    save_user_stats()
    og_save()
    lang = get_lang(r["u"])
    text = tr(lang, "late_bad_gmail") + "\n\n" + acc_line(lang, "gmail", r["e"])
    if cut > 0:
        text += "\n" + tr(lang, "late_bad_cut", amt=format_amount(cut_done))
    sent = await safe_send(context, r["u"], text)
    out = (
        f"⚠️ পুরাতন জিমেইল কাজ পরে নষ্ট হিসেবে চিহ্নিত।\n📧 {r['e']}\n"
        f"💸 কাটা হয়েছে: {cut_done:.2f} টাকা (বর্তমান ব্যালেন্স: {st['balance']:.2f})"
    )
    if cut_done < cut:
        out += f"\n⚠️ ইউজারের ব্যালেন্সে কম ছিল, তাই পুরো {cut:.2f} টাকা কাটা যায়নি।"
    out += "\n🔔 ইউজারকে জানানো হয়েছে।" if sent else "\n❌ ইউজারকে মেসেজ পাঠানো যায়নি।"
    return True, out


async def og_edit(query, text, markup):
    try:
        await query.edit_message_text(text[:4000], parse_mode="HTML", reply_markup=markup)
    except BadRequest as ex:
        if "not modified" not in str(ex).lower():
            try:
                await query.message.reply_text(text[:4000], parse_mode="HTML", reply_markup=markup)
            except Exception:
                pass


async def og_action(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """অ্যাডমিনের কাছে আসা পুরাতন জিমেইলের বাটন: রিজেক্ট / 50% অ্যাডভান্স / পরে নষ্ট / 50% অ্যাড।"""
    query = update.callback_query
    if update.effective_user.id != ADMIN_ID:
        await query.answer()
        return
    m = re.fullmatch(r"og(x|adv|fin|bad|badyes|badno):(\d+)(:p)?", query.data or "")
    if not m:
        await query.answer()
        return
    act, rid, panel = m.group(1), int(m.group(2)), bool(m.group(3))
    r = og_find(rid)
    if r is None:
        await query.answer("রেকর্ড পাওয়া যায়নি।", show_alert=True)
        return
    if act == "bad":                       # নিশ্চিত করার ধাপ
        if r["s"] not in ("adv", "ok"):
            await query.answer("এই জমাটির অবস্থা আগেই বদলে গেছে।", show_alert=True)
            await og_edit(query, og_text(r), og_markup(r, panel))
            return
        await query.answer()
        paid = float(r.get("adv", 0)) + float(r.get("fin", 0))
        sfx = ":p" if panel else ""
        await og_edit(
            query, og_text(r) + f"\n\n⚠️ <b>নিশ্চিত?</b> ইউজারের ব্যালেন্স থেকে {paid:.2f}৳ কেটে নেওয়া হবে।",
            InlineKeyboardMarkup([[
                ibtn("✅ হ্যাঁ, নষ্ট", f"ogbadyes:{rid}{sfx}", RED),
                ibtn("↩️ না", f"ogbadno:{rid}{sfx}", GREEN),
            ]]),
        )
        return
    if act == "badno":
        await query.answer()
        await og_edit(query, og_text(r), og_markup(r, panel))
        return
    async with _og_lock:
        fn = {"x": og_do_reject, "adv": og_do_adv, "fin": og_do_fin, "badyes": og_do_late}[act]
        ok, msg = await fn(context, r)
    if not ok:
        await query.answer(msg[:190], show_alert=True)
        await og_edit(query, og_text(r), og_markup(r, panel))
        return
    await query.answer("✅ হয়েছে")
    await og_edit(query, og_text(r) + "\n\n" + msg, og_markup(r, panel))
    if act == "badyes":
        await safe_send(context, ADMIN_ID, re.sub(r"<[^>]+>", "", msg))


# ---------- ⚠️ পরে নষ্ট হয়ে গেছে প্যানেল (ইনস্টাগ্রাম / ফেসবুক / জিমেইল / পুরাতন জিমেইল) ----------
LB_KINDS = ("ig", "tt", "fb", "gmail", "og")
LB_NAME = {"tt": "🎵 টিকটক", "ig": "📷 ইনস্টাগ্রাম", "fb": "📘 ফেসবুক", "gmail": "📧 জিমেইল", "og": "📮 পুরাতন জিমেইল"}
LB_PW_PAGE = 8
LB_ACC_PAGE = 6


def lb_entries(kind):
    """টাকা দেওয়া (✅) হয়ে গেছে এমন কাজ।"""
    # lbh = অ্যাডমিন এই তালিকা থেকে ডিলিট (লুকিয়ে) দিয়েছে; হিসাব/রিপোর্টে কিছু বদলায় না
    if kind == "og":
        return [r for r in old_gmail_db if r.get("s") == "ok" and not r.get("lbh")]
    return [e for e in activity_log if e.get("k") == kind and e.get("s") == "ok" and not e.get("lbh")]


def lb_pw(kind, e):
    return (e.get("p") or "") if kind == "og" else (rv_pw(e) or "")


def lb_ident(kind, e):
    return e["e"] if kind == "og" else (e.get("i") or "-")


def lb_tag(kind, e):
    """টিকটকে পাসওয়ার্ড অনুযায়ী ভাগ হয় না, সব ইউজারনেম এক তালিকায় (ট্যাগ "all")।"""
    return "all" if kind == "tt" else rv_tag(lb_pw(kind, e))


def lb_ref(kind, e):
    return str(e["id"]) if kind == "og" else f"{e['u']}:{rv_token(e)}"


def lb_find(kind, ref):
    if kind == "og":
        return og_find(int(ref)) if ref.isdigit() else None
    try:
        uid, ts = ref.split(":")
        return rv_find(kind, int(uid), ts)
    except ValueError:
        return None


def lb_paid(kind, e):
    if kind == "og":
        return float(e.get("adv", 0)) + float(e.get("fin", 0))
    return float(e.get("pr") or sget(TASK_PRICE_KEY[kind]))


def lb_menu_view():
    rows = []
    for k in LB_KINDS:
        n = len(lb_entries(k))
        rows.append([ibtn(f"{LB_NAME[k]} ({n})", f"og:lk:{k}:0", GREEN if n else None)])
    rows.append([ibtn("🔙 রিভিউ মেনু", "rv:menu")])
    text = (
        "⚠️ <b>পরে নষ্ট হয়ে গেছে</b>\n\n"
        "যেসব কাজের টাকা আপনি আগেই দিয়ে দিয়েছেন, সেগুলো এখানে আছে।\n"
        "কোনোটা পরে নষ্ট হলে সেটায় চাপ দিন — ইউজারের ব্যালেন্স থেকে সেই কাজের টাকা নিজে থেকে কেটে যাবে।\n\n"
        "কোন ধরনের কাজ? 👇"
    )
    return text, InlineKeyboardMarkup(rows)


def lb_pw_view(kind, page=0):
    if kind == "tt":
        return lb_group_view(kind, "all", page)
    es = lb_entries(kind)
    back = [ibtn("🔙 পরে নষ্ট মেনু", "og:lb")]
    if not es:
        return f"{LB_NAME[kind]}\n\n🎉 টাকা দেওয়া হয়েছে এমন কোনো কাজ নেই।", InlineKeyboardMarkup([back])
    groups = {}
    for e in es:
        groups.setdefault(lb_pw(kind, e), []).append(e)
    items = sorted(groups.items(), key=lambda kv: (bool(kv[0]), max(x.get("t", "") for x in kv[1])), reverse=True)
    pages = (len(items) + LB_PW_PAGE - 1) // LB_PW_PAGE
    page = max(0, min(page, pages - 1))
    out = [f"⚠️ <b>{LB_NAME[kind]} — পরে নষ্ট</b>", f"✅ টাকা দেওয়া মোট: <b>{len(es)}</b> টি", "━━━━━━━━━━"]
    rows = []
    for pw, lst in items[page * LB_PW_PAGE:(page + 1) * LB_PW_PAGE]:
        name = pw or "পাসওয়ার্ড জানা নেই"
        out.append(f"🔑 <code>{esc(name)}</code> — <b>{len(lst)}</b> টি")
        rows.append([ibtn(f"🔑 {name[:28]} — {len(lst)} টি", f"og:lp:{kind}:{rv_tag(pw)}:0", GREEN)])
    out.append("\nযে পাসওয়ার্ডের অ্যাকাউন্ট দেখবেন সেটায় চাপ দিন 👇")
    nav = []
    if page > 0:
        nav.append(ibtn("◀️ আগে", f"og:lk:{kind}:{page - 1}"))
    if page < pages - 1:
        nav.append(ibtn("পরে ▶️", f"og:lk:{kind}:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append(back)
    return "\n".join(out), InlineKeyboardMarkup(rows)


def lb_group_view(kind, tag, page=0, notice=None):
    tt = kind == "tt"
    if tt:
        tag = "all"     # পুরনো পাসওয়ার্ড-বাটনে চাপলেও ইউজারনেম তালিকাই আসবে
    es = [e for e in lb_entries(kind) if lb_tag(kind, e) == tag]
    es.sort(key=lambda x: x.get("t", ""), reverse=True)
    pre = (notice + "\n\n") if notice else ""
    back = [ibtn("🔙 পরে নষ্ট মেনু", "og:lb") if tt else ibtn("🔙 পাসওয়ার্ড তালিকা", f"og:lk:{kind}:0")]
    if not es:
        return pre + ("🎉 টাকা দেওয়া হয়েছে এমন কোনো টিকটক কাজ নেই।" if tt else "🎉 এই পাসওয়ার্ডে আর কোনো কাজ নেই।"), InlineKeyboardMarkup([back])
    pw = lb_pw(kind, es[0])
    pages = (len(es) + LB_ACC_PAGE - 1) // LB_ACC_PAGE
    page = max(0, min(page, pages - 1))
    head = "ইউজারনেম তালিকা" if tt else f"🔑 <code>{esc(pw or 'পাসওয়ার্ড জানা নেই')}</code>"
    out = [pre + f"⚠️ <b>{LB_NAME[kind]}</b> — {head}", f"মোট <b>{len(es)}</b> টি (টাকা দেওয়া)", "━━━━━━━━━━"]
    rows = []
    for e in es[page * LB_ACC_PAGE:(page + 1) * LB_ACC_PAGE]:
        ident = lb_ident(kind, e)
        out.append(
            f"• <code>{esc(ident)}</code>\n   👤 {esc((e.get('n') or 'অজানা')[:18])} <code>{e['u']}</code> • 💵 {lb_paid(kind, e):.2f}৳ • {esc(e.get('d', ''))}"
        )
        rows.append([ibtn(f"⚠️ {ident[:24]} — পরে নষ্ট", f"og:lx:{kind}:{lb_ref(kind, e)}", RED)])
    nav = []
    if page > 0:
        nav.append(ibtn("◀️ আগে", f"og:lp:{kind}:{tag}:{page - 1}"))
    if page < pages - 1:
        nav.append(ibtn("পরে ▶️", f"og:lp:{kind}:{tag}:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([ibtn(f"🗑️ {'সব টিকটক' if tt else 'এই পাসওয়ার্ডের সব'} ডিলিট ({len(es)} টি)", f"og:ld:{kind}:{tag}", RED)])
    rows.append(back)
    return "\n".join(out), InlineKeyboardMarkup(rows)


async def og_panel_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """রিভিউ প্যানেলের পুরাতন জিমেইল রিভিউ ও ⚠️ পরে নষ্ট হয়ে গেছে প্যানেল।"""
    query = update.callback_query
    if update.effective_user.id != ADMIN_ID:
        await query.answer()
        return
    parts = (query.data or "").split(":")
    act = parts[1] if len(parts) > 1 else ""
    await query.answer()

    if act == "go":                         # পুরাতন জিমেইল রিভিউ: একটার পর একটা
        items = og_review_items()
        if not items:
            await og_edit(query, "🎉 📮 <b>পুরাতন জিমেইল</b> — এখন আর কোনো কাজ রিভিউতে নেই।",
                          InlineKeyboardMarkup([[ibtn("🔙 রিভিউ মেনু", "rv:menu")]]))
            return
        after = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        pick = next((r for r in items if r["id"] > after), items[0])
        idx = items.index(pick) + 1
        await og_edit(query, f"📋 <b>📮 পুরাতন জিমেইল রিভিউ</b> — {idx}/{len(items)}\n\n" + og_text(pick), og_markup(pick, panel=True))
        return
    if act == "lb":
        text, markup = lb_menu_view()
        await og_edit(query, text, markup)
        return
    kind = parts[2] if len(parts) > 2 else ""
    if kind not in LB_KINDS:
        return
    if act == "lk":
        page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
        text, markup = lb_pw_view(kind, page)
        await og_edit(query, text, markup)
        return
    if act == "lp" and len(parts) > 3:
        page = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else 0
        text, markup = lb_group_view(kind, parts[3], page)
        await og_edit(query, text, markup)
        return
    if act in ("ld", "ldy") and len(parts) > 3:      # 🗑️ এই পাসওয়ার্ডের সব অ্যাকাউন্ট তালিকা থেকে ডিলিট
        tag = "all" if kind == "tt" else parts[3]
        es = [e for e in lb_entries(kind) if lb_tag(kind, e) == tag]
        if not es:
            text, markup = lb_pw_view(kind)
            await og_edit(query, "🎉 এই পাসওয়ার্ডে আর কোনো কাজ নেই।\n\n" + text, markup)
            return
        pw_name = lb_pw(kind, es[0]) or "পাসওয়ার্ড জানা নেই"
        what = "সব টিকটক ইউজারনেম" if kind == "tt" else f"🔑 <code>{esc(pw_name)}</code>"
        if act == "ld":                     # নিশ্চিত করার ধাপ
            await og_edit(
                query,
                f"🗑️ <b>ডিলিট নিশ্চিত করুন</b>\n\n{LB_NAME[kind]} — {what}\n"
                f"মোট <b>{len(es)}</b> টি অ্যাকাউন্ট এই তালিকা থেকে মুছে যাবে।\n\n"
                "ℹ️ ইউজারের ব্যালেন্স, রিপোর্ট ও লাভ-ক্ষতির হিসাব আগের মতোই থাকবে — ইউজারকে কোনো মেসেজও যাবে না। "
                "শুধু এই 'পরে নষ্ট' তালিকা পরিষ্কার হবে।",
                InlineKeyboardMarkup([[
                    ibtn("🗑️ হ্যাঁ, ডিলিট", f"og:ldy:{kind}:{tag}", RED),
                    ibtn("↩️ না", f"og:lp:{kind}:{tag}:0", GREEN),
                ]]),
            )
            return
        async with _og_lock:
            for e in es:
                e["lbh"] = 1
            if kind == "og":
                og_save()
            else:
                save_json_file(ACTIVITY_FILE, activity_log)
        text, markup = lb_pw_view(kind)
        await og_edit(
            query,
            f"✅ {what} — {len(es)} টি অ্যাকাউন্ট তালিকা থেকে ডিলিট হয়েছে।\n\n" + text,
            markup,
        )
        return
    if act in ("lx", "ly") and len(parts) > 3:
        ref = ":".join(parts[3:])
        e = lb_find(kind, ref)
        if e is None or e.get("s") != "ok":
            text, markup = lb_pw_view(kind)
            await og_edit(query, "⚠️ এই কাজটি আর ✅ অবস্থায় নেই (আগেই নষ্ট ধরা হয়েছে হতে পারে)।\n\n" + text, markup)
            return
        tag = lb_tag(kind, e)
        paid = lb_paid(kind, e)
        if act == "lx":                     # নিশ্চিত করার ধাপ
            await og_edit(
                query,
                f"⚠️ <b>নিশ্চিত করুন</b>\n\n{LB_NAME[kind]}: <code>{esc(lb_ident(kind, e))}</code>\n"
                f"👤 {esc(e.get('n') or 'অজানা')} (<code>{e['u']}</code>)\n"
                f"💸 ইউজারের ব্যালেন্স থেকে <b>{paid:.2f}৳</b> কেটে নেওয়া হবে এবং ইউজারকে নষ্ট হওয়ার মেসেজ যাবে।",
                InlineKeyboardMarkup([[
                    ibtn("✅ হ্যাঁ, নষ্ট", f"og:ly:{kind}:{ref}", RED),
                    ibtn("↩️ না", f"og:lp:{kind}:{tag}:0", GREEN),
                ]]),
            )
            return
        async with _og_lock:
            if kind == "og":
                ok, summary = await og_do_late(context, e)
            else:
                ok, summary = await apply_late_bad(
                    context, e["u"], kind, cut_amt=paid, ident=e.get("i") or None
                )
        notice = esc(re.sub(r"<[^>]+>", "", summary)) if summary else ""
        text, markup = lb_group_view(kind, tag, 0, notice=("✅ " if ok else "⚠️ ") + notice)
        await og_edit(query, text, markup)
        return


# =====================================================================
# 🆕 নতুন সিস্টেম: ফ্লাড কন্ট্রোল • স্টক অ্যালার্ট • কাজ-আসলে-নোটিফিকেশন
#                 • লিডারবোর্ড • CSV এক্সপোর্ট • /gift
# সব সেটিং settings.json এর ভেতরে থাকে, তাই MongoDB ও ব্যাকআপে নিজে থেকেই সেভ হয়।
# অ্যাডমিন প্যানেল: /admin > 🎁 গিফট, লিডারবোর্ড ও সুরক্ষা   (বা /bonus)
# =====================================================================
import csv
from collections import deque

NX_DEFAULTS = {
    "lb_on": True,               # লিডারবোর্ড ইউজাররা দেখতে পাবে কি না
    "lb_title": "🏆 সেরাদের লিডারবোর্ড",
    "lb_note": "👏 যারা নিয়মিত ভালো কাজ করে, তাদের জন্য গিফট! আপনিও কাজ করুন, পরের তালিকায় আপনার নাম থাকতে পারে। 💪",
    "flood_on": True,            # ফ্লাড কন্ট্রোল চালু কি না
    "flood_limit": 6,            # এতগুলো বাটন/মেসেজ ...
    "flood_window": 4,           # ... এত সেকেন্ডের মধ্যে হলে ...
    "flood_mute": 15,            # ... এত সেকেন্ড চুপ করিয়ে রাখা হবে
    "stock_alert_on": True,      # স্টক কমলে/শেষ হলে অ্যাডমিনকে মেসেজ
    "notify_on": True,           # ইউজারকে "কাজ আসলে জানাও" সুবিধা
    "notify_min": 2,             # স্টক কমপক্ষে এতটা হলে অপেক্ষারত ইউজারদের জানানো হবে
}
for _k in ("daily_on", "daily_amount", "daily_step", "daily_cap", "daily_work_days", "daily_need_task"):
    settings.pop(_k, None)      # বাতিল হওয়া ডেইলি বোনাসের পুরনো সেটিং
for _k, _v in NX_DEFAULTS.items():
    settings.setdefault(_k, _v)

NX_KINDS = {"gmail": ("📧", "জিমেইল"), "fb": ("📘", "ফেসবুক"), "ig": ("📷", "ইনস্টাগ্রাম"), "tt": ("🎵", "টিকটক")}
_NX_DIGITS = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")


def nxs(key):
    return settings.get(key, NX_DEFAULTS.get(key))


def nx_set(key, val):
    settings[key] = val
    save_settings()


def nx_m(x):
    """টাকার সংখ্যা সুন্দর করে: 0.20 → 0.2, 5.00 → 5"""
    try:
        return f"{float(x):.2f}".rstrip("0").rstrip(".") or "0"
    except Exception:
        return "0"


def nx_parse_num(text, lo, hi, integer=False):
    t = (text or "").strip().translate(_NX_DIGITS).replace(",", ".").replace("৳", "").strip()
    try:
        v = int(float(t)) if integer else float(t)
    except Exception:
        return None
    return v if lo <= v <= hi else None


NX_TXT = {
    "lb_empty": {
        "bn": "📭 এখনও কারো নাম নেই।\nকাজ করতে থাকুন, পরের তালিকায় আপনার নামও থাকতে পারে! 💪",
        "en": "📭 No names yet.\nKeep working, your name could be on the next list! 💪",
    },
    "lb_off": {
        "bn": "🏆 লিডারবোর্ড এখন বন্ধ আছে।",
        "en": "🏆 The leaderboard is closed for now.",
    },
    "wait_offer": {
        "bn": "🔔 {name} এলে আপনাকে মেসেজ দিয়ে জানাব। জানাতে বলবেন?",
        "en": "🔔 Want us to message you when {name} is available again?",
    },
    "wait_btn": {"bn": "🔔 হ্যাঁ, কাজ আসলে জানান", "en": "🔔 Yes, notify me"},
    "wait_cancel_btn": {"bn": "🔕 বাতিল করুন", "en": "🔕 Cancel"},
    "wait_set": {
        "bn": "✅ ঠিক আছে! {name} এলেই আপনাকে মেসেজ দেব। 🔔",
        "en": "✅ Done! We will message you as soon as {name} is available. 🔔",
    },
    "wait_cancelled": {"bn": "🔕 বাতিল করা হয়েছে।", "en": "🔕 Cancelled."},
    "restock": {
        "bn": "🔔 <b>{name} এসেছে!</b>\n\nএখনই <b>📝 কাজ</b> থেকে নিয়ে নিন, দেরি করলে শেষ হয়ে যেতে পারে। 🏃💨",
        "en": "🔔 <b>{name} is available now!</b>\n\nOpen <b>📝 Tasks</b> and grab it before it runs out. 🏃💨",
    },
    "flood": {
        "bn": "⚠️ আপনি অনেক দ্রুত বাটন চাপছেন। <b>{s}</b> সেকেন্ড অপেক্ষা করে আবার চেষ্টা করুন।",
        "en": "⚠️ You are tapping too fast. Please wait <b>{s}</b> seconds and try again.",
    },
    "gift": {
        "bn": "🎁 <b>অভিনন্দন!</b> আপনি <b>{amt}</b> টাকা গিফট পেয়েছেন।\n{note}💵 বর্তমান ব্যালেন্স: <b>{bal}</b> টাকা",
        "en": "🎁 <b>Congratulations!</b> You received a gift of <b>{amt}</b> BDT.\n{note}💵 Current balance: <b>{bal}</b> BDT",
    },
}


def nx_t(lang, key, **kw):
    e = NX_TXT[key]
    t = e.get(lang) or (e["en"] if lang != "bn" else e["bn"])
    return t.format(**kw) if kw else t


# ---------------------------------------------------------------------
# 🛡️ ১. ফ্লাড কন্ট্রোল
# ---------------------------------------------------------------------
_flood = {}            # uid -> সাম্প্রতিক অ্যাকশনের সময়
_flood_until = {}      # uid -> কখন পর্যন্ত চুপ
_flood_warn = {}       # uid -> সর্বশেষ কখন সতর্ক করা হয়েছে
_flood_strikes = {}    # uid -> কবে কবে আটকানো হয়েছে
_flood_admin = {}      # uid -> অ্যাডমিনকে সর্বশেষ কখন জানানো হয়েছে
_flood_album = {}      # uid -> সর্বশেষ অ্যালবামের আইডি (একসাথে অনেক ছবি = ১ অ্যাকশন)
_flood_stat = {"day": "", "blocked": 0, "users": set()}
_flood_calls = [0]


async def flood_guard(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """কেউ খুব দ্রুত বাটন/মেসেজ স্প্যাম করলে কিছুক্ষণ তার অ্যাকশন চুপচাপ থামিয়ে দেয়। অ্যাডমিনকে আটকায় না।"""
    try:
        if not nxs("flood_on"):
            return
        user = update.effective_user
        if user is None or user.id == ADMIN_ID:
            return
        msg, q = update.message, update.callback_query
        if msg is None and q is None:
            return
        uid, now = user.id, time.time()
        lang = get_lang(uid)

        _flood_calls[0] += 1
        if _flood_calls[0] % 500 == 0:   # পুরনো হিসাব ঝেড়ে ফেলা
            for d in (_flood, _flood_until, _flood_warn, _flood_strikes, _flood_admin, _flood_album):
                for k in [k for k, v in d.items() if (v[-1] if isinstance(v, deque) and v else (v if isinstance(v, (int, float)) else 0)) < now - 900]:
                    d.pop(k, None)

        if msg is not None and msg.media_group_id:      # ১০টা ছবির অ্যালবাম = ১টা অ্যাকশন
            if _flood_album.get(uid) == msg.media_group_id:
                return
            _flood_album[uid] = msg.media_group_id

        until = _flood_until.get(uid, 0)
        if now < until:
            if q is not None:
                try:
                    await q.answer()
                except Exception:
                    pass
            raise ApplicationHandlerStop

        limit = int(nxs("flood_limit") or 6)
        window = float(nxs("flood_window") or 4)
        mute = int(nxs("flood_mute") or 15)
        dq = _flood.setdefault(uid, deque())
        dq.append(now)
        while dq and now - dq[0] > window:
            dq.popleft()
        if len(dq) <= limit:
            return

        # সীমা পেরিয়েছে: চুপ করানো শুরু
        dq.clear()
        _flood_until[uid] = now + mute
        today = bd_now().strftime("%Y-%m-%d")
        if _flood_stat["day"] != today:
            _flood_stat.update(day=today, blocked=0, users=set())
        _flood_stat["blocked"] += 1
        _flood_stat["users"].add(uid)

        text = nx_t(lang, "flood", s=mute)
        try:
            if q is not None:
                await q.answer(re.sub(r"<[^>]+>", "", text), show_alert=True)
            elif now - _flood_warn.get(uid, 0) > mute:
                await msg.reply_text(text, parse_mode="HTML")
        except Exception:
            pass
        _flood_warn[uid] = now

        # ১০ মিনিটে ৩ বার আটকালে অ্যাডমিনকে জানানো (ঘণ্টায় একবার)
        sk = [t for t in _flood_strikes.get(uid, []) if now - t < 600] + [now]
        _flood_strikes[uid] = sk
        if len(sk) >= 3 and now - _flood_admin.get(uid, 0) > 3600:
            _flood_admin[uid] = now
            who = esc(user.full_name or "")
            uname = f" @{esc(user.username)}" if user.username else ""
            await safe_send(
                context, ADMIN_ID,
                f"⚠️ <b>স্প্যাম সন্দেহ</b>\n👤 {who}{uname}\n🆔 <code>{uid}</code>\n"
                f"১০ মিনিটে <b>{len(sk)}</b> বার খুব দ্রুত বাটন/মেসেজ চেপেছে।\n"
                f"ব্লক করতে: <code>/block {uid}</code>",
                parse_mode="HTML",
            )
        raise ApplicationHandlerStop
    except ApplicationHandlerStop:
        raise
    except Exception as e:      # গার্ডে সমস্যা হলে বট যেন না থামে
        logging.warning("flood_guard error: %s", e)


# ---------------------------------------------------------------------
# 📦 ২. স্টক অ্যালার্ট   +   🔔 ৩. কাজ আসলে নোটিফিকেশন
# ---------------------------------------------------------------------
def nx_stock_counts():
    tt = _tt_load()
    return {"gmail": len(gmail_tasks), "fb": len(fb_accounts), "ig": len(instagram_tasks),
            "tt": min(len(tt["names"]), len(tt["passwords"]))}


def nx_wl():
    w = settings.setdefault("waitlist", {})
    for k in NX_KINDS:
        w.setdefault(k, [])
    return w


def nx_state_of(n, limit):
    return "empty" if n <= 0 else ("low" if n < limit else "ok")


async def nx_offer_wait(message, kind, lang):
    """স্টক নেই বললে নিচে "কাজ আসলে জানান" বাটন দেখায়। কোনো সমস্যা হলে মূল কাজে বাধা দেয় না।"""
    try:
        if not nxs("notify_on"):
            return
        uid = message.chat_id
        name = L(WORK_KINDS[kind], lang)
        if uid in nx_wl()[kind]:
            await message.reply_text(
                nx_t(lang, "wait_set", name=name),
                reply_markup=InlineKeyboardMarkup([[ibtn(nx_t(lang, "wait_cancel_btn"), f"nx:wx:{kind}", RED)]]),
            )
            return
        await message.reply_text(
            nx_t(lang, "wait_offer", name=name),
            reply_markup=InlineKeyboardMarkup([[ibtn(nx_t(lang, "wait_btn"), f"nx:w:{kind}", GREEN)]]),
        )
    except Exception as e:
        logging.warning("nx_offer_wait: %s", e)


async def nx_notify_waitlist(application, kind):
    """অপেক্ষারত সবাইকে "কাজ এসেছে" জানায়। আগে তালিকা খালি করে নিই, তাই দুবার মেসেজ যায় না।"""
    wl = nx_wl()
    users = list(wl[kind])
    wl[kind] = []
    save_settings()
    sent = failed = 0
    for uid in users:
        if uid in blocked_users:
            continue
        lang = user_data_db.get(str(uid), {}).get("lang", "bn")
        text = nx_t(lang, "restock", name=L(WORK_KINDS[kind], lang))
        for _attempt in range(3):
            try:
                await application.bot.send_message(chat_id=uid, text=text, parse_mode="HTML")
                sent += 1
                break
            except RetryAfter as e:
                wait = e.retry_after
                wait = wait.total_seconds() if hasattr(wait, "total_seconds") else float(wait)
                await asyncio.sleep(wait + 1)
            except Exception:
                failed += 1
                break
        else:
            failed += 1
        await asyncio.sleep(0.05)
    icon, name = NX_KINDS[kind]
    try:
        await application.bot.send_message(
            ADMIN_ID,
            f"🔔 {icon} <b>{name}</b> কাজ আসার মেসেজ পাঠানো শেষ!\n📨 সফল: <b>{sent}</b> জন  |  ❌ ব্যর্থ: <b>{failed}</b> জন",
            parse_mode="HTML",
        )
    except Exception:
        pass
    return sent, failed


async def nx_stock_check(application):
    limit = int(sget("low_stock_limit") or 10)
    min_n = max(1, int(nxs("notify_min") or 1))
    state = settings.setdefault("stock_state", {})
    counts = nx_stock_counts()
    changed = False
    for kind, (icon, name) in NX_KINDS.items():
        n = counts[kind]
        cur, prev = nx_state_of(n, limit), state.get(kind)
        if cur != prev:
            state[kind] = cur
            changed = True
            if prev is not None and nxs("stock_alert_on"):
                waiting = len(nx_wl()[kind])
                tail = f"\n🔔 <b>{waiting}</b> জন কাজ আসার অপেক্ষায় আছে।" if waiting else ""
                if cur == "empty":
                    try:
                        await application.bot.send_message(
                            ADMIN_ID,
                            f"🔴 <b>{icon} {name} স্টক শেষ!</b>\nনতুন কাজ যোগ করুন।{tail}",
                            parse_mode="HTML",
                        )
                    except Exception:
                        pass
                elif cur == "low" and prev == "ok":
                    try:
                        await application.bot.send_message(
                            ADMIN_ID,
                            f"🟡 <b>{icon} {name} স্টক কমে গেছে!</b>\nমাত্র <b>{n}</b> টি বাকি (সীমা: {limit} টি)।{tail}",
                            parse_mode="HTML",
                        )
                    except Exception:
                        pass
        if nxs("notify_on") and nx_wl()[kind] and n >= min_n and work_on(kind):
            await nx_notify_waitlist(application, kind)
    if changed:
        save_settings()


async def stock_watch_loop(application):
    await asyncio.sleep(20)
    while True:
        try:
            await nx_stock_check(application)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logging.warning("stock_watch_loop: %s", e)
        await asyncio.sleep(45)


# ---------------------------------------------------------------------
# 🗓️ ৪. তারিখ ও কর্মী যাচাইয়ের হেল্পার
# ---------------------------------------------------------------------
def nx_today():
    return bd_now().strftime("%Y-%m-%d")


async def language_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lang = get_lang(update.effective_user.id)
    await update.message.reply_text(tr(lang, "choose_lang"), reply_markup=lang_keyboard())


# ---------------------------------------------------------------------
# 🏆 ৫. লিডারবোর্ড (অ্যাডমিন শুধু নাম বসান, ইউজাররা দেখে)
# ---------------------------------------------------------------------
def nx_lb_entries():
    return settings.setdefault("lb_entries", [])


def nx_rank_icon(i):
    if i <= 3:
        return ("🥇", "🥈", "🥉")[i - 1]
    if i <= 9:
        return f"{i}\ufe0f\u20e3"
    return "🔟" if i == 10 else f"<b>{i}.</b>"


def nx_lb_text(lang="bn"):
    es = nx_lb_entries()
    out = [f"<b>{esc(nxs('lb_title'))}</b>", "━━━━━━━━━━"]
    if not es:
        out.append(nx_t(lang, "lb_empty"))
    for i, e in enumerate(es, 1):
        line = f"{nx_rank_icon(i)} <b>{esc(e.get('n', ''))}</b>"
        if e.get("g"):
            line += f"  —  🎁 {esc(e['g'])}"
        out.append(line)
    out.append("━━━━━━━━━━")
    note = (nxs("lb_note") or "").strip()
    if note:
        out.append(esc(note))
    if settings.get("lb_updated"):
        out.append(f"🗓️ {esc(settings['lb_updated'])}")
    return "\n".join(out)


async def nx_lb_show(message, lang):
    if not nxs("lb_on"):
        await message.reply_text(nx_t(lang, "lb_off"))
        return
    await message.reply_text(nx_lb_text(lang), parse_mode="HTML")


async def lb_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await nx_lb_show(update.message, get_lang(update.effective_user.id))


def nx_parse_lb_lines(text):
    out = []
    for ln in (text or "").splitlines():
        ln = re.sub(r"^\s*\d+\s*[.)]\s*", "", ln).strip()
        if not ln:
            continue
        name, _, gift = ln.partition("|")
        name, gift = name.strip()[:40], gift.strip()[:40]
        if name:
            out.append({"n": name, "g": gift})
    return out


def nx_top_workers(days, limit=10):
    since = (bd_now() - timedelta(days=days - 1)).strftime("%Y-%m-%d")
    cnt = {}
    for e in activity_log:
        if e.get("s") == "ok" and str(e.get("rd") or e.get("d") or "") >= since:
            c = cnt.setdefault(e.get("u"), {"n": 0, "name": e.get("n", ""), "un": e.get("un", "")})
            c["n"] += 1
    return sorted(cnt.items(), key=lambda kv: kv[1]["n"], reverse=True)[:limit]


async def gift_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/gift User_ID টাকা [বার্তা] — কাজের গণনায় না ধরে সরাসরি গিফটের টাকা যোগ করে, ইউজারকে মেসেজও যায়।"""
    if update.effective_user.id != ADMIN_ID:
        return
    try:
        tid = int(context.args[0])
        amt = to_num(context.args[1])
        assert amt > 0
    except Exception:
        await update.message.reply_text("ব্যবহার: /gift [User_ID] [টাকা] [ইচ্ছে হলে বার্তা]\nযেমন: /gift 123456789 50 লিডারবোর্ডের গিফট")
        return
    if str(tid) not in user_data_db:
        await update.message.reply_text("⚠️ এই User_ID এর কোনো ইউজার পাওয়া যায়নি।")
        return
    note = " ".join(context.args[2:]).strip()
    st = get_user_stats(tid)
    st["balance"] = float(st.get("balance", 0) or 0) + amt
    st["total_income"] = float(st.get("total_income", 0) or 0) + amt
    save_user_stats()
    ledger_add("expense", amt, "গিফট (লিডারবোর্ড)", auto=True)
    lang = get_lang(tid)
    ok = await safe_send(
        context, tid,
        nx_t(lang, "gift", amt=nx_m(amt), note=(esc(note) + "\n") if note else "", bal=nx_m(st["balance"])),
        parse_mode="HTML",
    )
    await update.message.reply_text(
        f"✅ {tid} কে {nx_m(amt)} টাকা গিফট যোগ হয়েছে।\n💵 এখন ব্যালেন্স: {nx_m(st['balance'])} টাকা"
        + ("" if ok else "\n⚠️ ইউজারকে মেসেজ পাঠানো যায়নি (বট ব্লক করেছে হতে পারে)।")
    )


# ---------------------------------------------------------------------
# 📤 ৬. CSV এক্সপোর্ট (Excel এ বাংলা ঠিকমতো খুলবে)
# ---------------------------------------------------------------------
def _cs(v):
    """Excel ফর্মুলা-ইনজেকশন ঠেকাতে: = + - @ দিয়ে শুরু লেখার আগে ' বসে।"""
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + v
    return v


def nx_export_build(kind, days=0):
    header, rows = [], []
    if kind == "users":
        header = ["user_id", "নাম", "ইউজারনেম", "জয়েন", "ভাষা", "ব্যালেন্স", "মোট আয়", "মোট উইথড্র",
                  "উইথড্র বাকি", "সম্পূর্ণ কাজ", "পেন্ডিং", "রেফার সংখ্যা", "রেফার আয়", "রেফার করেছে (ID)",
                  "ব্লক"]
        for uid in sorted(load_registered_users()):
            s = user_data_db.get(str(uid), {})
            rows.append([uid, s.get("name", ""), s.get("username", ""), s.get("joined", ""), s.get("lang", "bn"),
                         round(float(s.get("balance", 0) or 0), 2), round(float(s.get("total_income", 0) or 0), 2),
                         round(float(s.get("total_withdrawn", 0) or 0), 2), round(float(s.get("wd_pending", 0) or 0), 2),
                         s.get("completed", 0), s.get("pending", 0), s.get("ref_count", 0),
                         round(float(s.get("ref_earnings", 0) or 0), 2), s.get("referred_by") or "",
                         "হ্যাঁ" if uid in blocked_users else ""])
    elif kind == "withdraw":
        header = ["id", "সময়", "user_id", "নাম", "ইউজারনেম", "মাধ্যম", "টাকা", "নম্বর/তথ্য", "অবস্থা"]
        for e in withdraw_log:
            rows.append([e.get("id"), e.get("t", ""), e.get("u"), e.get("n", ""), e.get("un", ""), e.get("m", ""),
                         e.get("a", 0), e.get("info", ""), e.get("st", "")])
    elif kind == "activity":
        header = ["সময়", "তারিখ", "user_id", "নাম", "ইউজারনেম", "ধরন", "অ্যাকাউন্ট", "নাম(FB)", "অবস্থা",
                  "ইউজারের দাম", "বিক্রির দাম", "নিষ্পত্তির দিন"]
        since = ""
        if days and days > 0:
            since = (bd_now() - timedelta(days=days - 1)).strftime("%Y-%m-%d")
        for e in activity_log:
            if since and str(e.get("d", "")) < since:
                continue
            rows.append([e.get("t", ""), e.get("d", ""), e.get("u"), e.get("n", ""), e.get("un", ""),
                         KIND_NAME.get(e.get("k"), e.get("k", "")), e.get("i", ""), e.get("f", ""),
                         e.get("s", ""), e.get("pr", ""), e.get("sp", ""), e.get("rd", "")])
    elif kind == "ledger":
        header = ["id", "তারিখ", "সময়", "ধরন", "টাকা", "বিবরণ", "অটো"]
        for e in profit_ledger:
            rows.append([e.get("i"), e.get("d", ""), e.get("t", ""), "আয়" if e.get("y") == "income" else "খরচ",
                         e.get("a", 0), e.get("n", ""), "হ্যাঁ" if e.get("au") else ""])
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    for r in rows:
        w.writerow([_cs(x) for x in r])
    return ("\ufeff" + buf.getvalue()).encode("utf-8"), len(rows)


NX_EXPORT_NAMES = {"users": "👥 ইউজার তালিকা", "withdraw": "💸 উইথড্র তালিকা",
                   "activity": "🧑‍💻 কাজের লগ", "ledger": "📒 লাভ-ক্ষতির খাতা"}


async def nx_export_send(bot, kind, days=0):
    data, n = nx_export_build(kind, days)
    suffix = f"_{days}din" if kind == "activity" and days else ""
    await bot.send_document(
        chat_id=ADMIN_ID, document=io.BytesIO(data),
        filename=f"{kind}{suffix}_{bd_now():%Y-%m-%d}.csv",
        caption=f"{NX_EXPORT_NAMES[kind]}\nমোট {n} টি লাইন • Excel/Google Sheets এ খুলুন",
    )
    return n


async def export_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/export users | withdraw | activity [দিন] | ledger"""
    if update.effective_user.id != ADMIN_ID:
        return
    args = list(context.args or [])
    kind = (args[0].lower() if args else "")
    if kind not in NX_EXPORT_NAMES:
        await update.message.reply_text(
            "📤 <b>CSV এক্সপোর্ট</b>\n\n"
            "<code>/export users</code> — সব ইউজার ও ব্যালেন্স\n"
            "<code>/export withdraw</code> — সব উইথড্র\n"
            "<code>/export activity 7</code> — গত ৭ দিনের কাজের লগ (দিন না দিলে সব)\n"
            "<code>/export ledger</code> — লাভ-ক্ষতির খাতা\n\nবা /admin থেকে বাটনে চাপ দিন।",
            parse_mode="HTML",
        )
        return
    days = int(args[1]) if len(args) > 1 and args[1].isdigit() else 0
    await nx_export_send(context.bot, kind, days)


# ---------------------------------------------------------------------
# 🛠️ অ্যাডমিন প্যানেল (বাটন দিয়ে সবকিছু)
# ---------------------------------------------------------------------
def nx_on(flag):
    return "চালু ✅" if flag else "বন্ধ ❌"


def nx_back_row(to="adm:mn:bonus"):
    return [ibtn("⬅️ ফিরে যান", to), ibtn("🏠 মেইন মেনু", "adm:home")]


def nx_lb_panel():
    es = nx_lb_entries()
    listing = "\n".join(
        f"{i}. <b>{esc(e.get('n', ''))}</b>" + (f" — {esc(e['g'])}" if e.get("g") else "")
        for i, e in enumerate(es, 1)
    ) or "<i>এখনও কোনো নাম নেই</i>"
    text = (
        f"🏆 <b>লিডারবোর্ড</b> — {nx_on(nxs('lb_on'))}\n\n"
        "ℹ️ আপনি শুধু <b>নাম</b> (আর চাইলে গিফটের লেখা) বসাবেন। ইউজাররা মেনুর <b>🏆 লিডারবোর্ড</b> বাটনে সেটা দেখবে।\n"
        "টাকা আপনি নিজে দেবেন: <code>/gift ইউজার_আইডি টাকা</code> (বা <code>/add</code>)।\n\n"
        f"📋 <b>এখন তালিকায় ({len(es)} জন):</b>\n{listing}"
    )
    kb = InlineKeyboardMarkup([
        [ibtn("➕ নাম যোগ করুন", "nx:a:lbadd", GREEN), ibtn("🔄 নতুন তালিকা বসান", "nx:a:lbset", BLUE)],
        [ibtn("🗑️ নাম মুছুন", "nx:a:lbdel", RED), ibtn("🧹 সব মুছুন", "nx:a:lbclr", RED)],
        [ibtn("✏️ শিরোনাম বদলান", "nx:a:lbtitle"), ibtn("✏️ নিচের লেখা বদলান", "nx:a:lbnote")],
        [ibtn("📊 সেরা কর্মী (৭ দিন)", "nx:a:top:7", BLUE), ibtn("📊 সেরা কর্মী (৩০ দিন)", "nx:a:top:30", BLUE)],
        [ibtn("👁️ ইউজার যেভাবে দেখবে", "nx:a:lbview"), ibtn(f"লিডারবোর্ড: {nx_on(nxs('lb_on'))}", "nx:a:lbtog", GREEN if nxs("lb_on") else RED)],
        nx_back_row(),
    ])
    return text, kb


def nx_fl_panel():
    today = nx_today()
    blocked = _flood_stat["blocked"] if _flood_stat["day"] == today else 0
    users = len(_flood_stat["users"]) if _flood_stat["day"] == today else 0
    muted = sum(1 for t in _flood_until.values() if t > time.time())
    text = (
        f"🛡️ <b>ফ্লাড কন্ট্রোল</b> — {nx_on(nxs('flood_on'))}\n\n"
        "কেউ খুব দ্রুত বাটন বা মেসেজ স্প্যাম করলে কিছুক্ষণ তার অ্যাকশন থামিয়ে রাখে, যাতে বট ধীর না হয়। আপনাকে (অ্যাডমিন) আটকায় না।\n\n"
        f"⚙️ নিয়ম: <b>{nxs('flood_window')}</b> সেকেন্ডে <b>{nxs('flood_limit')}</b> টার বেশি অ্যাকশন হলে "
        f"<b>{nxs('flood_mute')}</b> সেকেন্ড চুপ।\n"
        "🚨 ১০ মিনিটে ৩ বার আটকালে আপনাকে মেসেজ আসবে, সাথে ব্লকের কমান্ড।\n\n"
        f"📊 আজ আটকানো হয়েছে: <b>{blocked}</b> বার ({users} জন)\n"
        f"🔇 এখন চুপ আছে: <b>{muted}</b> জন"
    )
    kb = InlineKeyboardMarkup([
        [ibtn(f"ফ্লাড কন্ট্রোল: {nx_on(nxs('flood_on'))}", "nx:a:fltog", GREEN if nxs("flood_on") else RED)],
        [ibtn("🔢 অ্যাকশন সীমা", "nx:a:fllim", BLUE), ibtn("⏱️ কত সেকেন্ডে", "nx:a:flwin", BLUE)],
        [ibtn("🔇 কত সেকেন্ড চুপ", "nx:a:flmute", BLUE)],
        nx_back_row(),
    ])
    return text, kb


def nx_sk_panel():
    limit = int(sget("low_stock_limit") or 10)
    counts, wl = nx_stock_counts(), nx_wl()
    icons = {"empty": "🔴", "low": "🟡", "ok": "🟢"}
    lines = [
        f"{icon} {name}: <b>{counts[k]}</b> টি {icons[nx_state_of(counts[k], limit)]}  •  🔔 অপেক্ষায় <b>{len(wl[k])}</b> জন"
        for k, (icon, name) in NX_KINDS.items()
    ]
    text = (
        "📦 <b>স্টক অ্যালার্ট ও কাজ-আসলে-নোটিফিকেশন</b>\n\n"
        f"🚨 <b>অ্যালার্ট:</b> {nx_on(nxs('stock_alert_on'))}\n"
        f"স্টক <b>{limit}</b> এর নিচে নামলে 🟡 এবং শেষ হলে 🔴 মেসেজ আসবে (একবারই, বারবার না)।\n\n"
        f"🔔 <b>ইউজারকে জানানো:</b> {nx_on(nxs('notify_on'))}\n"
        "স্টক না থাকলে ইউজার \"কাজ আসলে জানান\" বাটন পায়। স্টক কমপক্ষে "
        f"<b>{nxs('notify_min')}</b> টি হলে অপেক্ষারত সবাইকে নিজে থেকে মেসেজ যায়।\n\n"
        + "\n".join(lines)
    )
    rows = [
        [ibtn(f"🚨 অ্যালার্ট: {nx_on(nxs('stock_alert_on'))}", "nx:a:sktog", GREEN if nxs("stock_alert_on") else RED)],
        [ibtn(f"🔔 ইউজারকে জানানো: {nx_on(nxs('notify_on'))}", "nx:a:sknot", GREEN if nxs("notify_on") else RED)],
        [ibtn("📏 স্টক কম সীমা", "nx:a:sklimit", BLUE), ibtn("🔔 কমপক্ষে কত হলে জানাবে", "nx:a:skmin", BLUE)],
    ]
    manual = [ibtn(f"{NX_KINDS[k][0]} এখনই জানান ({len(wl[k])})", f"nx:a:skgo:{k}", GREEN) for k in NX_KINDS if wl[k]]
    if manual:
        rows.append(manual)
    rows.append([ibtn("🔄 এখনই স্টক পরীক্ষা করুন", "nx:a:skchk")])
    rows.append(nx_back_row())
    return text, InlineKeyboardMarkup(rows)


def nx_ex_panel():
    text = (
        "📤 <b>CSV এক্সপোর্ট</b>\n\n"
        "যেটার ফাইল চান সেটায় চাপ দিন। ফাইলটা Excel বা Google Sheets এ খুললে বাংলা ঠিকমতো দেখা যাবে।\n"
        "কমান্ডেও পারবেন: <code>/export users</code>, <code>/export activity 7</code>"
    )
    kb = InlineKeyboardMarkup([
        [ibtn("👥 ইউজার ও ব্যালেন্স", "nx:a:exp:users", BLUE), ibtn("💸 সব উইথড্র", "nx:a:exp:withdraw", BLUE)],
        [ibtn("🧑‍💻 কাজের লগ: আজ", "nx:a:exp:activity:1"), ibtn("৭ দিন", "nx:a:exp:activity:7")],
        [ibtn("৩০ দিন", "nx:a:exp:activity:30"), ibtn("সব", "nx:a:exp:activity:0")],
        [ibtn("📒 লাভ-ক্ষতির খাতা", "nx:a:exp:ledger", GREEN)],
        nx_back_row(),
    ])
    return text, kb


NX_PANELS = {"lb": nx_lb_panel, "fl": nx_fl_panel, "sk": nx_sk_panel, "ex": nx_ex_panel}

# অ্যাডমিনের কাছে লেখা চাওয়ার ধাপ: মোড → (প্রশ্ন, কোন প্যানেলে ফিরবে)
NX_PROMPTS = {
    "lbadd": ("➕ <b>নাম যোগ</b>\n\nপ্রতি লাইনে একজন লিখুন। গিফটের লেখা না দিলেও চলবে:\n<code>নাম | গিফট</code>\n\nযেমন:\n<code>Rahim | 50 টাকা\nKarim</code>", "lb"),
    "lbset": ("🔄 <b>নতুন তালিকা বসান</b>\n\n⚠️ পুরনো সব নাম মুছে এই তালিকা বসবে। ১ নম্বর লাইন = ১ম স্থান।\nপ্রতি লাইনে:\n<code>নাম | গিফট</code>", "lb"),
    "lbdel": ("🗑️ <b>নাম মুছুন</b>\n\nযে নম্বরের নাম মুছবেন সেটা লিখুন। একাধিক হলে স্পেস দিয়ে, যেমন: <code>2 5</code>", "lb"),
    "lbtitle": ("✏️ <b>শিরোনাম</b>\n\nলিডারবোর্ডের উপরের নতুন লেখা পাঠান। যেমন: <code>🏆 এই সপ্তাহের সেরা</code>", "lb"),
    "lbnote": ("✏️ <b>নিচের লেখা</b>\n\nতালিকার নিচে যে লেখা দেখাবে সেটা পাঠান। মুছতে চাইলে শুধু <code>-</code> পাঠান।", "lb"),
    "fllim": ("🔢 <b>অ্যাকশন সীমা</b>\n\nনির্দিষ্ট সময়ে কতটা বাটন/মেসেজের বেশি হলে আটকাবে? (২ থেকে ৫০) যেমন: <code>6</code>", "fl"),
    "flwin": ("⏱️ <b>কত সেকেন্ডের মধ্যে গুনবে</b>\n\n১ থেকে ৬০। যেমন: <code>4</code>", "fl"),
    "flmute": ("🔇 <b>কত সেকেন্ড চুপ রাখবে</b>\n\n৩ থেকে ৬০০। যেমন: <code>15</code>", "fl"),
    "sklimit": ("📏 <b>স্টক কম সীমা</b>\n\nস্টক কত টির নিচে নামলে সতর্ক করবে? (১ থেকে ৫০০) যেমন: <code>10</code>", "sk"),
    "skmin": ("🔔 <b>কমপক্ষে কত স্টক হলে ইউজারকে জানাবে</b>\n\n১ থেকে ১০০। যেমন: <code>2</code>", "sk"),
}
NX_TOGGLES = {"lbtog": ("lb_on", "lb"), 
              "fltog": ("flood_on", "fl"), "sktog": ("stock_alert_on", "sk"), "sknot": ("notify_on", "sk")}


async def nx_show_panel(query, name):
    text, kb = NX_PANELS[name]()
    await _adm_show(query, text, kb)


async def nx_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    uid = update.effective_user.id
    parts = (query.data or "").split(":")
    act = parts[1] if len(parts) > 1 else ""
    lang = get_lang(uid)

    # ---------- ইউজারের বাটন ----------
    if act in ("w", "wx") and len(parts) == 3 and parts[2] in NX_KINDS:
        kind = parts[2]
        name = L(WORK_KINDS[kind], lang)
        wl = nx_wl()
        if act == "w":
            if not nxs("notify_on"):
                await query.answer()
                return
            if uid not in wl[kind]:
                wl[kind].append(uid)
                save_settings()
            await query.answer(re.sub(r"<[^>]+>", "", nx_t(lang, "wait_set", name=name)))
            text, kb = nx_t(lang, "wait_set", name=name), InlineKeyboardMarkup(
                [[ibtn(nx_t(lang, "wait_cancel_btn"), f"nx:wx:{kind}", RED)]])
        else:
            if uid in wl[kind]:
                wl[kind].remove(uid)
                save_settings()
            await query.answer()
            text, kb = nx_t(lang, "wait_cancelled"), None
        try:
            await query.edit_message_text(text, reply_markup=kb)
        except BadRequest:
            pass
        return

    # ---------- অ্যাডমিনের বাটন ----------
    if act != "a" or uid != ADMIN_ID:
        await query.answer()
        return
    sub = parts[2] if len(parts) > 2 else ""
    custom_answer = (sub == "exp" and len(parts) > 3 and parts[3] in NX_EXPORT_NAMES) or (
        sub == "skgo" and len(parts) > 3 and parts[3] in NX_KINDS)
    if not custom_answer:       # exp/skgo নিজেরাই উত্তর দেয় (একটা বাটনে দুবার answer চলে না)
        await query.answer()
    adm_clear(context)          # আগের যেকোনো লেখা-চাওয়া বাতিল
    context.user_data.pop("nx", None)

    if sub in NX_PANELS:
        await nx_show_panel(query, sub)
        return
    if sub in NX_TOGGLES:
        key, panel = NX_TOGGLES[sub]
        nx_set(key, not nxs(key))
        await nx_show_panel(query, panel)
        return
    if sub in NX_PROMPTS:
        prompt, back = NX_PROMPTS[sub]
        context.user_data["nx"] = {"mode": sub, "ts": time.time()}
        await _adm_show(query, prompt, InlineKeyboardMarkup([[ibtn("❌ বাতিল", f"nx:a:{back}", RED)]]))
        return
    if sub == "lbclr":
        await _adm_show(
            query, f"⚠️ লিডারবোর্ডের সব <b>{len(nx_lb_entries())}</b> টা নাম মুছে ফেলবেন?",
            InlineKeyboardMarkup([[ibtn("✅ হ্যাঁ, মুছুন", "nx:a:lbclry", RED), ibtn("❌ না", "nx:a:lb", GREEN)]]),
        )
        return
    if sub == "lbclry":
        nx_lb_entries().clear()
        settings["lb_updated"] = bd_now().strftime("%d-%m-%Y")
        save_settings()
        await nx_show_panel(query, "lb")
        return
    if sub == "lbview":
        await _adm_show(
            query, "👁️ <b>ইউজার এভাবে দেখবে:</b>\n\n" + nx_lb_text("bn"),
            InlineKeyboardMarkup([nx_back_row("nx:a:lb")]),
        )
        return
    if sub == "top":
        days = 30 if len(parts) > 3 and parts[3] == "30" else 7
        top = nx_top_workers(days)
        lines = [
            f"{i}. <b>{esc(c['name'] or '-')}</b>" + (f" @{esc(c['un'])}" if c["un"] else "")
            + f"\n    🆔 <code>{u}</code> • ✅ {c['n']} টি কাজ অনুমোদিত"
            for i, (u, c) in enumerate(top, 1)
        ] or ["<i>এই সময়ে কোনো অনুমোদিত কাজ নেই</i>"]
        await _adm_show(
            query,
            f"📊 <b>সেরা কর্মী — গত {days} দিন</b>\n<i>(অনুমোদিত কাজের সংখ্যা অনুযায়ী)</i>\n\n" + "\n".join(lines)
            + "\n\nনাম বেছে নিয়ে \"➕ নাম যোগ\" দিয়ে লিডারবোর্ডে বসান।\n🎁 টাকা দিতে: <code>/gift আইডি টাকা</code>",
            InlineKeyboardMarkup([nx_back_row("nx:a:lb")]),
        )
        return
    if sub == "exp" and len(parts) > 3 and parts[3] in NX_EXPORT_NAMES:
        days = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else 0
        n = await nx_export_send(context.bot, parts[3], days)
        await query.answer(f"✅ {n} টি লাইনের ফাইল পাঠানো হয়েছে")
        return
    if sub == "skchk":
        await nx_stock_check(context.application)
        await nx_show_panel(query, "sk")
        return
    if sub == "skgo" and len(parts) > 3 and parts[3] in NX_KINDS:
        kind = parts[3]
        if nx_stock_counts()[kind] <= 0:
            await query.answer("⚠️ স্টক ০ টি, আগে কাজ যোগ করুন।", show_alert=True)
        elif not nx_wl()[kind]:
            await query.answer("কেউ অপেক্ষায় নেই।", show_alert=True)
        else:
            context.application.create_task(nx_notify_waitlist(context.application, kind))
            await query.answer("🔔 মেসেজ পাঠানো শুরু হয়েছে, শেষ হলে জানাব।", show_alert=True)
        return


async def nx_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """প্যানেল লেখা চাইলে অ্যাডমিনের পাঠানো লেখা এখানে আসে; কিছু না চাইলে ছেড়ে দেয়।"""
    msg = update.message
    if msg is None or update.effective_user.id != ADMIN_ID:
        return
    st = context.user_data.get("nx")
    if not st:
        return
    if time.time() - st.get("ts", 0) > 600:
        context.user_data.pop("nx", None)
        return
    text = (msg.text or "").strip()
    if is_menu_text(text):
        context.user_data.pop("nx", None)
        return
    mode = st["mode"]
    back = NX_PROMPTS[mode][1]
    err = None

    if mode in ("lbadd", "lbset"):
        new = nx_parse_lb_lines(text)
        if not new:
            err = "⚠️ কোনো নাম পাওয়া যায়নি। প্রতি লাইনে <code>নাম | গিফট</code> লিখুন।"
        else:
            es = nx_lb_entries()
            if mode == "lbset":
                es.clear()
            es.extend(new)
            del es[30:]
            settings["lb_updated"] = bd_now().strftime("%d-%m-%Y")
            save_settings()
    elif mode == "lbdel":
        nums = sorted({int(x) for x in re.findall(r"\d+", text.translate(_NX_DIGITS))}, reverse=True)
        es = nx_lb_entries()
        nums = [n for n in nums if 1 <= n <= len(es)]
        if not nums:
            err = "⚠️ সঠিক নম্বর লিখুন (তালিকার নম্বর)।"
        else:
            for n in nums:
                del es[n - 1]
            settings["lb_updated"] = bd_now().strftime("%d-%m-%Y")
            save_settings()
    elif mode == "lbtitle":
        if not text:
            err = "⚠️ শিরোনাম লিখুন।"
        else:
            nx_set("lb_title", text[:80])
    elif mode == "lbnote":
        nx_set("lb_note", "" if text == "-" else text[:300])
    else:
        spec = {
            "fllim": ("flood_limit", 2, 50, True),
            "flwin": ("flood_window", 1, 60, True), "flmute": ("flood_mute", 3, 600, True),
            "sklimit": ("low_stock_limit", 1, 500, True), "skmin": ("notify_min", 1, 100, True),
        }[mode]
        v = nx_parse_num(text, spec[1], spec[2], spec[3])
        if v is None:
            err = f"⚠️ {spec[1]} থেকে {spec[2]} এর মধ্যে একটা সংখ্যা লিখুন।"
        else:
            nx_set(spec[0], v)

    if err:
        st["ts"] = time.time()
        await msg.reply_text(err, parse_mode="HTML",
                             reply_markup=InlineKeyboardMarkup([[ibtn("❌ বাতিল", f"nx:a:{back}", RED)]]))
        raise ApplicationHandlerStop
    context.user_data.pop("nx", None)
    ptext, kb = NX_PANELS[back]()
    await msg.reply_text("✅ হয়ে গেছে!\n\n" + ptext, parse_mode="HTML", reply_markup=kb)
    raise ApplicationHandlerStop


async def nx_panel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/bonus — গিফট, লিডারবোর্ড ও সুরক্ষা মেনু"""
    if update.effective_user.id != ADMIN_ID:
        return
    text, markup = adm_menu_view("bonus")
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=markup)



# =====================================================================
# 🛒 Buy শপ: Hotmail Mail • Outlook Mail • Proxy
# স্টকে থাকলে বাটন সবুজ, খালি থাকলে লাল। দাম: /prices, কেনা দাম: /shop বা লাভ-ক্ষতি প্যানেল।
# =====================================================================
SHOP_COOLDOWN = 3          # ভুলে দুবার চাপলে দুটো কেনা না হয়
_shop_last_buy = {}

SHOP_TXT = {
    "root": {"bn": "🛒 <b>Buy</b>\n\nকী কিনতে চান বেছে নিন 👇", "en": "🛒 <b>Buy</b>\n\nChoose what you want to buy 👇"},
    "cat": {"bn": "<b>{name}</b>\n\nএকটি প্যাকেজ বেছে নিন 👇", "en": "<b>{name}</b>\n\nChoose a package 👇"},
    "item": {"bn": "📦 <b>{name}</b>\n\n💰 দাম: <b>{price}৳</b>\n💵 আপনার ব্যালেন্স: <b>{bal}৳</b>\n📊 স্টক: <b>{stock}</b> টি\n\nকিনতে নিচের বাটনে চাপ দিন 👇",
             "en": "📦 <b>{name}</b>\n\n💰 Price: <b>{price}৳</b>\n💵 Your balance: <b>{bal}৳</b>\n📊 In stock: <b>{stock}</b>\n\nTap the button below to buy 👇"},
    "nobal": {"bn": "😔 <b>দুঃখিত!</b>\n\nআপনার একাউন্টে পর্যাপ্ত পরিমাণ ব্যালেন্স নেই।\n\n💰 দাম: <b>{price}৳</b>\n💵 আপনার ব্যালেন্স: <b>{bal}৳</b>",
              "en": "😔 <b>Sorry!</b>\n\nYou don't have enough balance in your account.\n\n💰 Price: <b>{price}৳</b>\n💵 Your balance: <b>{bal}৳</b>"},
    "nostock": {"bn": "🔴 <b>স্টক শেষ!</b>\n\nএই পণ্যটি এখন স্টকে নেই। কিছুক্ষণ পর আবার চেষ্টা করুন।",
                "en": "🔴 <b>Out of stock!</b>\n\nThis item is not available right now. Please try again later."},
    "noprice": {"bn": "⏳ এই পণ্যটির বিক্রি এখনো চালু হয়নি।", "en": "⏳ This item is not on sale yet."},
    "wait": {"bn": "⏳ একটু অপেক্ষা করুন...", "en": "⏳ Please wait a moment..."},
    "ok": {"bn": "✅ <b>কেনা সফল হয়েছে!</b>\n\n📦 {name}\n💰 কাটা হয়েছে: <b>{price}৳</b>\n💵 বাকি ব্যালেন্স: <b>{bal}৳</b>\n\n👇 চাপ দিলে কপি হবে:\n<code>{item}</code>",
           "en": "✅ <b>Purchase successful!</b>\n\n📦 {name}\n💰 Charged: <b>{price}৳</b>\n💵 Balance left: <b>{bal}৳</b>\n\n👇 Tap to copy:\n<code>{item}</code>"},
}


def shop_t(lang, key, **kw):
    text = SHOP_TXT[key]["bn" if lang == "bn" else "en"]
    return text.format(**kw) if kw else text


def shop_stock(pid):
    return shop_db.setdefault("stock", {}).setdefault(pid, [])


def shop_sales():
    return shop_db.setdefault("sales", [])


def save_shop():
    save_json_file(SHOP_FILE, shop_db)


def shop_price(pid):
    return float(sget("shop_price_" + pid) or 0)


def shop_cost(pid):
    return float(sget("shop_cost_" + pid) or 0)


def shop_money(x):
    """0.9 → 0.90 ; 10.0 → 10"""
    x = round(float(x or 0), 2)
    return str(int(x)) if x == int(x) else f"{x:.2f}"


def shop_color(pids):
    return GREEN if any(shop_stock(p) for p in pids) else RED


def shop_back(to):
    return ibtn("🔙 Go Back", to)


def shop_root_markup():
    rows = [[ibtn(name, f"shop:c:{cat}", shop_color([p for p, v in SHOP_PRODUCTS.items() if v[0] == cat]))]
            for cat, name in SHOP_CATS.items()]
    rows.append([shop_back("shop:close")])
    return InlineKeyboardMarkup(rows)


def shop_cat_markup(cat):
    rows = []
    for pid, (c, name) in SHOP_PRODUCTS.items():
        if c != cat:
            continue
        # মেইলে দাম বাটনেই দেখায়; সব পণ্যেই চাপ দিলে আগে নিশ্চিত করার ধাপ আসে
        label = name if cat == "px" else f"{name} ({shop_money(shop_price(pid))}৳)"
        rows.append([ibtn(label, f"shop:p:{pid}", shop_color([pid]))])
    rows.append([shop_back("shop:root")])
    return InlineKeyboardMarkup(rows)


async def shop_open(message, lang):
    await message.reply_text(shop_t(lang, "root"), parse_mode="HTML", reply_markup=shop_root_markup())


async def _shop_edit(query, text, markup):
    try:
        await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            await query.message.reply_text(text, parse_mode="HTML", reply_markup=markup)


def shop_buy(uid, pid):
    """যাচাই, স্টক থেকে তোলা ও টাকা কাটা — মাঝে কোনো await নেই, তাই একই আইটেম দুজন পাবে না।"""
    price, stock = shop_price(pid), shop_stock(pid)
    if price <= 0:
        return "noprice", None
    if not stock:
        return "nostock", None
    st = get_user_stats(uid)
    bal = float(st.get("balance", 0) or 0)
    if bal + 1e-9 < price:
        return "nobal", None
    item = stock.pop(0)
    st["balance"] = max(0.0, round(bal - price, 2))
    st["shop_spent"] = round(float(st.get("shop_spent", 0) or 0) + price, 2)
    n = bd_now()
    sale = {"d": n.strftime("%Y-%m-%d"), "t": n.isoformat(timespec="seconds"), "u": uid,
            "p": pid, "sp": price, "cp": shop_cost(pid), "item": item}
    shop_sales().append(sale)
    save_shop()
    save_user_stats()
    return "ok", sale


async def shop_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    uid = update.effective_user.id
    lang = get_lang(uid)
    parts = (query.data or "").split(":")
    act = parts[1] if len(parts) > 1 else "root"
    arg = parts[2] if len(parts) > 2 else ""
    if act == "a":
        await shop_admin_callback(update, context, parts)
        return
    if act == "b" and arg in SHOP_PRODUCTS:
        cat, name = SHOP_PRODUCTS[arg]
        if query.message.chat.type != "private":
            await query.answer("Bot inbox only / শুধু বটের ইনবক্সে কিনুন", show_alert=True)
            return
        if time.time() - _shop_last_buy.get(uid, 0) < SHOP_COOLDOWN:
            await query.answer(shop_t(lang, "wait"))
            return
        shown = parts[3] if len(parts) > 3 else ""
        if shown != str(shop_money(shop_price(arg))):
            await query.answer("⚠️ Price changed / দাম বদলেছে। আবার বেছে নিন।", show_alert=True)
            await _shop_edit(query, shop_t(lang, "root"), shop_root_markup())
            return
        status, sale = shop_buy(uid, arg)
        await query.answer()
        back = f"shop:c:{cat}"
        bal = shop_money(get_user_stats(uid).get("balance", 0))
        if status != "ok":
            text = shop_t(lang, status, price=shop_money(shop_price(arg)), bal=bal) if status == "nobal" else shop_t(lang, status)
            await _shop_edit(query, text, InlineKeyboardMarkup([[shop_back(back)]]))
            return
        _shop_last_buy[uid] = time.time()
        try:
            await query.message.reply_text(
                shop_t(lang, "ok", name=name, price=shop_money(sale["sp"]), bal=bal, item=esc(sale["item"])),
                parse_mode="HTML")
        except Exception as e:
            logging.error("Shop delivery failed for %s: %s", uid, e)
            await notify_admin(context, f"⚠️ কেনা পণ্য পৌঁছায়নি হতে পারে।\nইউজার: {uid}\nদেখুন: /buyhistory {uid}")
        await _shop_edit(query, shop_t(lang, "root"), shop_root_markup())
        if not shop_stock(arg):
            await notify_admin(context, f"🔴 স্টক শেষ: {name}\nযোগ করতে: /addstock {arg}")
        return
    await query.answer()
    if act == "close":
        try:
            await query.message.delete()
        except Exception:
            pass
    elif act == "c" and arg in SHOP_CATS:
        await _shop_edit(query, shop_t(lang, "cat", name=SHOP_CATS[arg]), shop_cat_markup(arg))
    elif act == "p" and arg in SHOP_PRODUCTS:
        cat, name = SHOP_PRODUCTS[arg]
        price = shop_money(shop_price(arg))
        short = re.sub(r"\s*\(\d+MB\)", "", name)     # H143 Proxy (100MB) → H143 Proxy (10৳)
        kb = InlineKeyboardMarkup([
            [ibtn(f"{short} ({price}৳)", f"shop:b:{arg}:{price}", shop_color([arg]))],
            [shop_back(f"shop:c:{cat}")],
        ])
        await _shop_edit(query, shop_t(lang, "item", name=name, price=price, stock=len(shop_stock(arg)),
                                       bal=shop_money(get_user_stats(uid).get("balance", 0))), kb)
    else:
        await _shop_edit(query, shop_t(lang, "root"), shop_root_markup())


async def mypurchases_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/mypurchases : নিজের শেষ ৫টি কেনা পণ্য আবার দেখা (মেসেজ না পৌঁছালে)।"""
    if update.effective_chat.type != "private":
        return
    mine = [s for s in shop_sales() if s.get("u") == update.effective_user.id][-5:]
    if not mine:
        await update.message.reply_text("কোনো কেনাকাটা নেই। / No purchases.")
        return
    for s in mine:
        await update.message.reply_text(f"{s['t'][:16]}\n<code>{esc(s['item'])}</code>", parse_mode="HTML")


# ---------- অ্যাডমিন ----------
def shop_admin_home():
    today = bd_now().strftime("%Y-%m-%d")
    sold = [s for s in shop_sales() if s["d"] == today]
    lines = [f"{'🟢' if shop_stock(p) else '🔴'} <b>{n}</b>: স্টক {len(shop_stock(p))} • "
             f"বিক্রি {shop_money(shop_price(p))}৳ • কেনা {shop_money(shop_cost(p))}৳"
             for p, (_c, n) in SHOP_PRODUCTS.items()]
    text = ("🛒 <b>Buy শপ ম্যানেজার</b>\n\n" + "\n".join(lines)
            + f"\n\n📅 আজ বিক্রি: <b>{len(sold)}</b> টি, <b>{shop_money(sum(s['sp'] for s in sold))}৳</b>\n\n"
              "👇 যে পণ্যে স্টক বা কেনা দাম দিতে চান সেটায় চাপ দিন")
    rows = [[ibtn(f"{n} ({len(shop_stock(p))})", f"shop:a:item:{p}", shop_color([p]))]
            for p, (_c, n) in SHOP_PRODUCTS.items()]
    rows.append([ibtn("🛒 মেইল ও প্রক্সির হিসাব", "plm:today", GREEN)])
    rows.append([ibtn("⚙️ বিক্রির দাম বদলান", "shop:a:prices", BLUE), ibtn("💰 লাভ-ক্ষতি", "pl:today", BLUE)])
    rows.append([ibtn("🏠 মেইন মেনু", "adm:home")])
    return text, InlineKeyboardMarkup(rows)


def shop_admin_item(pid):
    name = SHOP_PRODUCTS[pid][1]
    text = (f"📦 <b>{name}</b>\n\n📊 স্টক: <b>{len(shop_stock(pid))}</b> টি\n"
            f"💰 বিক্রির দাম: <b>{shop_money(shop_price(pid))}৳</b>\n"
            f"🧾 কেনা দাম (প্রতিটি): <b>{shop_money(shop_cost(pid))}৳</b>")
    rows = [
        [ibtn("➕ স্টক যোগ করুন", f"shop:a:add:{pid}", GREEN), ibtn("👁️ স্টক দেখুন", f"shop:a:view:{pid}", BLUE)],
        [ibtn("🧾 কেনা দাম সেট করুন", f"shop:a:cost:{pid}", BLUE)],
        [ibtn("✏️ বিক্রির দাম", f"setprice_shop_price_{pid}", BLUE), ibtn("🗑️ স্টক মুছুন", f"shop:a:clr:{pid}", RED)],
        [ibtn("⬅️ ফিরে যান", "shop:a:home"), ibtn("🏠 মেইন মেনু", "adm:home")],
    ]
    return text, InlineKeyboardMarkup(rows)


def shop_add_prompt(pid):
    example = "host:port:user:pass" if SHOP_PRODUCTS[pid][0] == "px" else "email@hotmail.com|password"
    return (f"➕ <b>{SHOP_PRODUCTS[pid][1]}</b> এর স্টক পাঠান।\n\nপ্রতি লাইনে একটি, যেমন:\n<code>{example}</code>\n\n"
            "অনেক হলে .txt ফাইলও পাঠাতে পারেন। শেষ হলে ✅ চাপুন।")


def shop_add_lines(pid, body):
    """নতুন লাইন স্টকে যোগ করে। স্টকে থাকা বা আগে বিক্রি হওয়া লাইন বাদ যায়।"""
    is_proxy = SHOP_PRODUCTS[pid][0] == "px"
    seen = {x for p in SHOP_PRODUCTS for x in shop_stock(p)} | {s["item"] for s in shop_sales()}
    added = dup = bad = 0
    for line in (body or "").splitlines():
        line = line.strip()
        if not line:
            continue
        if len(line) > 3000 or (":" not in line if is_proxy else "@" not in line):
            bad += 1
        elif line in seen:
            dup += 1
        else:
            shop_stock(pid).append(line)
            seen.add(line)
            added += 1
    if added:
        save_shop()
    return added, dup, bad


def shop_add_report(pid, added, dup, bad):
    text = f"✅ যোগ হয়েছে: {added} টি\n📦 {SHOP_PRODUCTS[pid][1]} মোট স্টক: {len(shop_stock(pid))} টি"
    if dup:
        text += f"\n♻️ ডুপ্লিকেট/আগে বিক্রি হওয়া বাদ: {dup} টি"
    if bad:
        text += f"\n⚠️ ভুল ফরম্যাট বাদ: {bad} টি"
    if shop_price(pid) <= 0:
        text += "\n\n❗ এই পণ্যের বিক্রির দাম এখনো ০। /prices থেকে দাম দিন, নইলে কেউ কিনতে পারবে না।"
    return text


async def shop_admin_callback(update, context, parts):
    query = update.callback_query
    if update.effective_user.id != ADMIN_ID:
        await query.answer()
        return
    await query.answer()
    adm_clear(context)
    sub = parts[2] if len(parts) > 2 else "home"
    pid = parts[3] if len(parts) > 3 else ""
    if sub == "prices":
        await query.message.reply_text(price_panel_text(), reply_markup=price_panel_markup())
        return
    if pid not in SHOP_PRODUCTS:
        await _adm_show(query, *shop_admin_home())
        return
    back = InlineKeyboardMarkup([[ibtn("⬅️ ফিরে যান", f"shop:a:item:{pid}")]])
    if sub == "add":
        adm_set_wait(context, "shopadd", pid=pid)
        await _adm_show(query, shop_add_prompt(pid),
                        InlineKeyboardMarkup([[ibtn("✅ শেষ", f"shop:a:item:{pid}", GREEN)]]))
    elif sub == "cost":
        adm_set_wait(context, "shopcost", pid=pid)
        await _adm_show(query, f"🧾 <b>{SHOP_PRODUCTS[pid][1]}</b>\n\nপ্রতিটি কত টাকায় কিনেছেন? শুধু সংখ্যা লিখুন।", back)
    elif sub == "view":
        if not shop_stock(pid):
            await _adm_show(query, "📭 স্টক খালি।", back)
            return
        await query.message.reply_document(
            document=io.BytesIO("\n".join(shop_stock(pid)).encode("utf-8")),
            filename=f"stock_{pid}.txt", caption=f"{SHOP_PRODUCTS[pid][1]}: {len(shop_stock(pid))} টি")
    elif sub == "clr":
        await _adm_show(query, f"⚠️ <b>{SHOP_PRODUCTS[pid][1]}</b> এর {len(shop_stock(pid))} টি স্টক মুছবেন?",
                        InlineKeyboardMarkup([[ibtn("✅ হ্যাঁ", f"shop:a:clry:{pid}", RED),
                                               ibtn("❌ না", f"shop:a:item:{pid}", GREEN)]]))
    else:
        if sub == "clry":
            shop_stock(pid).clear()
            save_shop()
        await _adm_show(query, *shop_admin_item(pid))


def shop_set_cost(pid, value):
    settings["shop_cost_" + pid] = format_amount(value)
    save_settings()
    # কেনা দাম সেট করার আগে যেগুলো বিক্রি হয়েছিল, সেগুলোতেও এই দাম বসে
    changed = False
    for s in shop_sales():
        if s["p"] == pid and not s.get("cp"):
            s["cp"] = value
            changed = True
    if changed:
        save_shop()


async def shop_admin_input(msg, context, st, text):
    """True দিলে মেসেজটা শপ নিয়ে নিয়েছে।"""
    pid, mode = st["pid"], st["mode"]
    if msg.text and is_menu_text(msg.text):
        adm_clear(context)
        return False
    if mode == "shopcost":
        try:
            value = to_num(text.translate(BN_DIGITS))
            if not 0 <= value < 1_000_000:
                raise ValueError
        except ValueError:
            adm_clear(context)
            await msg.reply_text("⚠️ সঠিক সংখ্যা নয়। আবার বাটন চেপে দিন।")
            return True
        shop_set_cost(pid, value)
        adm_clear(context)
        body, kb = shop_admin_item(pid)
        await msg.reply_text("✅ কেনা দাম সেট হয়েছে।\n\n" + body, parse_mode="HTML", reply_markup=kb)
        return True
    body = await read_doc_text(msg.document) if msg.document else text
    added, dup, bad = shop_add_lines(pid, body)
    if not (added or dup):
        adm_clear(context)      # স্টকের লেখা নয়: অপেক্ষা বাতিল, যার লেখা সে পাবে
        await msg.reply_text("⚠️ স্টকের সঠিক লাইন পাওয়া যায়নি, স্টক যোগ-মোড বন্ধ হলো।")
        return False
    st["ts"] = time.time()
    await msg.reply_text(shop_add_report(pid, added, dup, bad), reply_markup=InlineKeyboardMarkup(
        [[ibtn("✅ শেষ", f"shop:a:item:{pid}", GREEN)]]))
    return True


def _shop_codes():
    return "\n".join(f"{p} = {n}" for p, (_c, n) in SHOP_PRODUCTS.items())


async def shop_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    text, kb = shop_admin_home()
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=kb)


async def addstock_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/addstock কোড  (পরের লাইনগুলোতে স্টক, অথবা পরে আলাদা মেসেজে)"""
    if update.effective_user.id != ADMIN_ID:
        return
    pid = context.args[0].lower() if context.args else ""
    if pid not in SHOP_PRODUCTS:
        await update.message.reply_text("ব্যবহার: /addstock কোড\n\n" + _shop_codes())
        return
    adm_clear(context)
    head = update.message.text.split(None, 2)
    if len(head) > 2:
        await update.message.reply_text(shop_add_report(pid, *shop_add_lines(pid, head[2])))
        return
    adm_set_wait(context, "shopadd", pid=pid)
    await update.message.reply_text(shop_add_prompt(pid), parse_mode="HTML", reply_markup=InlineKeyboardMarkup(
        [[ibtn("✅ শেষ", f"shop:a:item:{pid}", GREEN)]]))


async def setcost_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    try:
        pid, value = context.args[0].lower(), to_num(context.args[1])
        if pid not in SHOP_PRODUCTS or not 0 <= value < 1_000_000:
            raise ValueError
    except (IndexError, ValueError):
        await update.message.reply_text("ব্যবহার: /setcost কোড টাকা\nযেমন: /setcost hm 0.50\n\n" + _shop_codes())
        return
    shop_set_cost(pid, value)
    await update.message.reply_text(f"✅ {SHOP_PRODUCTS[pid][1]} এর কেনা দাম {shop_money(value)}৳")


async def buyhistory_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text("ব্যবহার: /buyhistory User_ID")
        return
    uid = int(context.args[0])
    rows = [f"{s['t']} | {SHOP_PRODUCTS.get(s['p'], ('', s['p']))[1]} | {shop_money(s['sp'])}৳ | {s['item']}"
            for s in shop_sales() if s["u"] == uid]
    if not rows:
        await update.message.reply_text("📭 এই ইউজার কিছু কেনেননি।")
        return
    await update.message.reply_document(document=io.BytesIO("\n".join(rows).encode("utf-8")),
                                        filename=f"buy_{uid}.txt", caption=f"মোট {len(rows)} টি")


# ============ TikTok স্টক (অ্যাডমিন নাম/পাসওয়ার্ড সেট করে, ইউজার পায়) ============
TIKTOK_STOCK_FILE = "tiktok_stock.json"


def _tt_load():
    data = load_json_file(TIKTOK_STOCK_FILE, {})
    if not isinstance(data, dict):
        data = {}
    for k in ("names", "passwords", "used_names", "used_passwords"):
        data.setdefault(k, [])
    data.setdefault("pending", {})
    data.setdefault("submitted", [])
    return data


def _tt_parse_lines(text):
    """কমান্ড (/addtiktokname বা /addtiktokpass) বাদ দিয়ে বাকি প্রতিটি লাইনকে আলাদা আইটেম ধরে।"""
    rest = re.sub(r"^/\S+", "", (text or "").strip(), count=1)
    lines = [l.strip() for l in rest.splitlines()]
    return [l for l in lines if l]


async def _tt_add(update, context, key, used_key, label):
    if update.effective_user.id != ADMIN_ID:
        return
    items = _tt_parse_lines(update.message.text or "")
    if not items:
        await update.message.reply_text(
            f"ℹ️ ব্যবহার: কমান্ডের নিচে প্রতি লাইনে একটি {label} লিখুন।"
        )
        return
    data = _tt_load()
    used = set(data[used_key])
    present = set(data[key])
    added, skipped = 0, 0
    for it in items:
        if it in used or it in present:
            skipped += 1
            continue
        data[key].append(it)
        present.add(it)
        added += 1
    save_json_file(TIKTOK_STOCK_FILE, data)
    await update.message.reply_text(
        f"✅ {added}টি {label} স্টকে যুক্ত হয়েছে।\n"
        f"⏭️ বাদ গেছে (আগে থেকে আছে/ব্যবহৃত): {skipped}টি\n"
        f"📦 বর্তমানে স্টকে মোট {label}: {len(data[key])}টি"
    )


async def add_tiktok_names_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _tt_add(update, context, "names", "used_names", "নাম")


async def add_tiktok_passwords_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _tt_add(update, context, "passwords", "used_passwords", "পাসওয়ার্ড")


async def tiktok_stock_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    data = _tt_load()
    await update.message.reply_text(
        "📦 Tiktok স্টক অবস্থা\n"
        f"👤 স্টকে নাম: {len(data['names'])}টি\n"
        f"🔑 স্টকে পাসওয়ার্ড: {len(data['passwords'])}টি\n"
        f"✅ ব্যবহৃত নাম: {len(data['used_names'])}টি\n"
        f"✅ ব্যবহৃত পাসওয়ার্ড: {len(data['used_passwords'])}টি"
    )


async def clear_tiktok_stock_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    data = _tt_load()
    data["names"] = []
    data["passwords"] = []
    save_json_file(TIKTOK_STOCK_FILE, data)
    await update.message.reply_text("🗑️ বর্তমান স্টকের সব নাম ও পাসওয়ার্ড মুছে ফেলা হয়েছে।")


async def tiktok_give_account(update: Update, context: ContextTypes.DEFAULT_TYPE, lang="bn"):
    uid = str(update.effective_user.id)
    data = _tt_load()
    pend = data["pending"].get(uid)
    if not pend:
        if not work_on("tt"):
            await work_closed_reply(update.message, context, "tt", lang)
            return
        if not data["names"] or not data["passwords"]:
            await update.message.reply_text(
                "😔 <b>দুঃখিত!</b>\n\n"
                "বর্তমানে Tiktok কাজ স্টকে নেই।\n"
                "⏳ অনুগ্রহ করে কিছুক্ষণ পর আবার চেষ্টা করুন।\n\n"
                "🙏 আমাদের সাথে থাকার জন্য ধন্যবাদ!",
                parse_mode="HTML",
            )
            return
        name = data["names"].pop(0)
        password = data["passwords"].pop(0)
        data["used_names"].append(name)
        data["used_passwords"].append(password)
        pend = {"name": name, "password": password, "time": int(time.time())}
        data["pending"][uid] = pend
        save_json_file(TIKTOK_STOCK_FILE, data)
    # জমা না হওয়া পর্যন্ত একই অ্যাকাউন্ট দেখাবে (নতুন বাটন চাপলে আরেকটি অ্যাকাউন্ট নষ্ট হবে না)
    context.user_data["tt_screen"] = True
    sent = await update.message.reply_text(
        "🎵 <b>আপনার Tiktok অ্যাকাউন্ট</b>\n\n"
        f"👤 নাম: <code>{html.escape(pend['name'])}</code>\n"
        f"🔑 পাসওয়ার্ড: <code>{html.escape(pend['password'])}</code>\n\n"
        "⚠️ অ্যাকাউন্টের তথ্য নিরাপদে রাখুন।\n"
        "📥 কাজ শেষ হলে «জমা দিন» চাপুন।",
        parse_mode="HTML",
        reply_markup=get_tiktok_task_keyboard(lang),
    )
    context.user_data["tt_msg_id"] = sent.message_id


def get_tiktok_task_keyboard(lang="bn"):
    """নতুন Tiktok অ্যাকাউন্টের নিচের বাটন: জমা দিন + ক্যান্সেল।"""
    rows = [
        [kb_btn(L("submit", lang), GREEN)],
        [kb_btn(L("tt_cancel_task", lang), RED)],
    ]
    return ReplyKeyboardMarkup(rows, resize_keyboard=True)


TT_USER_RE = re.compile(r"^[A-Za-z0-9._]{2,24}$")
TT_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")
TT_SUCCESS_TEXT = (
    "🎉 জমা সফল হয়েছে!\n\n"
    "আপনার Tiktok একাউন্টটি পেন্ডিংয়ে আছে। সর্বোচ্চ ২৪ থেকে ৭২ ঘণ্টার ভেতরেই পেমেন্ট পেয়ে যাবেন। ধন্যবাদ! ✨"
)


def _tt_clear_flow(context):
    context.user_data.pop("tt_screen", None)
    context.user_data.pop("tt_step", None)
    context.user_data.pop("tt_draft", None)


def _tt_step_kb(lang="bn"):
    """মেল/পাসওয়ার্ড দেওয়ার সময় শুধু «ফিরে যান» বাটন দেখায়।"""
    return ReplyKeyboardMarkup([[kb_btn(L("back", lang), RED)]], resize_keyboard=True)


def _tt_admin_text(user, rec):
    full = html.escape(getattr(user, "full_name", None) or getattr(user, "first_name", None) or "-")
    uname = f"@{html.escape(user.username)}" if getattr(user, "username", None) else "নেই"
    return (
        "🎵 <b>নতুন Tiktok জমা</b>\n"
        "🏷️ প্ল্যাটফর্ম: <code>tiktok</code>\n\n"
        "👤 <b>ইউজারের তথ্য</b>\n"
        f"• নাম: {full}\n"
        f"• ইউজারনেম: {uname}\n"
        f"• আইডি: <code>{user.id}</code>\n\n"
        "🎵 <b>ইউজারের TikTok ইউজার নেম</b>\n"
        f"<code>{html.escape(rec.get('tt_user', '-'))}</code>\n\n"
        "📧 <b>ইউজারের মেল</b>\n"
        f"<code>{html.escape(rec['email'])}</code>\n\n"
        "🔑 <b>ইউজারের দেওয়া পাসওয়ার্ড</b>\n"
        f"<code>{html.escape(rec['user_pw'])}</code>\n\n"
        "🎵 <b>স্টক থেকে দেওয়া Tiktok</b>\n"
        f"• নাম: <code>{html.escape(rec['name'])}</code>\n"
        f"• পাসওয়ার্ড: <code>{html.escape(rec['password'])}</code>\n\n"
        f"🕒 {bd_now().strftime('%d-%m-%Y %H:%M')}"
    )


def _tt_review_body(user, tt_user, email, user_pw, name, password):
    """অ্যাডমিন রিভিউ কার্ডের লেখা। «কাজের বিবরণ:» এর পরে TikTok ইউজার নেম থাকে (পরিচয় খোঁজার জন্য)।"""
    full = html.escape(getattr(user, "full_name", None) or getattr(user, "first_name", None) or "-")
    return (
        f"ইউজার: {full} (<code>{user.id}</code>)\n"
        f"🎵 টিকটক ইউজার: {'@' + html.escape(user.username) if getattr(user, 'username', None) else 'নেই'}\n"
        "কাজের বিবরণ:\n"
        f"TikTok ইউজার নেম: @{html.escape(tt_user)}\n"
        f"📧 মেল: <code>{html.escape(email)}</code>\n"
        f"🔑 ইউজারের দেওয়া পাসওয়ার্ড: <code>{html.escape(user_pw)}</code>\n"
        f"🎵 স্টক অ্যাকাউন্ট: <code>{html.escape(name)}</code> | পাসওয়ার্ড: <code>{html.escape(password)}</code>"
    )


async def _tt_finalize(update, context, lang, draft):
    """মেল ও পাসওয়ার্ড পাওয়ার পর জমা সেভ করে। ইনস্টাগ্রাম/ফেসবুকের মতো অ্যাডমিন রিভিউ (✅/❌, পরে নষ্ট, /review) এ যায়।"""
    user = update.effective_user
    data = _tt_load()
    pend = data["pending"].pop(str(user.id), None)
    if not pend:
        _tt_clear_flow(context)
        await update.message.reply_text(
            "⚠️ আপনার Tiktok অ্যাকাউন্টটি খুঁজে পাওয়া যায়নি। অনুগ্রহ করে আবার «নতুন Tiktok» চাপুন।",
            reply_markup=get_tiktok_keyboard(lang),
        )
        return
    tt_user = draft.get("tt_user", "-")
    ident = "@" + tt_user if tt_user != "-" else None
    rec = {
        "name": pend["name"],
        "password": pend["password"],
        "email": draft["email"],
        "user_pw": draft["pw"],
        "tt_user": tt_user,
    }
    data["submitted"].append({
        "uid": user.id,
        "name": rec["name"],
        "password": rec["password"],
        "email": rec["email"],
        "user_pw": rec["user_pw"],
        "tt_user": rec["tt_user"],
        "platform": "tiktok",
        "time": int(time.time()),
    })
    save_json_file(TIKTOK_STOCK_FILE, data)
    _tt_clear_flow(context)

    # ইনস্টাগ্রাম/ফেসবুকের মতো: পেন্ডিং গণনা, রেকর্ড, ডুপ্লিকেট চেক, রিভিউ প্যানেল
    st = get_user_stats(user.id)
    st["pending"] += 1
    sub_add(st, "tt", ident)
    _dups = find_dup_submissions("tt", ident)
    _ent = log_submission(user, "tt", ident, dup=bool(_dups), pw=pend["password"])
    save_user_stats()

    body = _tt_review_body(user, tt_user, rec["email"], rec["user_pw"], rec["name"], rec["password"])
    admin_text = "🎵 টিকটক কাজ জমা হয়েছে\n" + body
    if _dups:
        admin_text = dup_warning_text("tt", _dups) + "\n\n" + admin_text
    tt_review_kb = InlineKeyboardMarkup([[
        ibtn("❌ রিজেক্ট", callback_data=f"ttx:{user.id}", style=RED),
        ibtn("✅ সম্পূর্ণ", callback_data=f"ttok:{user.id}", style=GREEN),
    ]])
    await notify_admin(context, admin_text, reply_markup=tt_review_kb)
    rv_store(_ent, "🎵 টিকটক কাজ জমা হয়েছে\n" + body)
    await update.message.reply_text(TT_SUCCESS_TEXT, reply_markup=get_tiktok_keyboard(lang))


async def _tt_cancel_task(update, context, lang):
    """Tiktok কাজ ক্যান্সেল: পেন্ডিং অ্যাকাউন্ট ব্যবহৃত তালিকা থেকেও সম্পূর্ণ মুছে যায়।
    পরের «নতুন Tiktok» চাপলে ইউজার স্টক থেকে নতুন অ্যাকাউন্ট পাবে।"""
    user = update.effective_user
    data = _tt_load()
    pend = data["pending"].pop(str(user.id), None)
    if pend:
        if pend.get("name") in data["used_names"]:
            data["used_names"].remove(pend["name"])
        if pend.get("password") in data["used_passwords"]:
            data["used_passwords"].remove(pend["password"])
        save_json_file(TIKTOK_STOCK_FILE, data)
    for mid in (update.message.message_id, context.user_data.get("tt_msg_id")):
        if mid:
            try:
                await context.bot.delete_message(chat_id=user.id, message_id=mid)
            except Exception:
                pass
    _tt_clear_flow(context)
    context.user_data.pop("tt_msg_id", None)
    await update.message.reply_text(tr(lang, "main_menu"), reply_markup=get_main_keyboard(lang))


async def tiktok_flow_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Tiktok অ্যাকাউন্ট দেখানো অবস্থায় ধাপে ধাপে জমা নেয়:
    📥 জমা দিন → 📧 মেল → 🔑 পাসওয়ার্ড → অ্যাডমিনকে পাঠানো → সফল বার্তা।
    অন্য কাজের জমা/ফিরে যাওয়া আগের মতোই চলবে (এখানে কিছু না করলে এগিয়ে যায়)।"""
    if not update.message or not update.message.text:
        return
    if not context.user_data.get("tt_screen"):
        return
    user = update.effective_user
    lang = get_lang(user.id)
    raw = update.message.text
    text = raw.strip()
    step = context.user_data.get("tt_step")

    if is_btn(text, "tt_cancel_task"):
        await _tt_cancel_task(update, context, lang)
        raise ApplicationHandlerStop

    # মেল/পাসওয়ার্ড দেওয়ার সময় মেনু বা অন্য Tiktok বাটন চাপলে ফ্লো বাতিল, বাটনটি নিজের জায়গায় চলবে
    if step and (is_menu_text(text) or is_btn(text, "tiktok_new") or is_btn(text, "tiktok_cancel")):
        _tt_clear_flow(context)
        return

    if is_btn(text, "back"):
        _tt_clear_flow(context)
        await update.message.reply_text(
            tr(lang, "tasks_cat"), reply_markup=get_task_sub_keyboard(lang)
        )
        raise ApplicationHandlerStop

    if step == "tt_user":
        uname = text.lstrip("@").strip()
        if not TT_USER_RE.match(uname):
            await update.message.reply_text(
                "❌ সঠিক TikTok ইউজার নেম লিখুন (অক্ষর, সংখ্যা, . ও _ ব্যবহার করা যাবে, ২–24 অক্ষর) 👇",
                reply_markup=_tt_step_kb(lang),
            )
            raise ApplicationHandlerStop
        context.user_data["tt_draft"] = {"tt_user": uname}
        context.user_data["tt_step"] = "email"
        await update.message.reply_text("📧 আপনার মেল দেন 👇", reply_markup=_tt_step_kb(lang))
        raise ApplicationHandlerStop

    if step == "email":
        if not TT_EMAIL_RE.match(text) or len(text) > 120:
            await update.message.reply_text(
                "❌ সঠিক মেল লিখুন (যেমন: name@gmail.com) 👇",
                reply_markup=_tt_step_kb(lang),
            )
            raise ApplicationHandlerStop
        # আগের draft (tt_user) মুছে না দিয়ে মেল যোগ করা হচ্ছে, যাতে TikTok ইউজারনেম হারিয়ে না যায়
        draft = dict(context.user_data.get("tt_draft") or {})
        draft["email"] = text
        context.user_data["tt_draft"] = draft
        context.user_data["tt_step"] = "pw"
        await update.message.reply_text("🔑 পাসওয়ার্ড দেন 👇", reply_markup=_tt_step_kb(lang))
        raise ApplicationHandlerStop

    if step == "pw":
        if not text or len(text) > 200 or "\n" in text:
            await update.message.reply_text(
                "❌ সঠিক পাসওয়ার্ড লিখুন 👇",
                reply_markup=_tt_step_kb(lang),
            )
            raise ApplicationHandlerStop
        draft = dict(context.user_data.get("tt_draft") or {})
        draft["pw"] = text
        await _tt_finalize(update, context, lang, draft)
        raise ApplicationHandlerStop

    if is_btn(text, "submit"):
        data = _tt_load()
        if str(user.id) not in data["pending"]:
            return  # Tiktok অ্যাকাউন্ট নেই, তাই সাধারণ জমার ফ্লো চলবে
        context.user_data["tt_step"] = "tt_user"
        context.user_data["tt_draft"] = {}
        await update.message.reply_text(
            "🎵 আপনার TikTok আইডির ইউজার নেম দেন (@ ছাড়া) 👇",
            reply_markup=_tt_step_kb(lang),
        )
        raise ApplicationHandlerStop

# ============ 💳 ডিপোজিট (বিকাশ / নগদ / Binance) ============
DEP_MIN = 10              # বিকাশ / নগদ (টাকা)
DEP_MAX = 50000
DEP_MIN_USDT = 0.10       # Binance (USDT)
DEP_MAX_USDT = 500
DEP_PENDING_LIMIT = 3     # একসাথে সর্বোচ্চ এতগুলো ডিপোজিট যাচাইয়ে থাকতে পারবে
DEP_FAKE_LIMIT = 3        # এতবার ফেক প্রমাণিত হলে ডিপোজিট বন্ধ
DEP_NAME = {"bkash": "বিকাশ", "nagad": "নগদ", "binance": "Binance"}
DEP_TRX_RE = re.compile(r"(?=.*[0-9])[A-Z0-9_\-]{6,80}")
_dep = {}         # user_id -> {"m", "step", "amt", "rate", "trx"}
_dep_admin = {}   # ADMIN_ID -> (ডিপোজিট আইডি, সময়)


def dep_list():
    return shop_db.setdefault("deposits", [])


def dep_find(rid):
    return next((x for x in dep_list() if x["id"] == rid), None)


def dep_limits(m):
    return (DEP_MIN_USDT, DEP_MAX_USDT) if m == "binance" else (DEP_MIN, DEP_MAX)


def dep_money(m, x):
    return f"{x:.2f} USDT" if m == "binance" else f"{x:.2f}৳"


def dep_parse(text):
    """দুই দশমিক পর্যন্ত নিচের দিকে কাটা ধনাত্মক সংখ্যা; ভুল হলে ValueError।"""
    v = to_num(text.translate(BN_DIGITS).strip(), positive=True)
    return math.floor(v * 100 + 1e-6) / 100


def dep_trx_used(trx):
    return any(x.get("trx") == trx and x["s"] in ("pending", "ok", "reversed") for x in dep_list())


def dep_block_reason(uid, bn=True):
    """ডিপোজিট করা যাবে না এমন হলে কারণ, নইলে None।"""
    mine = [x for x in dep_list() if x["u"] == uid]
    if sum(1 for x in mine if x["s"] == "fake" and not x.get("forgiven")) >= DEP_FAKE_LIMIT:
        return ("🚫 বারবার ভুয়া প্রুফ দেওয়ায় আপনার ডিপোজিট বন্ধ। সাপোর্টে যোগাযোগ করুন।" if bn else
                "🚫 Deposits are disabled for your account because of fake proofs. Contact support.")
    if sum(1 for x in mine if x["s"] == "pending") >= DEP_PENDING_LIMIT:
        return (f"⏳ আপনার {DEP_PENDING_LIMIT}টি ডিপোজিট যাচাইয়ের অপেক্ষায় আছে। আগে সেগুলো শেষ হোক।" if bn else
                f"⏳ You already have {DEP_PENDING_LIMIT} deposits waiting for review.")
    return None


class DepositFilter(filters.MessageFilter):
    def filter(self, message):
        u = message.from_user
        if not u or message.chat.type != "private":
            return False
        return u.id in _dep or (u.id == ADMIN_ID and u.id in _dep_admin)


def dep_admin_kb(rid):
    return InlineKeyboardMarkup([[
        ibtn("❌ ফেক ডিপোজিট", f"dep:fake:{rid}", RED),
        ibtn("✅ সফল ডিপোজিট", f"dep:ok:{rid}", GREEN),
    ]])


def dep_card(r):
    claim = dep_money(r["m"], r["amt"])
    if r["m"] == "binance":
        claim += f" (≈ {r['amt'] * r['rate']:.2f}৳, রেট {r['rate']:g})"
    return (f"💳 <b>ডিপোজিট #{r['id']}</b>\n\n👤 {esc(r.get('name', ''))}\n"
            f"🆔 <code>{r['u']}</code>\n🏦 মাধ্যম: {DEP_NAME[r['m']]}\n"
            f"💰 পরিমাণ (ইউজারের লেখা): <b>{claim}</b>\n"
            f"🔖 TrxID/Order ID: <code>{esc(r.get('trx', '-'))}</code>\n"
            f"🕒 {esc(r.get('t', ''))}\n\n"
            "⚠️ স্ক্রিনশট বিশ্বাস করবেন না। নিজের অ্যাপের হিস্ট্রিতে এই ID ও পরিমাণ মিলিয়ে দেখুন।")


DEP_NUM_LABEL = {"bkash": "বিকাশ নাম্বার", "nagad": "নগদ নাম্বার", "binance": "Binance UID / ঠিকানা"}


def dep_info_html(m):
    """ইউজার যে মেসেজ দেখবে; বন্ধ বা খালি হলে None। {number} লিখলে সেখানে নাম্বার বসে।"""
    text = (settings.get("dep_text_" + m) or "").strip()
    num = (settings.get("dep_num_" + m) or "").strip()
    if settings.get("dep_off_" + m) or not (text or num):
        return None
    text = esc(text or f"💳 {DEP_NAME[m]} এ টাকা পাঠান 👇")
    if not num:
        return text
    lines = [esc(x.strip()) for x in num.splitlines() if x.strip()]
    codes = "\n".join(f"<code>{x}</code>" for x in lines)
    if "{number}" in text:
        return text.replace("{number}", codes)
    if esc(num) in text:
        return text.replace(esc(num), codes)
    return f"{text}\n\n📌 {DEP_NUM_LABEL[m]}:\n{codes}"


def dep_panel_view(m=None):
    if m not in DEP_NAME:
        rows = [[ibtn("🩷 বিকাশ", "adm:dp:bkash", GREEN), ibtn("🧡 নগদ", "adm:dp:nagad", GREEN)],
                [ibtn("🟡 Binance", "adm:dp:binance", GREEN), ibtn("🏠 মেইন মেনু", "adm:home")]]
        state = "\n".join(f"{DEP_NAME[k]}: {'✅ চালু' if dep_info_html(k) else '❌ বন্ধ'}" for k in DEP_NAME)
        return f"💳 <b>ডিপোজিট সেটিং</b>\n\n{state}", InlineKeyboardMarkup(rows)
    num = esc(settings.get("dep_num_" + m) or "দেওয়া হয়নি")
    msg = esc((settings.get("dep_text_" + m) or "দেওয়া হয়নি")[:2500])
    off = bool(settings.get("dep_off_" + m))
    rows = [[ibtn("📱 নাম্বার বসান", f"adm:dp:{m}:num", BLUE), ibtn("✏️ মেসেজ লিখুন", f"adm:dp:{m}:text", BLUE)],
            [ibtn("👁️ প্রিভিউ", f"adm:dp:{m}:view"),
             ibtn("🟢 চালু করুন" if off else "🔴 বন্ধ করুন", f"adm:dp:{m}:toggle", GREEN if off else RED)],
            [ibtn("⬅️ ফিরে যান", "adm:dp"), ibtn("🏠 মেইন মেনু", "adm:home")]]
    return (f"💳 <b>{DEP_NAME[m]} ডিপোজিট</b> {'❌ বন্ধ' if off else ''}\n\n"
            f"📌 {DEP_NUM_LABEL[m]}:\n<code>{num}</code>\n\n📝 মেসেজ:\n{msg}"), InlineKeyboardMarkup(rows)


async def dep_panel_callback(query, context, parts):
    m = parts[2] if len(parts) > 2 and parts[2] in DEP_NAME else None
    act = parts[3] if len(parts) > 3 else ""
    adm_clear(context)
    if m and act in ("num", "text"):
        adm_set_wait(context, "depset", m=m, field=act)
        ask = (f"📱 {DEP_NUM_LABEL[m]} লিখে পাঠান:" if act == "num" else
               "✏️ ইউজার যে মেসেজ দেখবে তা লিখে পাঠান।\nযেখানে নাম্বার বসবে সেখানে {number} লিখুন।")
        await _adm_show(query, esc(ask), InlineKeyboardMarkup([[ibtn("❌ বাতিল", f"adm:dp:{m}", RED)]]))
        return
    if m and act == "view":
        await query.message.reply_text(dep_info_html(m) or "❌ এই মাধ্যমটি এখন বন্ধ/খালি।", parse_mode="HTML")
        return
    if m and act == "toggle":
        settings["dep_off_" + m] = not settings.get("dep_off_" + m)
        save_settings()
    await _adm_show(query, *dep_panel_view(m))


async def dep_panel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text, markup = dep_panel_view()
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=markup)


async def dep_admin_amount(update, context, text):
    """অ্যাডমিন আসলে যত এসেছে তা লিখবে; টাকা যোগ হবে শুধু নিশ্চিত বাটন চাপার পর।"""
    rid, since = _dep_admin[ADMIN_ID]
    r = dep_find(rid)
    if time.time() - since > 600 or not r or r["s"] != "pending":
        _dep_admin.pop(ADMIN_ID, None)
        await update.message.reply_text("⌛ সময় শেষ বা আগেই নিষ্পত্তি হয়েছে। আবার বাটন চাপুন।")
        return
    mn, mx = dep_limits(r["m"])
    try:
        amt = dep_parse(text)
        if amt < mn or amt > mx:
            raise ValueError
    except ValueError:
        await update.message.reply_text(
            f"⚠️ {dep_money(r['m'], mn)} থেকে {dep_money(r['m'], mx)} এর মধ্যে সংখ্যা লিখুন।")
        return
    _dep_admin.pop(ADMIN_ID, None)
    r["prop"] = amt
    save_shop()
    credit = round(amt * r.get("rate", 1), 2)
    warn = "" if abs(amt - r["amt"]) < 0.001 else f"\n\n⚠️ ইউজার লিখেছিল {dep_money(r['m'], r['amt'])}, মিলছে না!"
    await update.message.reply_text(
        f"ডিপোজিট #{rid}\nপাওয়া গেছে: {dep_money(r['m'], amt)}\nব্যালেন্সে যোগ হবে: {credit:.2f}৳{warn}",
        reply_markup=InlineKeyboardMarkup([[
            ibtn("↩️ না", f"dep:back:{rid}", RED),
            ibtn("✅ নিশ্চিত করছি", f"dep:yes:{rid}:{int(round(amt * 100))}", GREEN),
        ]]))


async def dep_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg, user = update.message, update.effective_user
    if not msg or not user:
        return
    uid, lang, text = user.id, get_lang(user.id), (msg.text or "").strip()
    bn = lang == "bn"

    if uid == ADMIN_ID and uid in _dep_admin:
        if text and not is_menu_text(text):
            await dep_admin_amount(update, context, text)
            raise ApplicationHandlerStop
        _dep_admin.pop(uid, None)

    d = _dep.get(uid)
    if d and text and is_btn(text, "back"):
        _dep.pop(uid, None)
        await msg.reply_text("💳 ডিপোজিট মাধ্যম বেছে নিন 👇" if bn else "💳 Choose a deposit method 👇",
                             reply_markup=get_deposit_keyboard(lang))
        raise ApplicationHandlerStop
    if d and text and (is_btn(text, "dep_min") or is_btn(text, "dep_min_bin")) and d["step"] == "menu":
        d["step"] = "amount"
        mn = dep_money(d["m"], dep_limits(d["m"])[0])
        await msg.reply_text(f"💵 কত ডিপোজিট করবেন? লিখুন 👇\n(সর্বনিম্ন {mn})" if bn else
                             f"💵 How much do you want to deposit? 👇\n(Minimum {mn})")
        raise ApplicationHandlerStop
    if d and text and is_btn(text, "dep_done") and d["step"] == "info":
        d["step"] = "trx"
        label = "Order ID / TxID" if d["m"] == "binance" else "TrxID"
        await msg.reply_text(f"🔖 পেমেন্টের {label} লিখে পাঠান 👇" if bn else
                             f"🔖 Send the {label} of your payment 👇")
        raise ApplicationHandlerStop

    if not d or (text and (is_menu_text(text) or text.startswith("/"))):
        _dep.pop(uid, None)
        if text:
            await tiktok_flow_router(update, context)
        return

    if d["step"] == "amount":
        mn, mx = dep_limits(d["m"])
        try:
            amt = dep_parse(text)
        except ValueError:
            amt = None
        if amt is None or amt < mn or amt > mx:
            rng = f"{dep_money(d['m'], mn)} – {dep_money(d['m'], mx)}"
            await msg.reply_text(f"❌ {rng} এর মধ্যে সংখ্যা লিখুন।" if bn else f"❌ Enter a number: {rng}")
            raise ApplicationHandlerStop
        info = dep_info_html(d["m"])
        if not info:
            _dep.pop(uid, None)
            await msg.reply_text("⏳ এই মাধ্যমটি এখন বন্ধ আছে।" if bn else "⏳ This method is not available now.",
                                 reply_markup=get_deposit_keyboard(lang))
            raise ApplicationHandlerStop
        # রেট এখানেই আটকে রাখা হয়, পরে সেটিং বদলালেও এই ডিপোজিটে বদলাবে না
        rate = float(sget("wd_binance_rate")) or 1.0 if d["m"] == "binance" else 1.0
        d.update(step="info", amt=amt, rate=rate)
        await msg.reply_text(info, parse_mode="HTML", reply_markup=get_dep_pay_keyboard(lang))
        raise ApplicationHandlerStop

    if d["step"] == "trx" and text:
        trx = re.sub(r"[\s#:]+", "", text).upper()
        if not DEP_TRX_RE.fullmatch(trx):
            await msg.reply_text("❌ সঠিক ID লিখুন (পেমেন্ট হিস্ট্রি থেকে কপি করুন)।" if bn else
                                 "❌ Enter a valid ID (copy it from your payment history).")
            raise ApplicationHandlerStop
        if dep_trx_used(trx):
            await msg.reply_text("🚫 এই ID আগেই ব্যবহার হয়েছে।" if bn else "🚫 This ID has already been used.")
            raise ApplicationHandlerStop
        d.update(step="shot", trx=trx)
        await msg.reply_text("📸 পেমেন্ট সম্পন্ন করার স্ক্রিনশট দিন 👇" if bn else
                             "📸 Send the screenshot of your payment 👇")
        raise ApplicationHandlerStop

    if d["step"] == "shot" and (msg.photo or msg.document):
        if not msg.photo:
            await msg.reply_text("📸 ফাইল হিসেবে নয়, ছবি হিসেবে পাঠান।" if bn else "📸 Send it as a photo, not a file.")
            raise ApplicationHandlerStop
        photo = msg.photo[-1]
        digest = None
        try:
            f = await context.bot.get_file(photo.file_id)
            digest = hashlib.sha256(bytes(await f.download_as_bytearray())).hexdigest()
        except Exception as e:
            logging.warning("Deposit photo hash failed: %s", e)
        # নিচের যাচাই থেকে রেকর্ড সেভ পর্যন্ত কোনো await নেই, তাই দুবার ঢুকতে পারে না
        stop = dep_block_reason(uid, bn)
        if stop or dep_trx_used(d["trx"]):
            _dep.pop(uid, None)
            await msg.reply_text(stop or ("🚫 এই ID আগেই ব্যবহার হয়েছে।" if bn else "🚫 This ID has already been used."),
                                 reply_markup=get_main_keyboard(lang))
            raise ApplicationHandlerStop
        if any(x["s"] != "failed" and (x.get("uniq") == photo.file_unique_id or (digest and x.get("sha") == digest))
               for x in dep_list()):
            await msg.reply_text("🚫 এই স্ক্রিনশট আগেই ব্যবহার হয়েছে। এই পেমেন্টের আসল স্ক্রিনশট দিন।" if bn else
                                 "🚫 This screenshot was already used. Send the real one for this payment.")
            raise ApplicationHandlerStop
        _dep.pop(uid, None)
        warn = shot_reused(uid, photo)
        r = {"id": max((x["id"] for x in dep_list()), default=0) + 1, "u": uid, "m": d["m"],
             "amt": d["amt"], "rate": d["rate"], "trx": d["trx"], "s": "pending",
             "name": (user.first_name or "") + (f" @{user.username}" if user.username else ""),
             "photo": photo.file_id, "uniq": photo.file_unique_id, "sha": digest,
             "t": bd_now().strftime("%d-%m-%Y %H:%M")}
        dep_list().append(r)
        save_shop()
        sent = await notify_admin(context, warn + dep_card(r), photo=photo.file_id,
                                  reply_markup=dep_admin_kb(r["id"]))
        if sent is None:
            r["s"] = "failed"
            save_shop()
            _dep[uid] = d
            await msg.reply_text("⚠️ জমা হয়নি, আবার স্ক্রিনশট দিন।" if bn else "⚠️ Not submitted, please send it again.")
            raise ApplicationHandlerStop
        claim = dep_money(d["m"], d["amt"])
        await msg.reply_text(
            f"✅ আপনার ডিপোজিট সাবমিট হয়েছে! 🎉\n\n💰 পরিমাণ: {claim}\n🔎 এডমিন চেক করবেন।\n"
            "💵 সব সঠিক থাকলে ব্যালেন্সে টাকা যোগ হবে।\n\n🙏 একটু অপেক্ষা করুন ✨" if bn else
            f"✅ Your deposit has been submitted! 🎉\n\n💰 Amount: {claim}\n🔎 The admin will check it.\n"
            "💵 If correct, it will be added to your balance.\n\n🙏 Please wait ✨",
            reply_markup=get_main_keyboard(lang))
        raise ApplicationHandlerStop

    hint = {"shot": ("📸 স্ক্রিনশট (ছবি) দিন।", "📸 Send the screenshot."),
            "trx": ("🔖 আগে TrxID / Order ID লিখে পাঠান।", "🔖 Send the TrxID / Order ID first.")}
    await msg.reply_text(hint.get(d["step"], ("👇 নিচের বাটন ব্যবহার করুন।", "👇 Use the buttons below."))[0 if bn else 1])
    raise ApplicationHandlerStop


async def dep_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if update.effective_user.id != ADMIN_ID:
        await query.answer()
        return
    parts = query.data.split(":")
    act, rid = parts[1], int(parts[2])
    r = dep_find(rid)
    if not r or r["s"] != "pending":
        await query.answer("আগেই নিষ্পত্তি হয়েছে বা রেকর্ড নেই।", show_alert=True)
        return
    await query.answer()

    if act == "back":
        r.pop("prop", None)
        save_shop()
        await query.edit_message_text(f"↩️ ডিপোজিট #{rid} এখনও অপেক্ষায়। /deposit {rid}")
        return
    if act == "ok":
        adm_clear(context)
        _dep_admin[ADMIN_ID] = (rid, time.time())
        unit = "USDT" if r["m"] == "binance" else "টাকা"
        await query.message.reply_text(
            f"💰 ডিপোজিট #{rid}: আপনার অ্যাপে আসলে কত {unit} এসেছে? লিখুন।\n"
            f"(ইউজার লিখেছে {dep_money(r['m'], r['amt'])})")
        return
    if act == "fake":
        await query.message.reply_text(
            f"ডিপোজিট #{rid} কে ফেক বলবেন?",
            reply_markup=InlineKeyboardMarkup([[
                ibtn("↩️ না", f"dep:back:{rid}", GREEN),
                ibtn("❌ হ্যাঁ, ফেক", f"dep:fakeyes:{rid}", RED),
            ]]))
        return

    bn = get_lang(r["u"]) == "bn"
    if act == "fakeyes":
        r["s"] = "fake"
        save_shop()
        _dep_admin.pop(ADMIN_ID, None)
        await safe_send(
            context, r["u"],
            "🚨⚠️ সতর্কতা ⚠️🚨\n\n❌ আপনি কোনো ডিপোজিট করেননি। আপনার দেওয়া প্রুফটি ভুয়া (ফেক)।\n"
            "🚫 আবার এমন করলে আপনার অ্যাকাউন্ট ব্লক করা হতে পারে।" if bn else
            "🚨⚠️ Warning ⚠️🚨\n\n❌ No deposit was received. Your proof is fake.\n"
            "🚫 If you do this again, your account may be blocked.")
        await query.edit_message_text(f"❌ ডিপোজিট #{rid} ফেক হিসেবে বাতিল।")
        return

    # act == "yes": শুধু শেষবার লেখা পরিমাণের বাটনই কাজ করবে
    amt = r.get("prop")
    if not amt or len(parts) != 4 or int(parts[3]) != int(round(amt * 100)):
        await query.message.reply_text(f"⚠️ বাটনটি পুরনো। /deposit {rid} দিয়ে আবার করুন।")
        return
    credit = round(amt * r.get("rate", 1), 2)
    st = get_user_stats(r["u"])
    r.update(s="ok", paid=amt, credit=credit, done=bd_now().strftime("%d-%m-%Y %H:%M"))
    st["balance"] = round(float(st.get("balance", 0)) + credit, 4)
    st["dep_total"] = round(float(st.get("dep_total", 0)) + credit, 2)
    save_shop()
    save_user_stats()
    bal = get_user_stats(r["u"])["balance"]
    usdt = f" ({amt:.2f} USDT)" if r["m"] == "binance" else ""
    sent = await safe_send(
        context, r["u"],
        f"🎉 ডিপোজিট সফল হয়েছে!\n\n💰 যোগ হয়েছে: {credit:.2f}৳{usdt}\n💵 বর্তমান ব্যালেন্স: {bal:.2f}৳\n\n🙏 ধন্যবাদ! ✨"
        if bn else
        f"🎉 Deposit successful!\n\n💰 Added: {credit:.2f}৳{usdt}\n💵 Balance: {bal:.2f}৳\n\n🙏 Thank you! ✨")
    await query.edit_message_text(
        f"✅ ডিপোজিট #{rid}: {r['u']} এর ব্যালেন্সে {credit:.2f}৳ যোগ হয়েছে।"
        + ("" if sent else "\n⚠️ ইউজারকে মেসেজ যায়নি।"))


async def deposits_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/deposits — অপেক্ষমাণ তালিকা; /deposit ID — স্ক্রিনশটসহ আবার দেখুন।"""
    if update.effective_user.id != ADMIN_ID:
        return
    if context.args:
        r = dep_find(int(context.args[0])) if context.args[0].isdigit() else None
        if not r:
            await update.message.reply_text("রেকর্ড নেই।")
        elif r["s"] == "pending":
            await notify_admin(context, dep_card(r), photo=r["photo"], reply_markup=dep_admin_kb(r["id"]))
        else:
            await update.message.reply_text(
                f"#{r['id']}: অবস্থা {r['s']}, ইউজার {r['u']}, যোগ হয়েছে {r.get('credit', r.get('paid', 0))}৳")
        return
    rows = [x for x in dep_list() if x["s"] == "pending"]
    await update.message.reply_text(
        "\n".join(f"#{x['id']} • {DEP_NAME[x['m']]} • {dep_money(x['m'], x['amt'])} • {x['u']}" for x in rows[:30])
        + "\n\nদেখতে: /deposit ID" if rows else "✅ কোনো ডিপোজিট অপেক্ষায় নেই।")


async def dep_cancel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/depcancel ID — ভুলে অনুমোদিত ডিপোজিট ফেরত কাটে; ব্যালেন্সে না থাকলে বকেয়া হয়।"""
    if update.effective_user.id != ADMIN_ID:
        return
    a = context.args
    r = dep_find(int(a[0])) if a and a[0].isdigit() else None
    if not r or r["s"] != "ok":
        await update.message.reply_text("ব্যবহার: /depcancel ID (শুধু সফল ডিপোজিট)")
        return
    credit = r.get("credit", r.get("paid", 0))
    st = get_user_stats(r["u"])
    cut = round(min(float(st.get("balance", 0)), credit), 4)
    due = round(credit - cut, 4)
    r["s"] = "reversed"
    st["balance"] = round(float(st.get("balance", 0)) - cut, 4)
    st["debt"] = round(float(st.get("debt", 0) or 0) + due, 4)
    st["dep_total"] = round(max(0.0, float(st.get("dep_total", 0)) - credit), 2)
    save_shop()
    save_user_stats()
    msg = f"✅ #{r['id']} বাতিল। কাটা হয়েছে {cut:.2f}৳, বকেয়া {due:.2f}৳।"
    if float(st.get("wd_pending", 0)) > 0:
        msg += f"\n⚠️ এই ইউজারের {float(st['wd_pending']):.2f}৳ উইথড্র অপেক্ষায় আছে, দেখে নিন!"
    await update.message.reply_text(msg)


async def dep_unblock_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/depunblock USER_ID — ফেক ডিপোজিটের গণনা মাফ করে।"""
    if update.effective_user.id != ADMIN_ID:
        return
    a = context.args
    if not a or not a[0].isdigit():
        await update.message.reply_text("ব্যবহার: /depunblock USER_ID")
        return
    for x in dep_list():
        if x["u"] == int(a[0]) and x["s"] == "fake":
            x["forgiven"] = True
    save_shop()
    await update.message.reply_text("✅ ডিপোজিট আবার চালু হলো।")


async def set_deposit_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/setdeposit bkash|nagad|binance তারপর আপনার নির্দেশিকা (নাম্বার/UID সহ)।"""
    if update.effective_user.id != ADMIN_ID:
        return
    parts = (update.message.text or "").split(maxsplit=2)
    if len(parts) < 3 or parts[1].lower() not in DEP_NAME:
        await dep_panel_cmd(update, context)
        return
    m = parts[1].lower()
    settings["dep_text_" + m] = parts[2].strip()
    save_settings()
    await update.message.reply_text(f"✅ {DEP_NAME[m]} নির্দেশিকা সেভ হয়েছে:\n\n{settings['dep_text_' + m]}")


def main():
    start_keepalive()
    import telegram

    print("MOMIN_NEW v2 চালু হচ্ছে | python-telegram-bot", telegram.__version__)
    app = ApplicationBuilder().token(TOKEN).post_init(on_startup).post_stop(on_stop).build()

    # টেলিগ্রাম বিজনেস (Chat Automation) আপডেট সবার আগে ধরে অটো-রিপ্লাই দেয়; সাধারণ আপডেটে কিছু করে না
    app.add_handler(TypeHandler(Update, update_guard), group=-13)
    app.add_error_handler(on_error)
    app.add_handler(CommandHandler("commands", commands_cmd))
    app.add_handler(TypeHandler(Update, flood_guard), group=-12)     # 🛡️ ফ্লাড কন্ট্রোল (সবার আগে)
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND & filters.User(user_id=ADMIN_ID), nx_input),
        group=-8,
    )   # অ্যাডমিনের বোনাস/লিডারবোর্ড/সেটিংয়ের লেখা-ইনপুট
    app.add_handler(TypeHandler(Update, business_router), group=-5)
    # বট-ব্লক করা ইউজার ফিরে এলে তাকে আবার মেসেজের তালিকায় ফেরায়
    app.add_handler(TypeHandler(Update, touch_user), group=-6)
    app.add_handler(TypeHandler(Update, adm_drop_tool_wait), group=-7)

    # ব্লক করা ইউজারকে সবকিছুর আগে আটকে দিতে group=-1 (সবার আগে চলে)
    app.add_handler(MessageHandler(filters.ALL, check_blocked), group=-3)
    app.add_handler(CallbackQueryHandler(check_blocked), group=-3)
    # চ্যানেলে জয়েন না থাকলে মেনু/বাটন কিছুই কাজ করবে না
    app.add_handler(MessageHandler(filters.ALL, join_gate), group=-2)
    app.add_handler(CallbackQueryHandler(join_gate), group=-2)

    app.add_handler(
        MessageHandler(DepositFilter() & (filters.TEXT | filters.PHOTO | filters.Document.ALL) & ~filters.COMMAND, dep_router),
        group=-1,
    )   # 💳 ডিপোজিটের ধাপ
    # অ্যাডমিনের ফেসবুক স্টক যোগ-মোড (মেসেজ/.txt ফাইল) — সাধারণ হ্যান্ডলারের আগে
    app.add_handler(
        MessageHandler((TEXT_INPUT | filters.Document.ALL) & filters.User(user_id=ADMIN_ID), fb_add_input),
        group=-1,
    )

    app.add_handler(ChatMemberHandler(channel_leave_watch, ChatMemberHandler.CHAT_MEMBER))

    # 🛠️ অ্যাডমিন প্যানেলের লেখা-ইনপুট (প্যানেল কিছু চাইলেই কেবল কাজ করে, নইলে ছেড়ে দেয়)
    app.add_handler(
        MessageHandler(filters.ALL & ~filters.COMMAND & filters.User(user_id=ADMIN_ID), adm_input),
        group=-4,
    )

    conv = ConversationHandler(
        entry_points=[
            CallbackQueryHandler(
                conv_callback,
                pattern=r"^(withdraw_|sell_usd_start$|sell_usd_done$|fb_uid$|fb_cancel$|ig_2fa$|setprice_)",
            ),
            MessageHandler(
                filters.Regex("^(" + "|".join(re.escape(t) for t in SUBMIT_TEXTS) + ")$"),
                ask_proof,
            ),
            MessageHandler(
                filters.Regex("^(" + "|".join(re.escape(t) for t in UID_BTN_TEXTS) + ")$"),
                uid_button_entry,
            ),
            MessageHandler(filters.Regex("^" + re.escape(IG_2FA_TEXT) + "$"), ig_2fa_entry),
            MessageHandler(filters.Regex("^" + re.escape(TOTP_TEXT) + "$"), totp_entry),
            # রিস্টার্টের আগে যে ধাপে ছিল সেখান থেকে চালু (অন্য বাটনগুলোর পরে থাকবে)
            MessageHandler((TEXT_INPUT | filters.PHOTO) & ResumeFilter(), resume_step),
            MessageHandler(
                filters.Regex(WD_BTN_REGEX),
                withdraw_entry,
            ),
        ],
        states={
            WITHDRAW_NUM: [MessageHandler(TEXT_INPUT, receive_withdraw_num)],
            WITHDRAW_AMT: [MessageHandler(TEXT_INPUT, receive_withdraw_amt)],
            PRICE_INPUT: [MessageHandler(TEXT_INPUT, receive_price_input)],
            SELL_USD_AMT: [MessageHandler(TEXT_INPUT, receive_sell_usd_amt)],
            SELL_USD_PROOF: [MessageHandler(filters.PHOTO | TEXT_INPUT, receive_sell_usd_proof)],
            SELL_USD_ACC: [MessageHandler(TEXT_INPUT, receive_sell_usd_acc)],
            PROOF_SUBMIT: [MessageHandler(filters.PHOTO | TEXT_INPUT, receive_proof)],
            FB_UID: [MessageHandler(TEXT_INPUT, receive_fb_uid)],
            IG_2FA: [MessageHandler(TEXT_INPUT, receive_ig_2fa)],
            FB_COOKIES: [MessageHandler(TEXT_INPUT, receive_fb_cookies)],
            TOTP_KEY: [MessageHandler(TEXT_INPUT, receive_totp_key)],
        },
        fallbacks=[
            CommandHandler("cancel", cancel),
            MessageHandler(MENU_FILTER, cancel_and_route),
        ],
        allow_reentry=True,
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("profile", profile_command))
    app.add_handler(CommandHandler("leaderboard", lb_cmd))
    app.add_handler(CommandHandler("language", language_cmd))
    app.add_handler(CommandHandler(["bonus", "lbpanel"], nx_panel_cmd))
    app.add_handler(CommandHandler("gift", gift_cmd))
    app.add_handler(CommandHandler("export", export_cmd))
    app.add_handler(CommandHandler(["admin", "panel"], admin_panel_cmd))
    app.add_handler(CommandHandler("backup", backup_command))
    app.add_handler(CommandHandler("backupcheck", backupcheck_command))
    app.add_handler(
        MessageHandler(filters.Document.ALL & filters.CaptionRegex(r"^/restore"), restore_command)
    )
    app.add_handler(CommandHandler("online", online_notice))
    app.add_handler(CommandHandler("notice", notice_command))
    app.add_handler(
        MessageHandler(
            (filters.VIDEO | filters.VOICE | filters.PHOTO | filters.AUDIO | filters.Document.ALL) & filters.CaptionRegex(r"^/notice"), media_notice
        )
    )
    app.add_handler(
        MessageHandler(
            (filters.VIDEO | filters.VOICE | filters.PHOTO | filters.AUDIO | filters.Document.ALL) & filters.CaptionRegex(r"^/msg"), media_to_user
        )
    )
    app.add_handler(CommandHandler("settings", prices_panel))
    app.add_handler(CommandHandler("addtask", add_task))
    app.add_handler(CommandHandler("cleartasks", clear_tasks))
    app.add_handler(CommandHandler("addfb", add_fb_account))
    app.add_handler(CommandHandler("fblist", list_fb_accounts))
    app.add_handler(CommandHandler("clearfb", clear_fb_accounts))
    app.add_handler(CommandHandler("fbpanel", fb_panel_cmd))
    app.add_handler(CommandHandler("delfb", del_fb_account))
    app.add_handler(CommandHandler("fbpass", change_fb_pass_cmd))
    app.add_handler(CommandHandler("igpass", change_ig_pass_cmd))
    app.add_handler(CommandHandler("igpanel", ig_panel_cmd))
    app.add_handler(CommandHandler("addig", add_ig_usernames_cmd))
    app.add_handler(CommandHandler("iglist", list_ig_tasks))
    app.add_handler(CommandHandler("report", report_cmd))
    app.add_handler(CommandHandler("review", review_cmd))
    app.add_handler(CommandHandler("bulk", bulk_cmd))
    app.add_handler(CommandHandler("fraud", fraud_cmd))
    app.add_handler(CommandHandler("dailyreport", dailyreport_cmd))
    app.add_handler(CommandHandler("profit", profit_cmd))
    app.add_handler(CommandHandler("plbonus", plbonus_cmd))
    app.add_handler(CommandHandler("income", income_cmd))
    app.add_handler(CommandHandler("expense", expense_cmd))
    app.add_handler(CommandHandler("ledger", ledger_cmd))
    app.add_handler(CommandHandler("delentry", delentry_cmd))
    app.add_handler(CallbackQueryHandler(profit_callback, pattern=r"^pl:"))
    app.add_handler(CallbackQueryHandler(pl_extra_callback, pattern=r"^pl[wm]:"))
    app.add_handler(CommandHandler("reporttime", reporttime_cmd))
    app.add_handler(CallbackQueryHandler(report_callback, pattern=r"^rep(det|del|delyes)?:"))
    app.add_handler(CommandHandler("delig", del_ig_task))
    app.add_handler(CommandHandler("emojiid", emoji_id_cmd))
    app.add_handler(CommandHandler("setemoji", set_emoji_cmd))
    app.add_handler(CommandHandler("badg", late_bad_gmail))
    app.add_handler(CommandHandler("badfb", late_bad_facebook))
    app.add_handler(CommandHandler("badig", late_bad_instagram))
    app.add_handler(CommandHandler("addigtask", add_ig_task))
    app.add_handler(CommandHandler("clearigtasks", clear_ig_tasks))
    app.add_handler(CommandHandler("setprice", set_price))
    app.add_handler(CommandHandler("wdicon", set_wd_icon))
    app.add_handler(CommandHandler("showprices", prices_panel))
    app.add_handler(CommandHandler("prices", prices_panel))
    app.add_handler(CommandHandler("setsupportuser", set_support_username))
    app.add_handler(CommandHandler("setsupportmsg", set_support_message))
    app.add_handler(CommandHandler("resetsupportmsg", reset_support_message))
    app.add_handler(CommandHandler("setreferraltext", set_referral_text))
    app.add_handler(CommandHandler("clearreferraltext", clear_referral_text))
    app.add_handler(CommandHandler("rejectg", reject_gmail))
    app.add_handler(CommandHandler("rejectfb", reject_facebook))
    app.add_handler(CommandHandler("rejectig", reject_instagram))
    _media_f = (filters.VIDEO | filters.VOICE | filters.PHOTO | filters.AUDIO | filters.Document.ALL)
    app.add_handler(MessageHandler(_media_f & filters.CaptionRegex(r"^/rejectg"), reject_gmail_media))
    app.add_handler(MessageHandler(_media_f & filters.CaptionRegex(r"^/rejectfb"), reject_facebook_media))
    app.add_handler(MessageHandler(_media_f & filters.CaptionRegex(r"^/rejectig"), reject_instagram_media))
    app.add_handler(CommandHandler("bc", bc_command))
    app.add_handler(CommandHandler("broadcast", bc_command))
    app.add_handler(MessageHandler(_media_f & filters.CaptionRegex(r"^/(bc|broadcast)"), bc_media))
    app.add_handler(CommandHandler("add", add_balance))
    app.add_handler(CommandHandler("cut", cut_balance))
    app.add_handler(CommandHandler("refund", refund_balance))
    app.add_handler(CommandHandler("cutnotice", cut_notice_setting))
    app.add_handler(CommandHandler("setrefgmail", set_ref_gmail))
    app.add_handler(CommandHandler("users", total_users))
    app.add_handler(CommandHandler("activity", activity_cmd))
    app.add_handler(CommandHandler("info", user_info))
    app.add_handler(CommandHandler("tag", tag_cmd))
    app.add_handler(CommandHandler("untag", untag_cmd))
    app.add_handler(CommandHandler("note", note_cmd))
    app.add_handler(CommandHandler("notes", notes_cmd))
    app.add_handler(CommandHandler("delnote", delnote_cmd))
    app.add_handler(CommandHandler("tags", tags_cmd))
    app.add_handler(CommandHandler("autotag", autotag_cmd))
    app.add_handler(CommandHandler("block", block_user_cmd))
    app.add_handler(CommandHandler("unblock", unblock_user_cmd))
    app.add_handler(CommandHandler("msg", admin_send_message))
    app.add_handler(CommandHandler("aimsg", admin_ai_message))
    app.add_handler(
        MessageHandler(filters.PHOTO & filters.User(user_id=ADMIN_ID), handle_admin_photo)
    )
    app.add_handler(CallbackQueryHandler(gmail_review, pattern=r"^(gmok|gmx|fbok|fbx|igok|igx|ttok|ttx):[0-9]+$"))
    app.add_handler(CallbackQueryHandler(late_bad_cb, pattern=r"^(gm|fb|ig|tt)(bad|badyes|badno):[0-9]+$"))
    app.add_handler(CallbackQueryHandler(review_callback, pattern=r"^rv:"))
    app.add_handler(CallbackQueryHandler(og_action, pattern=r"^og(x|adv|fin|bad|badyes|badno):[0-9]+(:p)?$"))
    app.add_handler(CallbackQueryHandler(og_panel_cb, pattern=r"^og:"))
    app.add_handler(CallbackQueryHandler(admin_callback, pattern=r"^adm:"))
    app.add_handler(CallbackQueryHandler(work_callback, pattern=r"^wk:"))
    app.add_handler(CallbackQueryHandler(fb_admin_callback, pattern=r"^fbadm_"))
    app.add_handler(CallbackQueryHandler(ig_admin_callback, pattern=r"^igadm_"))
    app.add_handler(CallbackQueryHandler(wd_review, pattern=r"^wd(ok|x):[0-9]+:[0-9.]+$"))
    app.add_handler(CallbackQueryHandler(join_verify_cb, pattern=r"^join_verify$"))
    app.add_handler(CommandHandler("addtiktokname", add_tiktok_names_cmd))
    app.add_handler(CommandHandler("addtiktokusername", add_tiktok_names_cmd))
    app.add_handler(CommandHandler("addtiktokpass", add_tiktok_passwords_cmd))
    app.add_handler(CommandHandler("tiktokstock", tiktok_stock_cmd))
    app.add_handler(CommandHandler("cleartiktok", clear_tiktok_stock_cmd))
    app.add_handler(CommandHandler("badtt", late_bad_tiktok))
    app.add_handler(CommandHandler("rejecttt", reject_tiktok))
    app.add_handler(MessageHandler(_media_f & filters.CaptionRegex(r"^/rejecttt"), reject_tiktok_media))
    track_steps(conv)
    app.add_handler(TypeHandler(Update, session_restore), group=-10)
    app.add_handler(TypeHandler(Update, session_save), group=10)
    app.add_handler(CommandHandler("reasons", reasons_cmd))
    app.add_handler(CommandHandler("addreason", addreason_cmd))
    app.add_handler(CommandHandler("delreason", delreason_cmd))
    app.add_handler(CallbackQueryHandler(my_callback, pattern=r"^my:"))
    app.add_handler(CallbackQueryHandler(nx_callback, pattern=r"^nx:"))
    app.add_handler(CommandHandler("shop", shop_cmd))
    app.add_handler(CommandHandler("mypurchases", mypurchases_cmd))
    app.add_handler(CommandHandler("addstock", addstock_cmd))
    app.add_handler(CommandHandler("setcost", setcost_cmd))
    app.add_handler(CommandHandler("buyhistory", buyhistory_cmd))
    app.add_handler(CallbackQueryHandler(shop_callback, pattern=r"^shop:"))
    # ডিপোজিটের ধাপ (একই গ্রুপে সবার আগে দরকার, তাই আলাদা গ্রুপ নয়)
    app.add_handler(CommandHandler("setdeposit", set_deposit_cmd))
    app.add_handler(CallbackQueryHandler(dep_callback, pattern=r"^dep:(ok|fake|fakeyes|back|yes):[0-9]+(:[0-9]+)?$"))
    app.add_handler(CommandHandler(["deposits", "deposit"], deposits_cmd))
    app.add_handler(CommandHandler("depcancel", dep_cancel_cmd))
    app.add_handler(CommandHandler("depunblock", dep_unblock_cmd))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, tiktok_flow_router), group=-1)
    app.add_handler(conv)
    app.add_handler(CallbackQueryHandler(button_handler))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text_messages))

    print("Bot is running successfully with all features...")
    # business_message / business_connection আপডেট পেতে সব ধরনের আপডেট চালু রাখা হলো
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
