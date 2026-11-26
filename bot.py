import os
import time
import random
import sqlite3
import logging
import telebot
from telebot import types
from flask import Flask, request

# ============================================================
# CONFIGURATION
# ============================================================

# ТОКЕН БЕРЕТСЯ ИЗ ПЕРЕМЕННОЙ ОКРУЖЕНИЯ (Environment Variables)
TOKEN = os.environ.get('BOT_TOKEN')

if not TOKEN:
    print("⚠️ ОШИБКА: Переменная окружения BOT_TOKEN не задана!")

ADMIN_IDS = [5083283805, 1845692585, 7721268915] 

DB = "database.db"
PRICE_STARS = 5
QUICK_AMOUNTS = [50, 100, 250, 500, 1000, 5000]

VIP_PRICES = {
    "1_day": {"days": 1, "price": 99, "title": "VIP на 1 день"},
    "1_week": {"days": 7, "price": 150, "title": "VIP на 1 неделю"},
    "1_month": {"days": 30, "price": 400, "title": "VIP на 1 месяц"},
    "forever": {"days": 9999, "price": 800, "title": "VIP навсегда"}
}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

bot = telebot.TeleBot(TOKEN)
app = Flask(__name__)

states = {}
chats = {}
waiting = []
search_filters = {}

ADMIN_PAGE_SIZE = 8
pending_broadcast = {}

def is_admin(uid):
    return uid in ADMIN_IDS

def is_vip(uid):
    if is_admin(uid): return True
    user = get_user(uid)
    if user and user[7] > time.time(): return True
    return False

# ============================================================
# DATABASE
# ============================================================

def connect():
    con = sqlite3.connect(DB, timeout=20)
    con.execute("PRAGMA foreign_keys = ON")
    return con

def init_db():
    con = connect()
    con.execute("""
        CREATE TABLE IF NOT EXISTS users (
            uid INTEGER PRIMARY KEY, name TEXT, age INTEGER, gender TEXT, country TEXT DEFAULT '',
            photo TEXT DEFAULT '', banned INTEGER DEFAULT 0, vip_until INTEGER DEFAULT 0,
            last_partner INTEGER DEFAULT 0, hide_crown INTEGER DEFAULT 0
        )
    """)
    con.execute("CREATE TABLE IF NOT EXISTS reports (id INTEGER PRIMARY KEY AUTOINCREMENT, sender INTEGER, target INTEGER, reason TEXT, created INTEGER, status TEXT DEFAULT 'open')")
    con.execute("CREATE TABLE IF NOT EXISTS active_chats (uid INTEGER PRIMARY KEY, partner INTEGER NOT NULL)")
    con.execute("CREATE TABLE IF NOT EXISTS waiting_users (uid INTEGER PRIMARY KEY, created INTEGER NOT NULL)")
    con.execute("CREATE TABLE IF NOT EXISTS admin_logs (id INTEGER PRIMARY KEY AUTOINCREMENT, admin_id INTEGER, action TEXT, target INTEGER, created INTEGER)")
    
    user_columns = {row[1] for row in con.execute("PRAGMA table_info(users)").fetchall()}
    if "name" not in user_columns: con.execute("ALTER TABLE users ADD COLUMN name TEXT DEFAULT ''")
    if "vip_until" not in user_columns: con.execute("ALTER TABLE users ADD COLUMN vip_until INTEGER DEFAULT 0")
    if "last_partner" not in user_columns: con.execute("ALTER TABLE users ADD COLUMN last_partner INTEGER DEFAULT 0")
    if "hide_crown" not in user_columns: con.execute("ALTER TABLE users ADD COLUMN hide_crown INTEGER DEFAULT 0")

    report_columns = {row[1] for row in con.execute("PRAGMA table_info(reports)").fetchall()}
    if "status" not in report_columns: con.execute("ALTER TABLE reports ADD COLUMN status TEXT DEFAULT 'open'")
    con.commit(); con.close()

def get_user(uid):
    con = connect()
    row = con.execute("SELECT uid, name, age, gender, country, photo, banned, vip_until, last_partner, hide_crown FROM users WHERE uid=?", (uid,)).fetchone()
    con.close()
    return row

def is_banned(uid):
    user = get_user(uid)
    return bool(user and user[6] == 1)

def save_user(uid, name, age, gender):
    con = connect()
    con.execute("""
        INSERT INTO users (uid, name, age, gender) VALUES (?, ?, ?, ?)
        ON CONFLICT(uid) DO UPDATE SET name=excluded.name, age=excluded.age, gender=excluded.gender
    """, (uid, name, age, gender))
    con.commit(); con.close()

def set_vip(uid, days):
    con = connect()
    user = get_user(uid)
    current_vip = user[7] if user else 0
    now = int(time.time())
    if days >= 9999: new_vip = 9999999999
    else: new_vip = max(now, current_vip) + (days * 86400)
    con.execute("UPDATE users SET vip_until=? WHERE uid=?", (new_vip, uid))
    con.commit(); con.close()

def toggle_crown(uid):
    con = connect()
    user = get_user(uid)
    current = user[9] if user else 0
    new_val = 1 if current == 0 else 0
    con.execute("UPDATE users SET hide_crown=? WHERE uid=?", (new_val, uid))
    con.commit(); con.close()
    return new_val

def log_admin(action, target=None, admin_id=None):
    con = connect()
    admin = admin_id if admin_id else ADMIN_IDS[0]
    con.execute("INSERT INTO admin_logs(admin_id, action, target, created) VALUES (?, ?, ?, ?)", (admin, action, target, int(time.time())))
    con.commit(); con.close()

def load_runtime_data():
    global chats, waiting
    con = connect()
    rows = con.execute("SELECT uid, partner FROM active_chats").fetchall()
    restored = {uid: partner for uid, partner in rows if uid != partner}
    valid = {}
    for uid, partner in restored.items():
        if (restored.get(partner) == uid and get_user(uid) and get_user(partner) and not is_banned(uid) and not is_banned(partner)):
            valid[uid] = partner
    chats = valid
    con.execute("DELETE FROM active_chats")
    for uid, partner in chats.items(): con.execute("INSERT OR REPLACE INTO active_chats(uid, partner) VALUES (?, ?)", (uid, partner))
    queued = con.execute("SELECT uid FROM waiting_users ORDER BY created").fetchall()
    waiting = []
    for (uid,) in queued:
        if get_user(uid) and not is_banned(uid) and uid not in chats: waiting.append(uid)
    con.execute("DELETE FROM waiting_users")
    for uid in waiting: con.execute("INSERT OR IGNORE INTO waiting_users(uid, created) VALUES (?, ?)", (uid, int(time.time())))
    con.commit(); con.close()

# Инициализация базы при старте
init_db()
load_runtime_data()

# ============================================================
# GENERAL HELPERS & MENUS
# ============================================================

def send(uid, text, **kwargs):
    try: bot.send_message(uid, text, **kwargs)
    except Exception: logging.exception("Could not send message to %s", uid)

def main_menu(uid):
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True)
    kb.row("🔍 Найти собеседника")
    kb.row("👤 Моя анкета", "📸 Моё фото")
    kb.row("⏭ Следующий", "🛑 Остановить")
    kb.row("👁 Узнать пол/возраст", "👑 VIP-подписка")
    if is_vip(uid):
        kb.row("🔄 Вернуть собеседника", "⚙️ Настройки VIP")
    kb.row("🚨 Жалоба", "💎 Поддержать проект")
    return kb

def chat_menu():
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True)
    kb.row("⏭ Следующий", "🛑 Остановить")
    kb.row("🚨 Жалоба")
    return kb

def add_to_waiting(uid):
    if uid not in waiting: waiting.append(uid)
    con = connect()
    con.execute("INSERT OR REPLACE INTO waiting_users(uid, created) VALUES (?, ?)", (uid, int(time.time())))
    con.commit(); con.close()

def remove_from_waiting(uid):
    while uid in waiting: waiting.remove(uid)
    con = connect()
    con.execute("DELETE FROM waiting_users WHERE uid=?", (uid,))
    con.commit(); con.close()

def save_chat_pair(uid, partner):
    con = connect()
    con.execute("INSERT OR REPLACE INTO active_chats(uid, partner) VALUES (?, ?)", (uid, partner))
    con.execute("INSERT OR REPLACE INTO active_chats(uid, partner) VALUES (?, ?)", (partner, uid))
    con.commit(); con.close()

def end_chat(uid, notify=True):
    partner = chats.pop(uid, None)
    con = connect()
    con.execute("DELETE FROM active_chats WHERE uid=?", (uid,))
    if partner is not None:
        chats.pop(partner, None)
        con.execute("DELETE FROM active_chats WHERE uid=?", (partner,))
        con.execute("UPDATE users SET last_partner=? WHERE uid=?", (partner, uid))
        con.execute("UPDATE users SET last_partner=? WHERE uid=?", (uid, partner))
    con.commit(); con.close()
    if partner is not None and notify: 
        send(partner, "Собеседник завершил диалог.", reply_markup=main_menu(partner))

# ============================================================
# VIP & DONATION HELPERS
# ============================================================

def get_vip_keyboard():
    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.add(types.InlineKeyboardButton("1 день (99 ⭐)", callback_data="buyvip_1_day"), types.InlineKeyboardButton("1 неделя (150 ⭐)", callback_data="buyvip_1_week"))
    markup.add(types.InlineKeyboardButton("1 месяц (400 ⭐)", callback_data="buyvip_1_month"), types.InlineKeyboardButton("Навсегда (800 ⭐)", callback_data="buyvip_forever"))
    return markup

def send_vip_invoice(chat_id, vip_key):
    vip_info = VIP_PRICES[vip_key]
    prices = [types.LabeledPrice(label=vip_info["title"], amount=vip_info["price"])]
    try:
        bot.send_invoice(chat_id=chat_id, title=vip_info["title"], description="Открывает доступ к поиску по полу и возрасту.",
            invoice_payload=f"buyvip_{vip_key}", provider_token="", currency="XTR", prices=prices, start_parameter="vip")
    except Exception as e:
        logging.error(f"Ошибка выставления счета VIP: {e}")
        bot.send_message(chat_id, "❌ Не удалось создать счет. Попробуйте позже.")

def get_donate_keyboard():
    markup = types.InlineKeyboardMarkup(row_width=3)
    buttons = [types.InlineKeyboardButton(f"{amount} ⭐", callback_data=f"donate_{amount}") for amount in QUICK_AMOUNTS]
    for i in range(0, len(buttons), 3): markup.row(*buttons[i:i+3])
    markup.add(types.InlineKeyboardButton("💳 Перевести донат (своя сумма)", callback_data="donate_custom"))
    markup.add(types.InlineKeyboardButton("🕵️ Сделать анонимный донат", callback_data="donate_anonymous"))
    return markup

def send_donate_invoice(chat_id, amount, is_anonymous=False):
    title = f"Донат {amount} ⭐"
    if is_anonymous: title += " (Анонимно)"
    prices = [types.LabeledPrice(label=title, amount=amount)]
    try:
        bot.send_invoice(chat_id=chat_id, title=title, description="Поддержите проект! Спасибо за вашу щедрость. ❤️",
            invoice_payload=f"donate_{amount}_{is_anonymous}", provider_token="", currency="XTR", prices=prices, start_parameter="donate")
    except Exception as e:
        logging.error(f"Ошибка выставления счета: {e}")
        bot.send_message(chat_id, "❌ Не удалось создать счет. Попробуйте позже.")

# ============================================================
# PAYMENTS (TELEGRAM STARS)
# ============================================================

@bot.pre_checkout_query_handler(func=lambda query: True)
def process_pre_checkout_query(pre_checkout_query):
    bot.answer_pre_checkout_query(pre_checkout_query.id, ok=True)

@bot.message_handler(content_types=['successful_payment'])
def process_successful_payment(message):
    uid = message.chat.id
    payment_info = message.successful_payment
    payload = payment_info.invoice_payload
    amount = payment_info.total_amount
    
    if payload.startswith("buyvip_"):
        vip_key = payload.replace("buyvip_", "")
        if vip_key in VIP_PRICES:
            set_vip(uid, VIP_PRICES[vip_key]["days"])
            bot.send_message(uid, f"👑 *Поздравляем!*\n\nВы успешно приобрели {VIP_PRICES[vip_key]['title']}!\nТеперь вам доступен поиск по полу и возрасту, функция возврата, а также настройки короны.", parse_mode="Markdown", reply_markup=main_menu(uid))
            for a_id in ADMIN_IDS:
                try: bot.send_message(a_id, f"💰 *Новая покупка VIP!*\nПользователь `{uid}` купил {VIP_PRICES[vip_key]['title']} за {amount} ⭐.", parse_mode="Markdown")
                except: pass

    elif payload.startswith("reveal_"):
        parts = payload.split("_")
        buyer_id, target_id = int(parts[1]), int(parts[2])
        target_user = get_user(target_id)
        if target_user:
            user_name = target_user[1] if target_user[1] else "Не указано"
            text = f"👁 ИНФОРМАЦИЯ О СОБЕСЕДНИКЕ\n\n👤 Имя: {user_name}\n🎂 Возраст: {target_user[2]}\nПол: {target_user[3]}\n🌍 Страна: {target_user[4] or 'Не указана'}\n\n⭐ Спасибо за покупку!"
            send(buyer_id, text)
            if chats.get(buyer_id) != target_id: send(buyer_id, "⚠️ Внимание: ваш собеседник уже завершил диалог.")
        else: send(buyer_id, "❌ Не удалось найти информацию о пользователе.")

    elif payload.startswith("donate_"):
        is_anonymous = "True" in payload
        bot.send_message(uid, f"✅ *Спасибо за донат {amount} ⭐!*\n\nВаша поддержка очень важна для нас. ❤️", parse_mode="Markdown")
        user = message.from_user
        user_name = f"@{user.username}" if user.username else user.first_name
        admin_text = f"💰 *Новый донат!*\n\nСумма: *{amount} ⭐*\nОт: {user_name} (ID: `{user.id}`)\nАнонимный: {'Да' if is_anonymous else 'Нет'}"
        for a_id in ADMIN_IDS:
            try: bot.send_message(a_id, admin_text, parse_mode="Markdown")
            except: pass

# ============================================================
# REGISTRATION
# ============================================================

@bot.message_handler(commands=["start"])
def start(message):
    uid = message.chat.id
    if is_banned(uid):
        bot.send_message(uid, "⛔ Твой доступ заблокирован."); return
    if get_user(uid):
        states.pop(uid, None)
        bot.send_message(uid, "💙 С возвращением в «Новые знакомства»!", reply_markup=main_menu(uid)); return
    states[uid] = "confirm"
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True)
    kb.add("✅ Мне исполнилось 18 лет")
    bot.send_message(uid, "💙 НОВЫЕ ЗНАКОМСТВА\n\nЗдесь ты можешь общаться анонимно, знакомиться и находить новых друзей.\n\n🔞 Сервис предназначен только для лиц 18+.\nПодтверди свой возраст.", reply_markup=kb)

@bot.message_handler(commands=['donate'])
def donate_command(message):
    bot.send_message(message.chat.id, "💎 *Поддержка проекта*\n\nВыберите сумму или введите свою:", parse_mode="Markdown", reply_markup=get_donate_keyboard())

@bot.message_handler(commands=['vip'])
def vip_command(message):
    bot.send_message(message.chat.id, "👑 *VIP-подписка*\n\nОткрывает доступ к поиску собеседника по полу и возрасту, а также функцию возврата.\n\nВыберите тариф:", parse_mode="Markdown", reply_markup=get_vip_keyboard())

def registration(message):
    uid = message.chat.id
    text = message.text or ""
    state = states.get(uid)
    
    if state == "confirm":
        if text != "✅ Мне исполнилось 18 лет":
            send(uid, "Для регистрации необходимо подтвердить 18+."); return True
        states[uid] = "name"
        send(uid, "📝 Напиши своё имя (или никнейм), которое будут видеть другие."); return True

    if state == "name":
        if len(text) < 2 or len(text) > 30:
            send(uid, "Имя должно быть от 2 до 30 символов. Попробуй еще раз."); return True
        states[uid] = {"step": "age", "name": text}
        send(uid, "🎂 Введи свой возраст (18–99)."); return True

    if state and isinstance(state, dict) and state.get("step") == "age":
        try:
            age = int(text)
            if not 18 <= age <= 99: raise ValueError
        except ValueError:
            send(uid, "Введи число от 18 до 99."); return True
        states[uid] = {"step": "gender", "name": state["name"], "age": age}
        kb = types.ReplyKeyboardMarkup(resize_keyboard=True)
        kb.row("👨 Парень", "👩 Девушка")
        send(uid, "Выбери пол:", reply_markup=kb); return True

    if state and isinstance(state, dict) and state.get("step") == "gender":
        if text not in ("👨 Парень", "👩 Девушка"):
            send(uid, "Выбери один из предложенных вариантов."); return True
        save_user(uid, state["name"], state["age"], text)
        states.pop(uid, None)
        bot.send_message(uid, "🎉 Анкета создана!\nДобро пожаловать в «Новые знакомства».", reply_markup=main_menu(uid)); return True
    return False

# ============================================================
# RANDOM CHAT & PROFILE & FILTERS
# ============================================================

def check_filter(user, f):
    if not f: return True
    if f.get('gender') and f['gender'] != "Any":
        if user[3] != f['gender']: return False
    if f.get('age_min') and f.get('age_max'):
        if not (f['age_min'] <= user[2] <= f['age_max']): return False
    return True

def format_partner_card(user_data):
    name = user_data[1] if user_data[1] else "Не указано"
    if is_vip(user_data[0]) and user_data[9] == 0:
        name += " 👑"
    gender = "Д" if "Девушка" in user_data[3] else "М"
    return name, gender

def start_search(uid):
    if uid in waiting:
        send(uid, "🔎 Поиск продолжается... Подожди.", reply_markup=chat_menu()); return
        
    my_filter = search_filters.get(uid)
    candidates = []
    for o in waiting:
        if o == uid or o in chats or is_banned(o) or not get_user(o): continue
        if not check_filter(get_user(o), my_filter): continue
        other_filter = search_filters.get(o)
        if not check_filter(get_user(uid), other_filter): continue
        candidates.append(o)

    if candidates:
        partner = random.choice(candidates)
        remove_from_waiting(partner)
        chats[uid] = partner
        chats[partner] = uid
        save_chat_pair(uid, partner)
        search_filters.pop(uid, None)
        search_filters.pop(partner, None)
        
        p_user = get_user(partner)
        if is_vip(uid):
            p_name, p_gender = format_partner_card(p_user)
            text = f"💙 Найден собеседник\n\nПол - {p_gender}\nВозраст - {p_user[2]}\nИмя - {p_name}"
            if p_user[5]:
                try: bot.send_photo(uid, p_user[5], caption=text, reply_markup=chat_menu())
                except Exception: send(uid, text, reply_markup=chat_menu())
            else: send(uid, text, reply_markup=chat_menu())
        else:
            send(uid, "💙 Собеседник найден\n\nПол - ?\nВозраст - ?\nИмя - ?\n\nУзнать информацию: нажми «👁 Узнать пол/возраст».", reply_markup=chat_menu())
            
        u_user = get_user(uid)
        if is_vip(partner):
            u_name, u_gender = format_partner_card(u_user)
            text = f"💙 Найден собеседник\n\nПол - {u_gender}\nВозраст - {u_user[2]}\nИмя - {u_name}"
            if u_user[5]:
                try: bot.send_photo(partner, u_user[5], caption=text, reply_markup=chat_menu())
                except Exception: send(partner, text, reply_markup=chat_menu())
            else: send(partner, text, reply_markup=chat_menu())
        else:
            send(partner, "💙 Собеседник найден\n\nПол - ?\nВозраст - ?\nИмя - ?\n\nУзнать информацию: нажми «👁 Узнать пол/возраст».", reply_markup=chat_menu())
    else:
        add_to_waiting(uid)
        send(uid, "🔎 Ищем собеседника. Подожди немного...", reply_markup=chat_menu())

def find_partner(uid):
    if is_banned(uid): return
    if not get_user(uid):
        send(uid, "❌ Ты еще не заполнил анкету! Отправь /start и пройди регистрацию."); return
    if uid in chats:
        send(uid, "Ты уже общаешься с собеседником."); return
    
    if is_vip(uid):
        states[uid] = "filter_gender"
        kb = types.InlineKeyboardMarkup(row_width=3)
        kb.add(
            types.InlineKeyboardButton("👨 Парень", callback_data="f_gender_👨 Парень"),
            types.InlineKeyboardButton("👩 Девушка", callback_data="f_gender_👩 Девушка"),
            types.InlineKeyboardButton("🌍 Любой", callback_data="f_gender_Any")
        )
        bot.send_message(uid, "👑 *VIP-поиск*\n\nКого ищем по полу?", parse_mode="Markdown", reply_markup=kb)
    else:
        start_search(uid)

def show_profile(uid):
    user = get_user(uid)
    if not user: return
    user_name = user[1] if user[1] else "Не указано"
    
    crown = ""
    if is_vip(uid) and user[9] == 0:
        crown = " 👑"
        
    vip_text = ""
    if is_vip(uid):
        vip_text = "\n👑 VIP: Активен"
        if not is_admin(uid) and user[7] < 9999999999:
            expire = time.strftime("%d.%m.%Y %H:%M", time.localtime(user[7]))
            vip_text += f" (до {expire})"
    
    text = f"👤 ТВОЯ АНКЕТА\n\n👤 Имя: {user_name}{crown}\n🎂 Возраст: {user[2]}\nПол: {user[3]}\n🌍 Страна: {user[4] or 'Не указана'}{vip_text}"
    if user[5]:
        try: bot.send_photo(uid, user[5], caption=text)
        except Exception: send(uid, text)
    else: send(uid, text)

# ============================================================
# ADMIN PANEL
# ============================================================

def admin_keyboard():
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(types.InlineKeyboardButton("👥 Пользователи", callback_data="admin:users:0"), types.InlineKeyboardButton("📊 Статистика", callback_data="admin:stats"))
    kb.add(types.InlineKeyboardButton("🚨 Жалобы", callback_data="admin:reports:0"), types.InlineKeyboardButton("📢 Рассылка", callback_data="admin:broadcast"))
    kb.add(types.InlineKeyboardButton("🔎 Найти пользователя", callback_data="admin:find"), types.InlineKeyboardButton("📜 Журнал", callback_data="admin:logs"))
    return kb

def admin_back_keyboard():
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("⬅️ Главное меню", callback_data="admin:home"))
    return kb

def admin_show_user(admin_id, target_id):
    user = get_user(target_id)
    if not user:
        send(admin_id, "❌ Пользователь не найден.", reply_markup=admin_back_keyboard()); return
    user_name = user[1] if user[1] else "Не указано"
    crown = " (Скрыта)" if user[9] else ""
    status = "⛔ Заблокирован" if user[6] else "✅ Активен"
    vip_status = "Нет"
    if user[7] > time.time():
        if user[7] >= 9999999999: vip_status = "Навсегда"
        else: vip_status = time.strftime("%d.%m.%Y %H:%M", time.localtime(user[7]))
    
    text = f"👤 ИНФОРМАЦИЯ О ПОЛЬЗОВАТЕЛЕ\n\n🆔 ID: {user[0]}\n👤 Имя: {user_name}\n🎂 Возраст: {user[2]}\nПол: {user[3]}\n🌍 Страна: {user[4] or 'Не указана'}\nСтатус: {status}\n👑 VIP: {vip_status}{crown}\n💬 В диалоге: {'Да' if target_id in chats else 'Нет'}\n🔎 В поиске: {'Да' if target_id in waiting else 'Нет'}"
    kb = types.InlineKeyboardMarkup()
    if user[6]: kb.add(types.InlineKeyboardButton("🔓 Разблокировать", callback_data=f"admin:unban:{target_id}"))
    else: kb.add(types.InlineKeyboardButton("⛔ Заблокировать", callback_data=f"admin:ban:{target_id}"))
    kb.add(types.InlineKeyboardButton("⬅️ Главное меню", callback_data="admin:home"))
    send(admin_id, text, reply_markup=kb)

def admin_users(admin_id, page=0):
    page = max(0, page)
    con = connect()
    total = con.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    users = con.execute("SELECT uid, name, age, gender, banned, vip_until FROM users ORDER BY uid DESC LIMIT ? OFFSET ?", (ADMIN_PAGE_SIZE, page * ADMIN_PAGE_SIZE)).fetchall()
    con.close()
    text = f"👥 ПОЛЬЗОВАТЕЛИ\n\nВсего: {total}\nСтраница: {page + 1}\n\n"
    kb = types.InlineKeyboardMarkup()
    for uid, name, age, gender, banned, vip in users:
        status = "⛔" if banned else "🟢"
        if vip > time.time(): status += "👑"
        display_name = name[:10] + ".." if name and len(name) > 10 else (name or "Без имени")
        kb.add(types.InlineKeyboardButton(f"{status} {uid} | {display_name} | {age} лет", callback_data=f"admin:user:{uid}"))
    nav = []
    if page > 0: nav.append(types.InlineKeyboardButton("⬅️ Назад", callback_data=f"admin:users:{page - 1}"))
    if (page + 1) * ADMIN_PAGE_SIZE < total: nav.append(types.InlineKeyboardButton("➡️ Далее", callback_data=f"admin:users:{page + 1}"))
    if nav: kb.row(*nav)
    kb.add(types.InlineKeyboardButton("⬅️ Главное меню", callback_data="admin:home"))
    send(admin_id, text, reply_markup=kb)

def admin_stats(admin_id):
    con = connect()
    total = con.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    banned = con.execute("SELECT COUNT(*) FROM users WHERE banned=1").fetchone()[0]
    active = total - banned
    reports = con.execute("SELECT COUNT(*) FROM reports").fetchone()[0]
    open_reports = con.execute("SELECT COUNT(*) FROM reports WHERE status='open'").fetchone()[0]
    con.close()
    text = f"📊 СТАТИСТИКА БОТА\n\n👥 Всего: {total}\n🟢 Активных: {active}\n⛔ Заблокировано: {banned}\n\n💬 Активных диалогов: {len(chats) // 2}\n🔎 В поиске: {len(waiting)}\n\n🚨 Всего жалоб: {reports}\n📂 Необработанных: {open_reports}"
    send(admin_id, text, reply_markup=admin_back_keyboard())

def admin_reports(admin_id, page=0):
    page = max(0, page)
    con = connect()
    total = con.execute("SELECT COUNT(*) FROM reports").fetchone()[0]
    rows = con.execute("SELECT id, sender, target, reason, status FROM reports ORDER BY id DESC LIMIT ? OFFSET ?", (ADMIN_PAGE_SIZE, page * ADMIN_PAGE_SIZE)).fetchall()
    con.close()
    if not rows:
        send(admin_id, "🚨 Жалоб пока нет.", reply_markup=admin_back_keyboard()); return
    text = f"🚨 ЖАЛОБЫ\nВсего: {total}\nСтраница: {page + 1}\n\n"
    kb = types.InlineKeyboardMarkup()
    for rid, sender, target, reason, status in rows:
        text += f"#{rid} | От: {sender} | На: {target}\nСтатус: {'📂 Открыта' if status == 'open' else '✅ Закрыта'}\nПричина: {(reason or '')[:180]}\n\n"
        if status == "open": kb.add(types.InlineKeyboardButton(f"✅ Закрыть жалобу #{rid}", callback_data=f"admin:report_done:{rid}:{page}"))
    nav = []
    if page > 0: nav.append(types.InlineKeyboardButton("⬅️ Назад", callback_data=f"admin:reports:{page - 1}"))
    if (page + 1) * ADMIN_PAGE_SIZE < total: nav.append(types.InlineKeyboardButton("➡️ Далее", callback_data=f"admin:reports:{page + 1}"))
    if nav: kb.row(*nav)
    kb.add(types.InlineKeyboardButton("⬅️ Главное меню", callback_data="admin:home"))
    send(admin_id, text, reply_markup=kb)

def admin_logs(admin_id):
    con = connect()
    rows = con.execute("SELECT action, target, created FROM admin_logs ORDER BY id DESC LIMIT 15").fetchall()
    con.close()
    if not rows:
        send(admin_id, "📜 Журнал пока пуст.", reply_markup=admin_back_keyboard()); return
    text = "📜 ПОСЛЕДНИЕ ДЕЙСТВИЯ\n\n"
    for action, target, created in rows:
        date = time.strftime("%d.%m.%Y %H:%M", time.localtime(created))
        text += f"• {date}: {action}"
        if target is not None: text += f" (ID: {target})"
        text += "\n"
    send(admin_id, text, reply_markup=admin_back_keyboard())

def ban_user(uid, admin_id):
    con = connect()
    con.execute("UPDATE users SET banned=1 WHERE uid=?", (uid,))
    con.commit(); con.close()
    remove_from_waiting(uid)
    end_chat(uid)
    states.pop(uid, None)
    log_admin("Заблокирован пользователь", uid, admin_id)
    send(uid, "⛔ Твой доступ к боту заблокирован.")

def unban_user(uid, admin_id):
    con = connect()
    con.execute("UPDATE users SET banned=0 WHERE uid=?", (uid,))
    con.commit(); con.close()
    log_admin("Разблокирован пользователь", uid, admin_id)

@bot.message_handler(commands=["admin"])
def admin_command(message):
    if not is_admin(message.from_user.id): return
    states.pop(message.from_user.id, None)
    bot.send_message(message.from_user.id, "💙 ПАНЕЛЬ АДМИНИСТРАТОРА\n\nВыбери нужный раздел:", reply_markup=admin_keyboard())

@bot.callback_query_handler(func=lambda call: call.data.startswith("admin:"))
def admin_callbacks(call):
    global pending_broadcast
    if not is_admin(call.from_user.id):
        bot.answer_callback_query(call.id, "⛔ Нет доступа."); return
    parts = call.data.split(":")
    action = parts[1]
    bot.answer_callback_query(call.id)
    admin_id = call.from_user.id
    try:
        if action == "home":
            states.pop(admin_id, None)
            bot.send_message(admin_id, "💙 ГЛАВНОЕ МЕНЮ АДМИНИСТРАТОРА", reply_markup=admin_keyboard())
        elif action == "users": admin_users(admin_id, int(parts[2]))
        elif action == "user": admin_show_user(admin_id, int(parts[2]))
        elif action == "stats": admin_stats(admin_id)
        elif action == "reports": admin_reports(admin_id, int(parts[2]))
        elif action == "ban":
            target = int(parts[2])
            if target in ADMIN_IDS:
                send(admin_id, "Нельзя заблокировать администратора."); return
            ban_user(target, admin_id)
            send(admin_id, f"⛔ Пользователь {target} заблокирован.")
            admin_show_user(admin_id, target)
        elif action == "unban":
            target = int(parts[2])
            unban_user(target, admin_id)
            send(admin_id, f"✅ Пользователь {target} разблокирован.")
            admin_show_user(admin_id, target)
        elif action == "report_done":
            report_id = int(parts[2])
            page = int(parts[3]) if len(parts) > 3 else 0
            con = connect()
            con.execute("UPDATE reports SET status='closed' WHERE id=?", (report_id,))
            con.commit(); con.close()
            log_admin("Закрыта жалоба", report_id, admin_id)
            send(admin_id, f"✅ Жалоба #{report_id} закрыта.")
            admin_reports(admin_id, page)
        elif action == "find":
            states[admin_id] = "admin_find_user"
            send(admin_id, "🔎 Введи Telegram ID пользователя:")
        elif action == "broadcast":
            states[admin_id] = "admin_broadcast"
            send(admin_id, "📢 Отправь текст рассылки. Я покажу предварительный просмотр.")
        elif action == "broadcast_confirm":
            message_text = pending_broadcast.pop(admin_id, None)
            if not message_text:
                send(admin_id, "❌ Нет сообщения для рассылки."); return
            states.pop(admin_id, None)
            con = connect()
            ids = con.execute("SELECT uid FROM users WHERE banned=0").fetchall()
            con.close()
            success = 0; failed = 0
            for (target,) in ids:
                try:
                    bot.send_message(target, "📢 Сообщение администрации:\n\n" + message_text)
                    success += 1
                except Exception: failed += 1
            log_admin("Выполнена рассылка", None, admin_id)
            send(admin_id, f"✅ РАССЫЛКА ЗАВЕРШЕНА\n\nУспешно: {success}\nОшибок: {failed}\nВсего получателей: {len(ids)}", reply_markup=admin_keyboard())
        elif action == "broadcast_cancel":
            pending_broadcast.pop(admin_id, None)
            states.pop(admin_id, None)
            send(admin_id, "❌ Рассылка отменена.", reply_markup=admin_keyboard())
        elif action == "logs": admin_logs(admin_id)
    except (ValueError, IndexError): send(admin_id, "❌ Некорректные данные кнопки.")
    except Exception:
        logging.exception("Admin callback error")
        send(admin_id, "❌ Не удалось выполнить действие.")

# ============================================================
# VIP & DONATION CALLBACKS
# ============================================================

@bot.callback_query_handler(func=lambda call: call.data.startswith('buyvip_'))
def callback_buyvip(call):
    vip_key = call.data.replace("buyvip_", "")
    if vip_key in VIP_PRICES:
        bot.answer_callback_query(call.id)
        send_vip_invoice(call.from_user.id, vip_key)
    else: bot.answer_callback_query(call.id, "❌ Ошибка тарифа.")

@bot.callback_query_handler(func=lambda call: call.data.startswith('donate_'))
def callback_donate(call):
    data = call.data
    if data == "donate_custom":
        states[call.from_user.id] = "waiting_custom_donate"
        bot.answer_callback_query(call.id)
        bot.send_message(call.from_user.id, "✍️ Введите сумму в звездах (целое число):\n\nНапример: `150`", parse_mode="Markdown"); return
    if data == "donate_anonymous":
        bot.answer_callback_query(call.id)
        markup = types.InlineKeyboardMarkup(row_width=3)
        buttons = [types.InlineKeyboardButton(f"{amt} ⭐", callback_data=f"anon_{amt}") for amt in QUICK_AMOUNTS]
        for i in range(0, len(buttons), 3): markup.row(*buttons[i:i+3])
        markup.add(types.InlineKeyboardButton("⬅️ Назад", callback_data="back_to_menu"))
        bot.send_message(call.from_user.id, "🕵️ *Анонимный донат*\nВыберите сумму:", parse_mode="Markdown", reply_markup=markup); return
    if data == "back_to_menu":
        bot.answer_callback_query(call.id)
        bot.send_message(call.from_user.id, "Выберите сумму доната:", reply_markup=get_donate_keyboard()); return
    try:
        amount = int(data.split('_')[1])
        bot.answer_callback_query(call.id)
        send_donate_invoice(call.from_user.id, amount)
    except (ValueError, IndexError): bot.answer_callback_query(call.id, "❌ Ошибка. Попробуйте снова.")

@bot.callback_query_handler(func=lambda call: call.data.startswith('anon_'))
def callback_anonymous(call):
    try:
        amount = int(call.data.split('_')[1])
        bot.answer_callback_query(call.id)
        send_donate_invoice(call.from_user.id, amount, is_anonymous=True)
    except (ValueError, IndexError): bot.answer_callback_query(call.id, "❌ Ошибка. Попробуйте снова.")

@bot.callback_query_handler(func=lambda call: call.data.startswith('f_gender_'))
def callback_filter_gender(call):
    uid = call.from_user.id
    gender = call.data.replace("f_gender_", "")
    if gender != "Any": gender = "👨 Парень" if gender == "👨 Парень" else "👩 Девушка"
        
    search_filters[uid] = {'gender': gender, 'age_min': None, 'age_max': None}
    states.pop(uid, None) 
    
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        types.InlineKeyboardButton("18-20", callback_data="f_age_18_20"),
        types.InlineKeyboardButton("20-25", callback_data="f_age_20_25"),
        types.InlineKeyboardButton("25-30", callback_data="f_age_25_30"),
        types.InlineKeyboardButton("30+", callback_data="f_age_30_99")
    )
    kb.add(types.InlineKeyboardButton("🌍 Любой возраст", callback_data="f_age_0_0"))
    
    bot.answer_callback_query(call.id)
    bot.edit_message_text("👑 *VIP-поиск*\n\nВыберите желаемый возраст собеседника:", chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="Markdown", reply_markup=kb)

@bot.callback_query_handler(func=lambda call: call.data.startswith('f_age_'))
def callback_filter_age(call):
    uid = call.from_user.id
    parts = call.data.split("_") 
    min_age = int(parts[2])
    max_age = int(parts[3])
    
    if min_age == 0 and max_age == 0:
        search_filters[uid]['age_min'] = None
        search_filters[uid]['age_max'] = None
    else:
        search_filters[uid]['age_min'] = min_age
        search_filters[uid]['age_max'] = max_age
        
    bot.answer_callback_query(call.id)
    bot.edit_message_text("👑 *VIP-поиск*\n\nИщем собеседника с выбранными параметрами...", chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="Markdown")
    start_search(uid)

@bot.callback_query_handler(func=lambda call: call.data.startswith('toggle_crown_'))
def callback_toggle_crown(call):
    uid = call.from_user.id
    new_val = toggle_crown(uid)
    status = "скрыта" if new_val == 1 else "показана"
    bot.answer_callback_query(call.id, f"Корона {status}!")
    
    kb = types.InlineKeyboardMarkup()
    btn_text = "👁 Показать корону" if new_val == 1 else "🙈 Скрыть корону"
    kb.add(types.InlineKeyboardButton(btn_text, callback_data=f"toggle_crown_{uid}"))
    bot.edit_message_text(f"⚙️ *Настройки VIP*\n\nВаша корона сейчас: *{status}*.\n\nДругие пользователи {'не увидят' if new_val == 1 else 'увидят'} значок 👑 рядом с вашим именем.", chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="Markdown", reply_markup=kb)

@bot.callback_query_handler(func=lambda call: call.data.startswith('restore_'))
def callback_restore_partner(call):
    action = call.data.split("_")[1]
    initiator_id = int(call.data.split("_")[2])
    target_id = call.from_user.id
    
    if action == "accept":
        if initiator_id in chats:
            bot.answer_callback_query(call.id, "Этот пользователь уже общается с кем-то другим.", show_alert=True)
            bot.edit_message_text("❌ Пользователь уже нашел нового собеседника.", chat_id=call.message.chat.id, message_id=call.message.message_id); return
        if target_id in chats:
            bot.answer_callback_query(call.id, "Вы уже в активном диалоге.", show_alert=True)
            bot.edit_message_text("❌ Вы уже общаетесь с кем-то другим. Завершите диалог.", chat_id=call.message.chat.id, message_id=call.message.message_id); return
            
        chats[initiator_id] = target_id
        chats[target_id] = initiator_id
        save_chat_pair(initiator_id, target_id)
        bot.answer_callback_query(call.id, "Диалог восстановлен!")
        bot.edit_message_text("💙 Диалог восстановлен! Можете продолжить общение.", chat_id=call.message.chat.id, message_id=call.message.message_id)
        send(initiator_id, "💙 Собеседник согласился вернуть диалог! Можете продолжить общение.", reply_markup=chat_menu())
        
    elif action == "decline":
        bot.answer_callback_query(call.id, "Вы отказали.")
        bot.edit_message_text("❌ Вы отказались возвращать диалог.", chat_id=call.message.chat.id, message_id=call.message.message_id)
        send(initiator_id, "❌ Собеседник отказался возвращать диалог.")

# ============================================================
# MESSAGE HANDLER
# ============================================================

@bot.message_handler(content_types=["text", "photo", "voice", "video", "sticker", "document"])
def messages(message):
    global pending_broadcast
    uid = message.chat.id
    if is_banned(uid): return

    if states.get(uid) == "waiting_custom_donate":
        try:
            amount = int(message.text.strip())
            if amount < 1: raise ValueError
            if amount > 100000:
                bot.send_message(uid, "❌ Слишком большая сумма. Максимум 100 000 ⭐."); return
            states.pop(uid, None)
            send_donate_invoice(uid, amount)
        except ValueError: bot.send_message(uid, "❌ Пожалуйста, введите целое число (например: 150).")
        return

    if is_admin(uid) and states.get(uid) in ("admin_broadcast", "admin_find_user"):
        if message.content_type != "text":
            send(uid, "Пожалуйста, отправь текстовое сообщение."); return
        mode = states.get(uid)
        if mode == "admin_broadcast":
            text = message.text.strip()
            if not text:
                send(uid, "Текст рассылки не может быть пустым."); return
            pending_broadcast[uid] = text[:3900]
            states.pop(uid, None)
            kb = types.InlineKeyboardMarkup()
            kb.add(types.InlineKeyboardButton("✅ Подтвердить рассылку", callback_data="admin:broadcast_confirm"), types.InlineKeyboardButton("❌ Отменить", callback_data="admin:broadcast_cancel"))
            send(uid, "📢 ПРЕДПРОСМОТР РАССЫЛКИ\n\n" + pending_broadcast[uid] + "\n\nОтправить это сообщение всем незаблокированным пользователям?", reply_markup=kb); return
        if mode == "admin_find_user":
            states.pop(uid, None)
            try: target_id = int(message.text.strip())
            except ValueError:
                send(uid, "❌ ID должен состоять из цифр."); return
            admin_show_user(uid, target_id); return

    if message.content_type == "text":
        text = message.text or ""
        if text.startswith("/"): return
        if registration(message): return
        
        if states.get(uid) == "report":
            target = chats.get(uid)
            if target is None:
                states.pop(uid, None); send(uid, "Диалог уже завершён."); return
            con = connect()
            cur = con.execute("INSERT INTO reports(sender, target, reason, created, status) VALUES (?, ?, ?, ?, 'open')", (uid, target, text[:1000], int(time.time())))
            report_id = cur.lastrowid
            con.commit(); con.close()
            states.pop(uid, None)
            for a_id in ADMIN_IDS: send(a_id, f"🚨 НОВАЯ ЖАЛОБА #{report_id}\nОт: {uid}\nНа: {target}\nПричина: {text[:1000]}")
            end_chat(uid); send(uid, "Жалоба отправлена. Диалог завершён.", reply_markup=main_menu(uid)); return

        menu_buttons = ["🔍 Найти собеседника", "⏭ Следующий", "🛑 Остановить", "👤 Моя анкета", "📸 Моё фото", "🚨 Жалоба", "👁 Узнать пол/возраст", "💎 Поддержать проект", "👑 VIP-подписка", "🔄 Вернуть собеседника", "⚙️ Настройки VIP"]
        if text in menu_buttons: states.pop(uid, None)

        if text == "⚙️ Настройки VIP":
            if not is_vip(uid):
                send(uid, "❌ Эта функция доступна только с VIP-подпиской."); return
            user = get_user(uid)
            status = "скрыта" if user[9] == 1 else "показана"
            kb = types.InlineKeyboardMarkup()
            btn_text = "👁 Показать корону" if user[9] == 1 else "🙈 Скрыть корону"
            kb.add(types.InlineKeyboardButton(btn_text, callback_data=f"toggle_crown_{uid}"))
            send(uid, f"⚙️ *Настройки VIP*\n\nВаша корона сейчас: *{status}*.\n\nДругие пользователи {'не увидят' if user[9] == 1 else 'увидят'} значок 👑 рядом с вашим именем.", parse_mode="Markdown", reply_markup=kb)
            return

        if text == "🔄 Вернуть собеседника":
            if not is_vip(uid):
                send(uid, "❌ Эта функция доступна только с VIP-подпиской."); return
            if uid in chats:
                send(uid, "❌ Сначала завершите текущий диалог."); return
            
            user = get_user(uid)
            last_partner = user[8]
            
            if last_partner == 0 or not get_user(last_partner):
                send(uid, "❌ У вас нет недавних собеседников для возврата."); return
            if last_partner in chats:
                send(uid, "❌ Ваш прошлый собеседник сейчас общается с кем-то другим."); return
                
            kb = types.InlineKeyboardMarkup()
            kb.add(
                types.InlineKeyboardButton("✅ Вернуть", callback_data=f"restore_accept_{uid}"),
                types.InlineKeyboardButton("❌ Отказать", callback_data=f"restore_decline_{uid}")
            )
            send(last_partner, "🔄 *Ваш прошлый собеседник хочет вернуть диалог.*", parse_mode="Markdown", reply_markup=kb)
            send(uid, "⏳ Запрос отправлен. Ожидайте ответа собеседника...")
            return

        if text == "👑 VIP-подписка":
            bot.send_message(uid, "👑 *VIP-подписка*\n\nОткрывает доступ к поиску собеседника по полу и возрасту, функцию возврата и настройки короны.\n\nВыберите тариф:", parse_mode="Markdown", reply_markup=get_vip_keyboard()); return
        if text == "💎 Поддержать проект":
            bot.send_message(uid, "💎 *Поддержка проекта*\n\nВыберите сумму или введите свою:", parse_mode="Markdown", reply_markup=get_donate_keyboard()); return
        if text == "👁 Узнать пол/возраст":
            partner = chats.get(uid)
            if not partner:
                send(uid, "Ты не в диалоге. Сначала найди собеседника."); return
            prices = [types.LabeledPrice(label="Анкета собеседника", amount=PRICE_STARS)]
            try:
                bot.send_invoice(chat_id=uid, title="Информация о собеседнике", description="Узнать имя, пол и возраст твоего текущего собеседника.",
                    invoice_payload=f"reveal_{uid}_{partner}", provider_token="", currency="XTR", prices=prices, start_parameter="reveal-info")
            except Exception:
                logging.exception("Payment error")
                send(uid, "❌ Не удалось выставить счет. Попробуй позже.")
            return
        if text == "🔍 Найти собеседника": find_partner(uid); return
        if text == "⏭ Следующий":
            remove_from_waiting(uid); end_chat(uid); search_filters.pop(uid, None); find_partner(uid); return
        if text == "🛑 Остановить":
            remove_from_waiting(uid); end_chat(uid); search_filters.pop(uid, None)
            bot.send_message(uid, "Диалог остановлен.", reply_markup=main_menu(uid)); return
        if text == "👤 Моя анкета": show_profile(uid); return
        if text == "📸 Моё фото":
            if not get_user(uid):
                send(uid, "Сначала зарегистрируйся через /start."); return
            states[uid] = "photo"; send(uid, "Отправь фотографию для своей анкеты."); return
        if text == "🚨 Жалоба":
            if uid not in chats:
                send(uid, "У тебя нет активного собеседника."); return
            states[uid] = "report"; send(uid, "Напиши причину жалобы."); return

    if states.get(uid) == "photo":
        if message.content_type != "photo":
            send(uid, "Пожалуйста, отправь именно фотографию."); return
        photo_id = message.photo[-1].file_id
        con = connect()
        con.execute("UPDATE users SET photo=? WHERE uid=?", (photo_id, uid))
        con.commit(); con.close()
        states.pop(uid, None); send(uid, "📸 Фотография сохранена!"); return

    if not get_user(uid):
        if message.content_type == "text": send(uid, "Для начала регистрации отправь /start.")
        return

    partner = chats.get(uid)
    if partner:
        try: bot.copy_message(chat_id=partner, from_chat_id=uid, message_id=message.message_id)
        except Exception: send(uid, "Не удалось отправить сообщение.")

# ============================================================
# FLASK WEBHOOK (ДЛЯ RENDER)
# ============================================================

@app.route('/' + TOKEN, methods=['POST'])
def getMessage():
    json_string = request.get_data().decode('utf-8')
    update = telebot.types.Update.de_json(json_string)
    bot.process_new_updates([update])
    return "!", 200

@app.route("/")
def webhook():
    # Render автоматически выдает переменную RENDER_EXTERNAL_URL (ваш адрес сайта)
    render_url = os.environ.get('RENDER_EXTERNAL_URL')
    if render_url:
        bot.remove_webhook()
        bot.set_webhook(url=f"{render_url}/{TOKEN}")
        return "Webhook установлен!", 200
    return "Сервер работает локально. Для установки вебхука нужен RENDER_EXTERNAL_URL.", 200

# Для локального запуска (на Render используется gunicorn)
if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get('PORT', 5000)))
