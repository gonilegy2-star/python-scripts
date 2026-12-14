import asyncio
import csv
import logging
import os
import re
from datetime import datetime

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (KeyboardButton, Message, ReplyKeyboardMarkup,
						   ReplyKeyboardRemove)
from dotenv import load_dotenv

load_dotenv()
TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = os.getenv("ADMIN_ID")

# Здесь меняйте список услуг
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


def keyboard(*rows, back=True):
	"""Собирает клавиатуру и добавляет снизу «Назад» и «Отмена»."""
	buttons = [list(row) for row in rows]
	bottom = [KeyboardButton(text=BACK)] if back else []
	bottom.append(KeyboardButton(text=CANCEL))
	buttons.append(bottom)
	return ReplyKeyboardMarkup(keyboard=buttons, resize_keyboard=True)


def normalize_phone(text):
	"""Возвращает номер в виде +7XXXXXXXXXX или None, если он неправильный."""
	if not re.fullmatch(r"\+?[\d\s()\-]+", text.strip()):
		return None
	digits = re.sub(r"\D", "", text)
	if len(digits) == 11 and digits[0] in "78":
		return "+7" + digits[1:]
	if len(digits) == 10 and not text.strip().startswith("+"):
		return "+7" + digits
	return None


# --- вопросы анкеты ---

async def ask_name(message: Message, state: FSMContext):
	await state.set_state(Lead.name)
	await message.answer("Как вас зовут?", reply_markup=keyboard(back=False))


async def ask_phone(message: Message, state: FSMContext):
	await state.set_state(Lead.phone)
	contact = KeyboardButton(text="📱 Отправить номер", request_contact=True)
	await message.answer("Ваш телефон? Нажмите кнопку или напишите номер.",
						 reply_markup=keyboard([contact]))


async def ask_service(message: Message, state: FSMContext):
	await state.set_state(Lead.service)
	rows = [[KeyboardButton(text=s)] for s in SERVICES]
	await message.answer("Выберите услугу:", reply_markup=keyboard(*rows))


async def ask_task(message: Message, state: FSMContext):
	await state.set_state(Lead.task)
	await message.answer("Коротко опишите, что вам нужно.",
						 reply_markup=keyboard())


async def ask_confirm(message: Message, state: FSMContext):
	await state.set_state(Lead.confirm)
	data = await state.get_data()
	await message.answer(
		f"Проверьте заявку:\n\nИмя: {data['name']}\nТелефон: {data['phone']}\n"
		f"Услуга: {data['service']}\nЗадача: {data['task']}",
		reply_markup=keyboard([KeyboardButton(text=CONFIRM)]),
	)


# --- команды и кнопки (должны стоять выше обработчиков шагов) ---

@dp.message(CommandStart())
async def start(message: Message, state: FSMContext):
	await state.clear()
	await message.answer(
		"Здравствуйте! Оставьте заявку, и мы свяжемся с вами.\n"
		"Отправляя данные, вы соглашаетесь на их обработку."
	)
	await ask_name(message, state)


@dp.message(Command("id"))
async def my_id(message: Message):
	await message.answer(f"ID этого чата: {message.chat.id}")


@dp.message(Command("cancel"))
@dp.message(F.text == CANCEL)
async def cancel(message: Message, state: FSMContext):
	await state.clear()
	await message.answer("Заявка отменена. Чтобы начать заново, нажмите /start",
						 reply_markup=ReplyKeyboardRemove())


@dp.message(F.text == BACK)
async def back(message: Message, state: FSMContext):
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


# --- шаги анкеты ---

@dp.message(Lead.name, F.text)
async def get_name(message: Message, state: FSMContext):
	await state.update_data(name=message.text[:100])
	await ask_phone(message, state)


@dp.message(Lead.phone, F.contact | F.text)
async def get_phone(message: Message, state: FSMContext):
	raw = message.contact.phone_number if message.contact else message.text
	phone = normalize_phone(raw)
	if not phone:
		await message.answer("Не получилось распознать номер. Напишите его так: "
							 "+7 900 123-45-67")
		return
	await state.update_data(phone=phone)
	await ask_service(message, state)


@dp.message(Lead.service, F.text)
async def get_service(message: Message, state: FSMContext):
	if message.text not in SERVICES:
		await message.answer("Выберите услугу кнопкой ниже.")
		return
	await state.update_data(service=message.text)
	await ask_task(message, state)


@dp.message(Lead.task, F.text)
async def get_task(message: Message, state: FSMContext):
	await state.update_data(task=message.text[:1000])
	await ask_confirm(message, state)


@dp.message(Lead.confirm, F.text == CONFIRM)
async def send_lead(message: Message, state: FSMContext, bot: Bot):
	data = await state.get_data()
	await state.clear()
	username = message.from_user.username or ""

	with open("leads.csv", "a", newline="", encoding="utf-8") as f:
		csv.writer(f).writerow(
			[datetime.now().isoformat(timespec="seconds"), data["name"],
			 data["phone"], data["task"], username, data["service"]]
		)

	await message.answer("Спасибо! Заявка принята.",
						 reply_markup=ReplyKeyboardRemove())

	if ADMIN_ID:
		await bot.send_message(
			int(ADMIN_ID),
			f"Новая заявка\nИмя: {data['name']}\nТелефон: {data['phone']}\n"
			f"Услуга: {data['service']}\nЗадача: {data['task']}\n"
			f"Telegram: @{username or 'нет'}",
		)


@dp.message()
async def fallback(message: Message, state: FSMContext):
	if await state.get_state():
		await message.answer("Ответьте на вопрос текстом или нажмите кнопку.")
	else:
		await message.answer("Чтобы оставить заявку, нажмите /start")


async def main():
	logging.basicConfig(level=logging.INFO)
	await dp.start_polling(Bot(TOKEN))


if __name__ == "__main__":
	asyncio.run(main())
