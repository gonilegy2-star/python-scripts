import asyncio
import logging
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime

from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)
from dotenv import load_dotenv

# ---------------------------------------------------------------- настройки
load_dotenv()
TOKEN = os.getenv("BOT_TOKEN")
# ID группы, куда приходят заявки (отрицательное число, см. команду /id)
LEADS_CHAT_ID = int(os.getenv("LEADS_CHAT_ID") or 0)
DB_PATH = "leads.db"

# --- всё, что относится к бизнесу, меняется здесь ---
PRODUCTS = ["М500 (ЦЕМ I 42,5Н)", "М400 (ЦЕМ II 32,5Н)"]  # замените на свой ассортимент
BAG_KG = 50                                   # вес одного мешка, кг
MIN_BAGS, MAX_BAGS = 10, 1000                 # допустимый объём заказа
QTY_PRESETS = [10, 20, 50, 100, 200, 500, 1000]
SAMPLE_INFO = "пробник цемента (небольшой образец)"
SAMPLE_LIMIT = 1                              # сколько пробников на одного клиента

FAQ = [
    ("Какой минимальный заказ?",
     f"Минимальный заказ — {MIN_BAGS} мешков, максимальный через бота — {MAX_BAGS} мешков "
     f"(мешок {BAG_KG} кг). Больше? Укажите это менеджеру при звонке."),
    ("Можно сначала получить пробник?",
     "Да. Нажмите «🎁 Заказать пробник» — оформим заявку, и менеджер договорится "
     f"о получении. Лимит: {SAMPLE_LIMIT} пробник на клиента."),
    ("Как доставляется цемент?",
     "Доступны доставка по адресу и самовывоз. Стоимость и сроки доставки "
     "менеджер рассчитает после заявки."),
    ("Как оплатить?",
     "Способы оплаты и цену менеджер согласует с вами по телефону после заявки."),
    ("Как хранить цемент?",
     "В сухом закрытом помещении, на поддонах, вдали от влаги."),
]

BTN_ORDER = "🧱 Заказать цемент"
BTN_SAMPLE = "🎁 Заказать пробник"
BTN_FAQ = "❓ Частые вопросы"
BTN_REVIEWS = "⭐ Отзывы"

BACK = "⬅️ Назад"
CANCEL = "❌ Отмена"
CONFIRM = "✅ Всё верно"
DELIVERY = "🚚 Доставка"
PICKUP = "🏭 Самовывоз"

KIND_TITLE = {"order": "🧱 Заказ цемента", "sample": "🎁 Пробник"}

dp = Dispatcher()


class Lead(StatesGroup):
    name = State()
    phone = State()
    product = State()
    quantity = State()
    delivery = State()
    address = State()
    confirm = State()


class Review(StatesGroup):
    rating = State()
    text = State()


@contextmanager
def connect():
    conn = sqlite3.connect(DB_PATH)
    try:
        with conn:  
            yield conn
    finally:
        conn.close()


LEAD_COLUMNS = {
    "status": "TEXT NOT NULL DEFAULT 'new'",
    "manager": "TEXT",
    "kind": "TEXT",
    "product": "TEXT",
    "quantity": "INTEGER",
    "delivery": "TEXT",
    "address": "TEXT",
}


def init_db() -> None:
    with connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS leads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                username TEXT,
                name TEXT,
                phone TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS reviews (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                name TEXT,
                rating INTEGER NOT NULL,
                text TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'new'
            )
            """
        )
        existing = {row[1] for row in conn.execute("PRAGMA table_info(leads)")}
        for column, ddl in LEAD_COLUMNS.items():
            if column not in existing:
                conn.execute(f"ALTER TABLE leads ADD COLUMN {column} {ddl}")


def save_lead(user_id, username, name, phone, kind, product, quantity,
              delivery, address) -> int:
    with connect() as conn:
        cur = conn.execute(
            """
            INSERT INTO leads (created_at, user_id, username, name, phone,
                               kind, product, quantity, delivery, address)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (datetime.now().isoformat(timespec="seconds"), user_id, username,
             name, phone, kind, product, quantity, delivery, address),
        )
        return cur.lastrowid


def get_user_id(lead_id: int):
    with connect() as conn:
        row = conn.execute("SELECT user_id FROM leads WHERE id = ?", (lead_id,)).fetchone()
    return row[0] if row else None


def change_status(lead_id: int, old: str, new: str, manager: str | None = None) -> bool:
    """Меняет статус только если он сейчас `old` — защита от двойного нажатия."""
    with connect() as conn:
        cur = conn.execute(
            "UPDATE leads SET status = ?, manager = COALESCE(?, manager) "
            "WHERE id = ? AND status = ?",
            (new, manager, lead_id, old),
        )
        return cur.rowcount == 1


def count_samples(user_id: int) -> int:
    with connect() as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM leads WHERE user_id = ? AND kind = 'sample'",
            (user_id,),
        ).fetchone()[0]


def save_review(user_id, name, rating, text) -> int:
    with connect() as conn:
        cur = conn.execute(
            "INSERT INTO reviews (created_at, user_id, name, rating, text) "
            "VALUES (?, ?, ?, ?, ?)",
            (datetime.now().isoformat(timespec="seconds"), user_id, name, rating, text),
        )
        return cur.lastrowid


def change_review_status(review_id: int, new: str) -> bool:
    with connect() as conn:
        cur = conn.execute(
            "UPDATE reviews SET status = ? WHERE id = ? AND status = 'new'",
            (new, review_id),
        )
        return cur.rowcount == 1


def get_review_user(review_id: int):
    with connect() as conn:
        row = conn.execute("SELECT user_id FROM reviews WHERE id = ?", (review_id,)).fetchone()
    return row[0] if row else None


def get_published_reviews(limit: int = 5):
    with connect() as conn:
        return conn.execute(
            "SELECT name, rating, text FROM reviews WHERE status = 'published' "
            "ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()


# ---------------------------------------------------------------- клавиатуры
def main_menu() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_ORDER)],
            [KeyboardButton(text=BTN_SAMPLE)],
            [KeyboardButton(text=BTN_FAQ), KeyboardButton(text=BTN_REVIEWS)],
        ],
        resize_keyboard=True,
    )


def keyboard(*rows, back: bool = True) -> ReplyKeyboardMarkup:
    """Собирает клавиатуру и добавляет снизу «Назад» и «Отмена»."""
    buttons = [list(row) for row in rows]
    bottom = [KeyboardButton(text=BACK)] if back else []
    bottom.append(KeyboardButton(text=CANCEL))
    buttons.append(bottom)
    return ReplyKeyboardMarkup(keyboard=buttons, resize_keyboard=True)


def lead_keyboard(lead_id: int, status: str):
    if status == "new":
        text, action = "✅ Взял в работу", "take"
    elif status == "work":
        text, action = "🏁 Закрыта", "close"
    else:
        return None
    button = InlineKeyboardButton(text=text, callback_data=f"{action}:{lead_id}")
    return InlineKeyboardMarkup(inline_keyboard=[[button]])


def review_mod_keyboard(review_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Опубликовать", callback_data=f"rev_ok:{review_id}"),
        InlineKeyboardButton(text="🗑 Отклонить", callback_data=f"rev_no:{review_id}"),
    ]])


def faq_list_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=q, callback_data=f"faq:{i}")]
        for i, (q, _) in enumerate(FAQ)
    ])


# ---------------------------------------------------------------- вспомогательное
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


def summary(data: dict) -> str:
    kind = data.get("kind", "order")
    lines = [
        f"Тип: {KIND_TITLE[kind]}",
        f"Имя: {data.get('name', '')}",
        f"Телефон: {data.get('phone', '')}",
        f"Цемент: {data.get('product', '')}",
    ]
    if kind == "order":
        qty = data.get("quantity") or 0
        lines.append(f"Количество: {qty} меш. по {BAG_KG} кг (≈ {qty * BAG_KG / 1000:g} т)")
    else:
        lines.append(f"Объём: {SAMPLE_INFO}")
    lines.append(f"Получение: {data.get('delivery', '')}")
    if data.get("delivery") == DELIVERY:
        lines.append(f"Адрес: {data.get('address', '')}")
    return "\n".join(lines)


def steps_for(data: dict) -> list[str]:
    """Список шагов анкеты зависит от типа заявки и способа получения."""
    steps = ["name", "phone", "product"]
    if data.get("kind", "order") == "order":
        steps.append("quantity")
    steps.append("delivery")
    if data.get("delivery") == DELIVERY:
        steps.append("address")
    steps.append("confirm")
    return steps


async def notify(bot: Bot, user_id, text: str) -> None:
    """Пишет клиенту. Если он заблокировал бота — просто логируем."""
    if user_id is None:
        return
    try:
        await bot.send_message(user_id, text)
    except TelegramAPIError as e:
        logging.warning("Не удалось уведомить %s: %s", user_id, e)


# ---------------------------------------------------------------- шаги анкеты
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


async def ask_product(message: Message, state: FSMContext) -> None:
    await state.set_state(Lead.product)
    data = await state.get_data()
    text = ("Какой цемент хотите попробовать?" if data.get("kind") == "sample"
            else "Выберите марку цемента:")
    rows = [[KeyboardButton(text=p)] for p in PRODUCTS]
    await message.answer(text, reply_markup=keyboard(*rows))


async def ask_quantity(message: Message, state: FSMContext) -> None:
    await state.set_state(Lead.quantity)
    buttons = [KeyboardButton(text=str(n)) for n in QTY_PRESETS]
    rows = [buttons[i:i + 3] for i in range(0, len(buttons), 3)]
    await message.answer(
        f"Сколько мешков ({BAG_KG} кг) нужно? Выберите кнопку или напишите "
        f"число от {MIN_BAGS} до {MAX_BAGS}.",
        reply_markup=keyboard(*rows),
    )


async def ask_delivery(message: Message, state: FSMContext) -> None:
    await state.set_state(Lead.delivery)
    await message.answer(
        "Как хотите получить?",
        reply_markup=keyboard([KeyboardButton(text=DELIVERY), KeyboardButton(text=PICKUP)]),
    )


async def ask_address(message: Message, state: FSMContext) -> None:
    await state.set_state(Lead.address)
    await message.answer("Напишите адрес доставки.", reply_markup=keyboard())


async def ask_confirm(message: Message, state: FSMContext) -> None:
    await state.set_state(Lead.confirm)
    data = await state.get_data()
    await message.answer(
        "Проверьте заявку:\n\n" + summary(data),
        reply_markup=keyboard([KeyboardButton(text=CONFIRM)]),
    )


ASK = {
    "name": ask_name,
    "phone": ask_phone,
    "product": ask_product,
    "quantity": ask_quantity,
    "delivery": ask_delivery,
    "address": ask_address,
    "confirm": ask_confirm,
}


async def begin(message: Message, state: FSMContext, kind: str) -> None:
    await state.clear()
    await state.update_data(kind=kind)
    await ask_name(message, state)


# ---------------------------------------------------------------- команды и меню
@dp.message(CommandStart())
async def start(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(
        "Здравствуйте! Здесь можно заказать цемент или получить пробник.\n"
        "Отправляя данные, вы соглашаетесь на их обработку.",
        reply_markup=main_menu(),
    )


@dp.message(Command("id"))
async def my_id(message: Message) -> None:
    await message.answer(f"ID этого чата: {message.chat.id}")


@dp.message(Command("cancel"))
@dp.message(F.text == CANCEL)
async def cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Отменено. Выберите действие:", reply_markup=main_menu())


@dp.message(F.text == BACK)
async def back(message: Message, state: FSMContext) -> None:
    current = await state.get_state()
    if current and current.startswith("Lead:"):
        steps = steps_for(await state.get_data())
        name = current.split(":")[1]
        index = steps.index(name) if name in steps else 0
        if index > 0:
            await ASK[steps[index - 1]](message, state)
            return
    await message.answer("Выберите действие:", reply_markup=main_menu())


@dp.message(F.text == BTN_ORDER)
async def menu_order(message: Message, state: FSMContext) -> None:
    await begin(message, state, "order")


@dp.message(F.text == BTN_SAMPLE)
async def menu_sample(message: Message, state: FSMContext) -> None:
    if count_samples(message.from_user.id) >= SAMPLE_LIMIT:
        await message.answer(
            "Вы уже заказывали пробник. Если нужен ещё — напишите менеджеру "
            "или оформите обычный заказ.",
            reply_markup=main_menu(),
        )
        return
    await begin(message, state, "sample")


# ---------------------------------------------------------------- FAQ
@dp.message(F.text == BTN_FAQ)
async def faq_menu(message: Message) -> None:
    await message.answer("Частые вопросы:", reply_markup=faq_list_keyboard())


@dp.callback_query(F.data.startswith("faq:"))
async def faq_show(callback: CallbackQuery) -> None:
    key = callback.data.split(":")[1]
    if key == "list":
        await callback.message.edit_text("Частые вопросы:", reply_markup=faq_list_keyboard())
    else:
        question, answer = FAQ[int(key)]
        back_button = InlineKeyboardButton(text="⬅️ К вопросам", callback_data="faq:list")
        await callback.message.edit_text(
            f"{question}\n\n{answer}",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[back_button]]),
        )
    await callback.answer()


# ---------------------------------------------------------------- отзывы
@dp.message(F.text == BTN_REVIEWS)
async def reviews(message: Message) -> None:
    items = get_published_reviews()
    if items:
        text = "⭐ Отзывы наших клиентов:\n\n" + "\n\n".join(
            f"{'⭐' * rating} {name}\n{body}" for name, rating, body in items
        )
    else:
        text = "Пока отзывов нет — станьте первым!"
    button = InlineKeyboardButton(text="✍️ Оставить отзыв", callback_data="review:new")
    await message.answer(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=[[button]]))


@dp.callback_query(F.data == "review:new")
async def review_new(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await state.set_state(Review.rating)
    await callback.message.answer("Оставляем отзыв.", reply_markup=keyboard(back=False))
    stars = [InlineKeyboardButton(text=f"{n}⭐", callback_data=f"rate:{n}") for n in range(1, 6)]
    await callback.message.answer(
        "Поставьте оценку:", reply_markup=InlineKeyboardMarkup(inline_keyboard=[stars])
    )
    await callback.answer()


@dp.callback_query(Review.rating, F.data.startswith("rate:"))
async def review_rating(callback: CallbackQuery, state: FSMContext) -> None:
    rating = int(callback.data.split(":")[1])
    await state.update_data(rating=rating)
    await state.set_state(Review.text)
    await callback.message.edit_text(f"Оценка: {'⭐' * rating}")
    await callback.message.answer("Теперь напишите отзыв текстом.")
    await callback.answer()


@dp.message(Review.text, F.text)
async def review_text(message: Message, state: FSMContext, bot: Bot) -> None:
    data = await state.get_data()
    await state.clear()
    user = message.from_user
    rating = data.get("rating", 5)
    body = message.text[:500]
    review_id = save_review(user.id, user.first_name, rating, body)
    await message.answer(
        "Спасибо! Отзыв появится после проверки.", reply_markup=main_menu()
    )
    if LEADS_CHAT_ID:
        try:
            await bot.send_message(
                LEADS_CHAT_ID,
                f"📝 Новый отзыв №{review_id}\n{'⭐' * rating} {user.first_name}\n{body}",
                reply_markup=review_mod_keyboard(review_id),
            )
        except TelegramAPIError:
            logging.exception("Не удалось отправить отзыв в чат менеджеров")


# ---------------------------------------------------------------- анкета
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
    await ask_product(message, state)


@dp.message(Lead.product, F.text)
async def get_product(message: Message, state: FSMContext) -> None:
    if message.text not in PRODUCTS:
        await message.answer("Выберите марку цемента кнопкой ниже.")
        return
    await state.update_data(product=message.text)
    data = await state.get_data()
    if data.get("kind", "order") == "order":
        await ask_quantity(message, state)
    else:
        await ask_delivery(message, state)


@dp.message(Lead.quantity, F.text)
async def get_quantity(message: Message, state: FSMContext) -> None:
    text = message.text.replace(" ", "")
    if not text.isdigit() or not MIN_BAGS <= int(text) <= MAX_BAGS:
        await message.answer(
            f"Введите количество мешков числом от {MIN_BAGS} до {MAX_BAGS}."
        )
        return
    await state.update_data(quantity=int(text))
    await ask_delivery(message, state)


@dp.message(Lead.delivery, F.text)
async def get_delivery(message: Message, state: FSMContext) -> None:
    if message.text not in (DELIVERY, PICKUP):
        await message.answer("Выберите вариант кнопкой ниже.")
        return
    await state.update_data(delivery=message.text)
    if message.text == DELIVERY:
        await ask_address(message, state)
    else:
        await ask_confirm(message, state)


@dp.message(Lead.address, F.text)
async def get_address(message: Message, state: FSMContext) -> None:
    await state.update_data(address=message.text[:200])
    await ask_confirm(message, state)


@dp.message(Lead.confirm, F.text == CONFIRM)
async def send_lead(message: Message, state: FSMContext, bot: Bot) -> None:
    data = await state.get_data()
    await state.clear()
    user = message.from_user
    username = user.username or ""
    kind = data.get("kind", "order")
    if data.get("delivery") != DELIVERY:
        data["address"] = ""
    if kind != "order":
        data["quantity"] = None

    lead_id = save_lead(
        user_id=user.id,
        username=username,
        name=data.get("name", ""),
        phone=data.get("phone", ""),
        kind=kind,
        product=data.get("product", ""),
        quantity=data.get("quantity"),
        delivery=data.get("delivery", ""),
        address=data.get("address", ""),
    )

    await message.answer(
        f"Спасибо! Заявка №{lead_id} принята. Менеджер свяжется с вами.",
        reply_markup=main_menu(),
    )

    if not LEADS_CHAT_ID:
        logging.warning("LEADS_CHAT_ID не задан — заявка №%s только в базе", lead_id)
        return
    try:
        await bot.send_message(
            LEADS_CHAT_ID,
            f"Новая заявка №{lead_id}\n{summary(data)}\n"
            f"Telegram: @{username or 'нет'} (ID {user.id})",
            reply_markup=lead_keyboard(lead_id, "new"),
        )
    except TelegramAPIError:
        logging.exception("Не удалось отправить заявку №%s в чат менеджеров", lead_id)


# ---------------------------------------------------------------- кнопки менеджеров
# Работают только в чате заявок (LEADS_CHAT_ID).
@dp.callback_query(F.data.startswith("take:"), F.message.chat.id == LEADS_CHAT_ID)
async def take(callback: CallbackQuery, bot: Bot) -> None:
    lead_id = int(callback.data.split(":")[1])
    manager = callback.from_user.full_name
    if not change_status(lead_id, "new", "work", manager):
        await callback.answer("Уже обработано", show_alert=True)
        return
    await callback.message.edit_text(
        callback.message.text + f"\n\n🟡 В работе: {manager}",
        reply_markup=lead_keyboard(lead_id, "work"),
    )
    await notify(
        bot, get_user_id(lead_id),
        f"Ваша заявка №{lead_id} принята в работу ✅\nМенеджер скоро свяжется с вами.",
    )
    await callback.answer("Взято в работу")


@dp.callback_query(F.data.startswith("close:"), F.message.chat.id == LEADS_CHAT_ID)
async def close(callback: CallbackQuery, bot: Bot) -> None:
    lead_id = int(callback.data.split(":")[1])
    if not change_status(lead_id, "work", "done"):
        await callback.answer("Уже обработано", show_alert=True)
        return
    await callback.message.edit_text(
        callback.message.text + f"\n🟢 Закрыта: {callback.from_user.full_name}",
        reply_markup=None,
    )
    await notify(
        bot, get_user_id(lead_id),
        f"Заявка №{lead_id} выполнена 🏁 Спасибо, что выбрали нас!\n"
        f"Будем рады отзыву — раздел «{BTN_REVIEWS}».",
    )
    await callback.answer("Заявка закрыта")


@dp.callback_query(F.data.startswith("rev_ok:"), F.message.chat.id == LEADS_CHAT_ID)
async def review_ok(callback: CallbackQuery, bot: Bot) -> None:
    review_id = int(callback.data.split(":")[1])
    if not change_review_status(review_id, "published"):
        await callback.answer("Уже обработано", show_alert=True)
        return
    await callback.message.edit_text(
        callback.message.text + f"\n\n🟢 Опубликован: {callback.from_user.full_name}",
        reply_markup=None,
    )
    await notify(bot, get_review_user(review_id), "Ваш отзыв опубликован. Спасибо! 🙏")
    await callback.answer("Опубликовано")


@dp.callback_query(F.data.startswith("rev_no:"), F.message.chat.id == LEADS_CHAT_ID)
async def review_no(callback: CallbackQuery) -> None:
    review_id = int(callback.data.split(":")[1])
    if not change_review_status(review_id, "rejected"):
        await callback.answer("Уже обработано", show_alert=True)
        return
    await callback.message.edit_text(
        callback.message.text + f"\n\n🔴 Отклонён: {callback.from_user.full_name}",
        reply_markup=None,
    )
    await callback.answer("Отклонено")


# ---------------------------------------------------------------- запасной обработчик
# Должен быть ПОСЛЕДНИМ, иначе перехватит все сообщения. Только для личных чатов,
# чтобы бот не отвечал на каждую реплику в группе менеджеров.
@dp.message(F.chat.type == "private")
async def fallback(message: Message, state: FSMContext) -> None:
    if await state.get_state():
        await message.answer("Ответьте на вопрос текстом или нажмите кнопку.")
    else:
        await message.answer("Выберите действие в меню 👇", reply_markup=main_menu())


async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    if not TOKEN:
        raise ValueError("Не задан BOT_TOKEN в окружении или .env")
    if not LEADS_CHAT_ID:
        logging.warning("LEADS_CHAT_ID не задан: заявки будут сохраняться только в базу")
    init_db()
    bot = Bot(token=TOKEN)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
