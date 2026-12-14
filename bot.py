import asyncio
import csv
import os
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

dp = Dispatcher()


class Lead(StatesGroup): 
	name = State()
	phone = State()
	task = State()


@dp.message(CommandStart())
async def start(message: Message, state: FSMContext):
	await state.clear()
	await state.set_state(Lead.name)
	await message.answer(
		"Здравствуйте! Оставьте заявку, и мы свяжемся с вами.\n"
		"Отправляя данные, вы соглашаетесь на их обработку.\n\n"
		"Как вас зовут?",
		reply_markup=ReplyKeyboardRemove(),
	)


@dp.message(Command("id"))
async def my_id(message: Message):
	await message.answer(f"Ваш ID: {message.from_user.id}")


@dp.message(Lead.name, F.text)
async def get_name(message: Message, state: FSMContext):
	await state.update_data(name=message.text)
	await state.set_state(Lead.phone)
	keyboard = ReplyKeyboardMarkup(
		keyboard=[[KeyboardButton(text="Отправить номер", request_contact=True)]],
		resize_keyboard=True,
	)
	await message.answer("Ваш телефон? Нажмите кнопку или напишите номер.",
						 reply_markup=keyboard)


@dp.message(Lead.phone, F.contact | F.text)
async def get_phone(message: Message, state: FSMContext):
	phone = message.contact.phone_number if message.contact else message.text
	await state.update_data(phone=phone)
	await state.set_state(Lead.task)
	await message.answer("Коротко опишите, что вам нужно.",
						 reply_markup=ReplyKeyboardRemove())


@dp.message(Lead.task, F.text)
async def get_task(message: Message, state: FSMContext, bot: Bot):
	data = await state.get_data()
	username = message.from_user.username or ""

	# 1. сохраняем заявку в таблицу leads.csv
	with open("leads.csv", "a", newline="", encoding="utf-8") as f:
		csv.writer(f).writerow(
			[datetime.now().isoformat(timespec="seconds"),
			 data["name"], data["phone"], message.text, username]
		)

	await state.clear()
	await message.answer("Спасибо! Заявка принята.")

	# 2. присылаем заявку вам
	if ADMIN_ID:
		await bot.send_message(
			int(ADMIN_ID),
			f"Новая заявка\nИмя: {data['name']}\nТелефон: {data['phone']}\n"
			f"Задача: {message.text[:3000]}\nTelegram: @{username or 'нет'}",
		)


@dp.message()
async def fallback(message: Message):
	await message.answer("Чтобы оставить заявку или начать заново, нажмите /start")


async def main():
	await dp.start_polling(Bot(TOKEN))


if __name__ == "__main__":
	asyncio.run(main())
