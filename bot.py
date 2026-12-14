import asyncio
import logging
import os
import re
import sqlite3
from datetime import datetime

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)
from dotenv import load_dotenv

load_dotenv()
TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = os.getenv("ADMIN_ID")
DB_PATH = "leads.db"

SERVICES = ["Купить товар", "Снять квартиру", "Консультация", "Другое"]

BACK = "⬅️ Назад"
CANCEL = "❌ Отмена"
CONFIRM = "✅ Всё верно"

dp = Dispatcher()


class Lead(StatesGroup):
    name = State()
    phone = State()
    service = State()
    task = State()
    confirm = State()


def init_db(db_path: str = DB_PATH) -> None:
    """Создаёт файл базы и таблицу заявок, если их ещё нет."""
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS leads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                username TEXT,
                name TEXT,
                phone TEXT,
                service TEXT,
                task TEXT
            )
            """
        )


def save_lead(
    created_at: str,
    user_id: int,
    username: str,
    name: str,
    phone: str,
    service: str,
    task: str,
    db_path: str = DB_PATH,
) -> None:
    """Сохраняет заявку в таблицу leads."""
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO leads (created_at, user_id, username, name, phone, service, task)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (created_at, user_id, username, name, phone, service, task),
        )


def keyboard(*rows, back: bool = True) -> ReplyKeyboardMarkup:
    """Собирает клавиатуру и добавляет снизу «Назад» и «Отмена»."""
    buttons = [list(row) for row in rows]
    bottom = [KeyboardButton(text=BACK)] if back else []
    bottom.append(KeyboardButton(text=CANCEL))
    buttons.append(bottom)
    return ReplyKeyboardMarkup(keyboard=buttons, resize_keyboard=True)


def normalize_phone(text: str) -> str | None:
    """Возвращает номер в виде +7XXXXXXXXXX или None, если он неправильный."""
    if not re.fullmatch(r"\+?[\d\s()\-]+", text.strip()):
        return None
    digits = re.sub(r"\D", "", text)
    if len(digits) == 11 and digits[0] in "78":
        return "+7" + digits[1:]
    if len(digits) == 10 and not text.strip().startswith("+"):
        return "+7" + digits
    return None


async def ask_name(message: Message, state: FSMContext) -> None:
    await state.set_state(Lead.name)
    await message.answer("Как вас зовут?", reply_markup=keyboard(back=False))


async def ask_phone(message: Message, state: FSMContext) -> None:
    await state.set_state(Lead.phone)
    contact = KeyboardButton(text="📱 Отправить номер", request_contact=True)
    await message.answer(
        "Ваш телефон? Нажмите кнопку или напишите номер.",
        reply_markup=keyboard([contact]),
    )


async def ask_service(message: Message, state: FSMContext) -> None:
    await state.set_state(Lead.service)
    rows = [[KeyboardButton(text=s)] for s in SERVICES]
    await message.answer("Выберите услугу:", reply_markup=keyboard(*rows))


async def ask_task(message: Message, state: FSMContext) -> None:
    await state.set_state(Lead.task)
    await message.answer(
        "Коротко опишите, что вам нужно.",
        reply_markup=keyboard(),
    )


async def ask_confirm(message: Message, state: FSMContext) -> None:
    await state.set_state(Lead.confirm)
    data = await state.get_data()
    await message.answer(
        f"Проверьте заявку:\n\nИмя: {data.get('name', '')}\n"
        f"Телефон: {data.get('phone', '')}\n"
        f"Услуга: {data.get('service', '')}\n"
        f"Задача: {data.get('task', '')}",
        reply_markup=keyboard([KeyboardButton(text=CONFIRM)]),
    )


@dp.message(CommandStart())
async def start(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(
        "Здравствуйте! Оставьте заявку, и мы свяжемся с вами.\n"
        "Отправляя данные, вы соглашаетесь на их обработку."
    )
    await ask_name(message, state)


@dp.message(Command("id"))
async def my_id(message: Message) -> None:
    await message.answer(f"ID этого чата: {message.chat.id}")


@dp.message(Command("cancel"))
@dp.message(F.text == CANCEL)
async def cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(
        "Заявка отменена. Чтобы начать заново, нажмите /start",
        reply_markup=ReplyKeyboardRemove(),
    )


@dp.message(F.text == BACK)
async def back(message: Message, state: FSMContext) -> None:
    previous = {
        Lead.phone.state: ask_name,
        Lead.service.state: ask_phone,
        Lead.task.state: ask_service,
        Lead.confirm.state: ask_task,
    }
    step = previous.get(await state.get_state())
    if step:
        await step(message, state)
    else:
        await message.answer("Нажмите /start, чтобы оставить заявку.")


@dp.message(Lead.name, F.text)
async def get_name(message: Message, state: FSMContext) -> None:
    await state.update_data(name=message.text[:100])
    await ask_phone(message, state)


@dp.message(Lead.phone, F.contact | F.text)
async def get_phone(message: Message, state: FSMContext) -> None:
    raw = message.contact.phone_number if message.contact else message.text
    phone = normalize_phone(raw)
    if not phone:
        await message.answer(
            "Не получилось распознать номер. Напишите его так: +7 900 123-45-67"
        )
        return
    await state.update_data(phone=phone)
    await ask_service(message, state)


@dp.message(Lead.service, F.text)
async def get_service(message: Message, state: FSMContext) -> None:
    if message.text not in SERVICES:
        await message.answer("Выберите услугу кнопкой ниже.")
        return
    await state.update_data(service=message.text)
    await ask_task(message, state)


@dp.message(Lead.task, F.text)
async def get_task(message: Message, state: FSMContext) -> None:
    await state.update_data(task=message.text[:1000])
    await ask_confirm(message, state)


	await message.answer("Спасибо! Заявка принята.",
						 reply_markup=ReplyKeyboardRemove())
@dp.message(Lead.confirm, F.text == CONFIRM)
async def send_lead(message: Message, state: FSMContext, bot: Bot) -> None:
    data = await state.get_data()
    await state.clear()
    username = message.from_user.username or ""

	if ADMIN_ID:
		await bot.send_message(
			int(ADMIN_ID),
			f"Новая заявка\nИмя: {data['name']}\nТелефон: {data['phone']}\n"
			f"Услуга: {data['service']}\nЗадача: {data['task']}\n"
			f"Telegram: @{username or 'нет'}",
		)
    name = data.get("name", "")
    phone = data.get("phone", "")
    service = data.get("service", "")
    task = data.get("task", "")

    save_lead(
        created_at=datetime.now().isoformat(timespec="seconds"),
        user_id=message.from_user.id,
        username=username,
        name=name,
        phone=phone,
        service=service,
        task=task,
    )

    await message.answer(
        "Спасибо! Заявка принята.",
        reply_markup=ReplyKeyboardRemove(),
    )

    if ADMIN_ID:
        await bot.send_message(
            int(ADMIN_ID),
            f"Новая заявка\nИмя: {name}\nТелефон: {phone}\n"
            f"Услуга: {service}\nЗадача: {task}\n"
            f"Telegram: @{username or 'нет'}",
        )


@dp.message()
async def fallback(message: Message, state: FSMContext):
	if await state.get_state():
		await message.answer("Ответьте на вопрос текстом или нажмите кнопку.")
	else:
		await message.answer("Чтобы оставить заявку, нажмите /start")
async def fallback(message: Message, state: FSMContext) -> None:
    if await state.get_state():
        await message.answer("Ответьте на вопрос текстом или нажмите кнопку.")
    else:
        await message.answer("Чтобы оставить заявку, нажмите /start")


async def main():
	logging.basicConfig(level=logging.INFO)
	await dp.start_polling(Bot(TOKEN))
async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    if not TOKEN:
        raise ValueError("Не задан BOT_TOKEN в окружении или .env")
    init_db()
    bot = Bot(token=TOKEN)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())