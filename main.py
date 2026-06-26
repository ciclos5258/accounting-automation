import asyncio
import sqlite3
import os
from datetime import datetime, date
from contextlib import closing

from aiogram import Bot, Dispatcher
from aiogram.filters import Command
from aiogram.types import Message
from aiogram.enums import ParseMode
from aiogram.client.default import DefaultBotProperties
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from dotenv import load_dotenv

load_dotenv()

# ------------------ НАСТРОЙКИ ------------------
BOT_TOKEN = os.getenv("API_KEY")
if not BOT_TOKEN:
    raise ValueError("Токен не найден. Проверьте файл .env и переменную API_KEY")

# ------------------ РАБОТА С БАЗОЙ ДАННЫХ ------------------
DB_NAME = 'payments.db'

def init_db():
    with closing(sqlite3.connect(DB_NAME)) as conn:
        cursor = conn.cursor()
        # Добавляем колонку status, если её ещё нет
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                last_paid_date TEXT,
                status TEXT DEFAULT 'active'
            )
        ''')
        # Для старых баз, где нет колонки status, добавим её
        try:
            cursor.execute("ALTER TABLE users ADD COLUMN status TEXT DEFAULT 'active'")
        except sqlite3.OperationalError:
            pass  # колонка уже существует

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT
            )
        ''')
        conn.commit()

def get_admin_id():
    with closing(sqlite3.connect(DB_NAME)) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT value FROM settings WHERE key = 'admin_id'")
        row = cursor.fetchone()
        return int(row[0]) if row else None

def set_admin_id(admin_id: int):
    with closing(sqlite3.connect(DB_NAME)) as conn:
        cursor = conn.cursor()
        cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
                       ('admin_id', str(admin_id)))
        conn.commit()

def get_users():
    """Возвращает всех пользователей (включая выключенных)"""
    with closing(sqlite3.connect(DB_NAME)) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT id, name, last_paid_date, status FROM users")
        return cursor.fetchall()

def get_active_users():
    """Возвращает только активных пользователей"""
    with closing(sqlite3.connect(DB_NAME)) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT id, name, last_paid_date FROM users WHERE status = 'active'")
        return cursor.fetchall()

def add_user(name: str) -> int:
    with closing(sqlite3.connect(DB_NAME)) as conn:
        cursor = conn.cursor()
        cursor.execute("INSERT INTO users (name, last_paid_date, status) VALUES (?, ?, ?)",
                       (name, None, 'active'))
        conn.commit()
        return cursor.lastrowid

def delete_user(user_id: int) -> bool:
    with closing(sqlite3.connect(DB_NAME)) as conn:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM users WHERE id = ?", (user_id,))
        conn.commit()
        return cursor.rowcount > 0

def mark_paid(user_id: int):
    today_str = date.today().isoformat()
    with closing(sqlite3.connect(DB_NAME)) as conn:
        cursor = conn.cursor()
        cursor.execute("UPDATE users SET last_paid_date = ? WHERE id = ?",
                       (today_str, user_id))
        conn.commit()

def mark_unpaid(user_id: int):
    with closing(sqlite3.connect(DB_NAME)) as conn:
        cursor = conn.cursor()
        cursor.execute("UPDATE users SET last_paid_date = NULL WHERE id = ?",
                       (user_id,))
        conn.commit()

def set_user_status(user_id: int, status: str):
    """status: 'active' или 'disabled'"""
    with closing(sqlite3.connect(DB_NAME)) as conn:
        cursor = conn.cursor()
        cursor.execute("UPDATE users SET status = ? WHERE id = ?", (status, user_id))
        conn.commit()

def is_user_active(user_id: int) -> bool:
    with closing(sqlite3.connect(DB_NAME)) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT status FROM users WHERE id = ?", (user_id,))
        row = cursor.fetchone()
        return row and row[0] == 'active'

# ---------- НОВАЯ ЛОГИКА: дедлайн 8-го числа ----------
def payment_deadline():
    today = date.today()
    return date(today.year, today.month, 8)

def is_paid_for_current_month(last_paid_str):
    if not last_paid_str:
        return False
    last_paid = datetime.fromisoformat(last_paid_str).date()
    return last_paid >= payment_deadline()

def get_debtors():
    """Возвращает только активных должников"""
    users = get_active_users()  # только активные
    debtors = []
    for uid, name, last_paid in users:
        if not is_paid_for_current_month(last_paid):
            debtors.append((uid, name))
    return debtors

def was_monthly_notification_sent_this_month() -> bool:
    current_month = date.today().strftime('%Y-%m')
    with closing(sqlite3.connect(DB_NAME)) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT value FROM settings WHERE key = 'last_month_notif'")
        row = cursor.fetchone()
        return row and row[0] == current_month

def set_monthly_notification_sent():
    current_month = date.today().strftime('%Y-%m')
    with closing(sqlite3.connect(DB_NAME)) as conn:
        cursor = conn.cursor()
        cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
                       ('last_month_notif', current_month))
        conn.commit()

# ------------------ ФУНКЦИИ УВЕДОМЛЕНИЙ ------------------
async def send_monthly_reminder(bot: Bot):
    admin = get_admin_id()
    if not admin:
        return
    if was_monthly_notification_sent_this_month():
        return

    debtors = get_debtors()
    if debtors:
        users_list = "\n".join(f"{uid}. {name}" for uid, name in debtors)
        text = (f"🔔 Время требовать оплату до 8-го числа текущего месяца ({date.today().strftime('%B %Y')})!\n"
                f"Список активных пользователей, которые ещё не оплатили:\n{users_list}\n\n"
                f"После оплаты используйте /pay <id>")
    else:
        text = (f"🔔 Время требовать оплату за {date.today().strftime('%B %Y')}, "
                f"но все активные пользователи уже оплатили. Отличная работа!")

    await bot.send_message(chat_id=admin, text=text)
    set_monthly_notification_sent()

async def send_daily_debtor_reminder(bot: Bot):
    admin = get_admin_id()
    if not admin:
        return
    today = date.today()
    if today.day <= 8:
        return
    debtors = get_debtors()
    if not debtors:
        return
    users_list = "\n".join(f"{uid}. {name}" for uid, name in debtors)
    text = (f"❗ Напоминание: следующие активные пользователи до сих пор не оплатили (срок до 8-го числа):\n"
            f"{users_list}\n\n"
            f"После оплаты используйте /pay <id>")
    await bot.send_message(chat_id=admin, text=text)

# ------------------ КОМАНДЫ БОТА ------------------
async def is_admin(message: Message) -> bool:
    admin = get_admin_id()
    user_id = message.from_user.id
    if admin is None:
        set_admin_id(user_id)
        return True
    return user_id == admin

async def cmd_start(message: Message):
    if not await is_admin(message):
        await message.answer("У вас нет прав на использование этого бота.")
        return
    text = (
        "🤖 Бот для учёта оплат сервиса.\n\n"
        "Команды:\n"
        "/adduser (имя) – добавить пользователя (активен по умолчанию)\n"
        "/removeuser (id) – удалить пользователя\n"
        "/disable (id) – выключить пользователя (не будет в уведомлениях)\n"
        "/enable (id) – включить пользователя обратно\n"
        "/listusers – показать всех пользователей со статусом и оплатой\n"
        "/pay (id) – отметить оплату за текущий месяц\n"
        "/unpay (id) – сбросить отметку оплаты (если ошиблись)\n"
        "/help – эта справка\n\n"
        "Каждый месяц 8-го числа приходит уведомление о начале сбора оплаты.\n"
        "Если после 8-го числа остаются неплательщики – каждый день будет напоминание.\n"
        "Выключенные пользователи не участвуют в напоминаниях."
    )
    await message.answer(text)

async def cmd_help(message: Message):
    await cmd_start(message)

async def cmd_adduser(message: Message):
    if not await is_admin(message):
        return
    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        await message.answer("Укажите имя пользователя: /adduser Иван")
        return
    name = args[1]
    user_id = add_user(name)
    await message.answer(f"✅ Пользователь «{name}» добавлен с ID {user_id} (активен).")

async def cmd_removeuser(message: Message):
    if not await is_admin(message):
        return
    args = message.text.split()
    if len(args) != 2 or not args[1].isdigit():
        await message.answer("Укажите ID пользователя: /removeuser 3")
        return
    uid = int(args[1])
    if delete_user(uid):
        await message.answer(f"✅ Пользователь с ID {uid} удалён.")
    else:
        await message.answer(f"❌ Пользователь с ID {uid} не найден.")

async def cmd_listusers(message: Message):
    if not await is_admin(message):
        return
    users = get_users()  # всех, включая выключенных
    if not users:
        await message.answer("Список пользователей пуст.")
        return
    lines = []
    for uid, name, last_paid, status in users:
        # Статус текстом
        status_icon = "🟢 активен" if status == 'active' else "🔴 выключен"
        # Оплата
        if is_paid_for_current_month(last_paid):
            paid_status = "✅ оплатил(а)"
        else:
            paid_status = "❌ ещё не оплатил(а)"
        lines.append(f"{uid}. {name} – {paid_status}, {status_icon}")
    await message.answer("\n".join(lines))

async def cmd_pay(message: Message):
    if not await is_admin(message):
        return
    args = message.text.split()
    if len(args) != 2 or not args[1].isdigit():
        await message.answer("Укажите ID пользователя: /pay 5")
        return
    uid = int(args[1])
    users = get_users()
    if not any(u[0] == uid for u in users):
        await message.answer(f"❌ Пользователь с ID {uid} не найден.")
        return
    mark_paid(uid)
    await message.answer(f"✅ Оплата для пользователя ID {uid} отмечена. Он вычеркнут из списка должников (если активен).")

async def cmd_unpay(message: Message):
    if not await is_admin(message):
        return
    args = message.text.split()
    if len(args) != 2 or not args[1].isdigit():
        await message.answer("Укажите ID пользователя: /unpay 5")
        return
    uid = int(args[1])
    mark_unpaid(uid)
    await message.answer(f"🔄 Отметка оплаты для ID {uid} сброшена.")

async def cmd_disable(message: Message):
    """Выключить пользователя (не будет в уведомлениях)"""
    if not await is_admin(message):
        return
    args = message.text.split()
    if len(args) != 2 or not args[1].isdigit():
        await message.answer("Укажите ID пользователя: /disable 5")
        return
    uid = int(args[1])
    if not any(u[0] == uid for u in get_users()):
        await message.answer(f"❌ Пользователь с ID {uid} не найден.")
        return
    set_user_status(uid, 'disabled')
    await message.answer(f"🔕 Пользователь ID {uid} выключен. Он не будет получать уведомления о долгах.")

async def cmd_enable(message: Message):
    """Включить пользователя"""
    if not await is_admin(message):
        return
    args = message.text.split()
    if len(args) != 2 or not args[1].isdigit():
        await message.answer("Укажите ID пользователя: /enable 5")
        return
    uid = int(args[1])
    if not any(u[0] == uid for u in get_users()):
        await message.answer(f"❌ Пользователь с ID {uid} не найден.")
        return
    set_user_status(uid, 'active')
    await message.answer(f"🔊 Пользователь ID {uid} включён. Теперь он участвует в напоминаниях (если не оплатил).")

# ------------------ ЗАПУСК ------------------
async def main():
    init_db()
    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()

    dp.message.register(cmd_start, Command("start"))
    dp.message.register(cmd_help, Command("help"))
    dp.message.register(cmd_adduser, Command("adduser"))
    dp.message.register(cmd_removeuser, Command("removeuser"))
    dp.message.register(cmd_listusers, Command("listusers"))
    dp.message.register(cmd_pay, Command("pay"))
    dp.message.register(cmd_unpay, Command("unpay"))
    dp.message.register(cmd_disable, Command("disable"))
    dp.message.register(cmd_enable, Command("enable"))

    scheduler = AsyncIOScheduler(timezone="UTC")
    scheduler.add_job(send_monthly_reminder, CronTrigger(day=8, hour=10, minute=0), args=(bot,))
    scheduler.add_job(send_daily_debtor_reminder, CronTrigger(hour=10, minute=30), args=(bot,))
    scheduler.start()

    await dp.start_polling(bot)

if __name__ == '__main__':
    asyncio.run(main())