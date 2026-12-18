"""
Telegram-бот: события в Москве по темам (AI, бизнес, стартапы, маркетинг, финансы)
+ RSVP (Пойду / Возможно / Не пойду) + напоминания.
Запуск: python event_bot.py
"""
import asyncio
import logging
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from html import escape

import httpx
from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler,
                          ContextTypes)

load_dotenv()  # читает файл .env рядом со скриптом

BOT_TOKEN = os.environ["BOT_TOKEN"]
TIMEPAD_TOKEN = os.getenv("TIMEPAD_TOKEN", "")      # необязательно
FETCH_EVERY_HOURS = float(os.getenv("FETCH_EVERY_HOURS", "6"))
DB_PATH = os.getenv("DB_PATH", "events.db")
MSK = timezone(timedelta(hours=3))

# ───────────── Темы: добавляй свои сюда ─────────────
# keywords — что искать в Timepad (каждое слово отдельным запросом)
# regex    — фильтр по названию/описанию, чтобы отсеять мусор
TOPICS = {
    "ai": {
        "label": "🧠 AI",
        "keywords": ["AI", "искусственный интеллект", "нейросети", "machine learning",
                     "LLM", "ChatGPT", "data science", "генеративный ИИ"],
        "regex": r"\b(ai|ии|llm|\w*gpt\w*|ml|нейро\w*|искусственн\w+ интеллект\w*|machine learning|"
                 r"машинн\w+ обучени\w*|data science|генеративн\w*|agent\w*|агент\w*)\b",
    },
    "business": {
        "label": "💼 Бизнес",
        "keywords": ["бизнес", "предприниматели", "нетворкинг", "бизнес-конференция",
                     "малый бизнес", "управление бизнесом", "продажи"],
        "regex": r"\b(бизнес\w*|предприним\w*|нетворкинг\w*|b2b|продаж\w*|менеджмент\w*|"
                 r"управлени\w+ компани\w*|масштабирован\w*|франшиз\w*|ceo|founder\w*)\b",
    },
    "startups": {
        "label": "🚀 Стартапы",
        "keywords": ["стартап", "венчур", "питч", "акселератор", "хакатон"],
        "regex": r"\b(стартап\w*|startup\w*|венчур\w*|питч\w*|pitch\w*|акселератор\w*|"
                 r"инвестор\w*|хакатон\w*|mvp)\b",
    },
    "marketing": {
        "label": "📣 Маркетинг",
        "keywords": ["маркетинг", "SMM", "контент-маркетинг", "performance маркетинг", "брендинг"],
        "regex": r"\b(маркетинг\w*|smm|seo|контент\w*|бренд\w*|реклам\w*|performance|трафик\w*)\b",
    },
    "finance": {
        "label": "📈 Финансы",
        "keywords": ["инвестиции", "финансы", "финтех", "трейдинг", "криптовалюта"],
        "regex": r"\b(инвестиц\w*|финанс\w*|финтех\w*|fintech|трейдинг\w*|крипт\w*|акци\w+|"
                 r"биржев\w*|капитал\w*)\b",
    },
}
for _t in TOPICS.values():
    _t["re"] = re.compile(_t["regex"], re.IGNORECASE)

DEFAULT_TOPICS = {"ai", "business"}   # что включено новому пользователю

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("events-bot")

# ───────────────────────── БД ─────────────────────────
db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.executescript("""
CREATE TABLE IF NOT EXISTS users(chat_id INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS user_topics(chat_id INTEGER, topic TEXT,
    PRIMARY KEY(chat_id, topic));
CREATE TABLE IF NOT EXISTS events(
    id TEXT PRIMARY KEY, title TEXT, url TEXT, starts_at TEXT,
    place TEXT, description TEXT, topics TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS sent(chat_id INTEGER, event_id TEXT,
    PRIMARY KEY(chat_id, event_id));
CREATE TABLE IF NOT EXISTS rsvp(chat_id INTEGER, event_id TEXT, status TEXT,
    r24 INTEGER DEFAULT 0, r2 INTEGER DEFAULT 0,
    PRIMARY KEY(chat_id, event_id));
""")
try:  # миграция со старой версии (там не было колонки topics)
    db.execute("ALTER TABLE events ADD COLUMN topics TEXT DEFAULT ''")
except sqlite3.OperationalError:
    pass
db.execute("UPDATE events SET topics='ai' WHERE topics IS NULL OR topics=''")
db.commit()

STATUS_LABEL = {"yes": "✅ Пойду", "maybe": "🤔 Возможно", "no": "❌ Не пойду"}
EV_COLS = "id,title,url,starts_at,place,description,topics"


def get_topics(chat_id: int) -> set[str]:
    rows = db.execute("SELECT topic FROM user_topics WHERE chat_id=?", (chat_id,)).fetchall()
    return {r[0] for r in rows} if rows else set(DEFAULT_TOPICS)  # старые юзеры -> по умолчанию


# ───────────────────────── Источники ─────────────────────────
def parse_dt(s: str) -> datetime:
    s = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", s)  # +0300 -> +03:00
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


async def fetch_timepad(client: httpx.AsyncClient) -> list[dict]:
    headers = {"Authorization": f"Bearer {TIMEPAD_TOKEN}"} if TIMEPAD_TOKEN else {}
    now = datetime.now(MSK).strftime("%Y-%m-%dT%H:%M:%S+0300")
    found: dict[str, dict] = {}
    for key, topic in TOPICS.items():
        for kw in topic["keywords"]:
            try:
                r = await client.get(
                    "https://api.timepad.ru/v1/events", headers=headers, timeout=20,
                    params={"cities": "Москва", "keywords": kw, "limit": 50,
                            "starts_at_min": now, "sort": "+starts_at",
                            "fields": "location,description_short,organization"})
                r.raise_for_status()
            except Exception as e:
                log.warning("timepad '%s': %s", kw, e)
                continue
            await asyncio.sleep(0.3)
            for ev in r.json().get("values", []):
                text = f"{ev.get('name', '')} {ev.get('description_short', '')}"
                if not topic["re"].search(text):
                    continue
                loc = ev.get("location") or {}
                item = found.setdefault(f"tp{ev['id']}", {
                    "id": f"tp{ev['id']}",
                    "title": ev["name"],
                    "url": ev["url"],
                    "starts_at": parse_dt(ev["starts_at"]).astimezone(timezone.utc).isoformat(),
                    "place": ", ".join(x for x in [loc.get("city"), loc.get("address")] if x),
                    "description": re.sub(r"<[^>]+>", "", ev.get("description_short") or "")[:300],
                    "topics": set(),
                })
                item["topics"].add(key)
    for item in found.values():
        item["topics"] = ",".join(sorted(item["topics"]))
    return list(found.values())


# Новые источники: async def fetch_xxx(client) -> list[dict] в том же формате, добавить сюда
SOURCES = [fetch_timepad]


# ───────────────────────── Сообщения ─────────────────────────
def fmt_event(e) -> str:
    _id, title, url, starts, place, desc, topics = e
    dt = datetime.fromisoformat(starts).astimezone(MSK)
    tags = " ".join(TOPICS[t]["label"] for t in (topics or "").split(",") if t in TOPICS)
    parts = [f"<b>{escape(title)}</b>"]
    if tags:
        parts.insert(0, tags)
    parts.append(f"🗓 {dt:%d.%m.%Y %H:%M} (МСК)")
    if place:
        parts.append(f"📍 {escape(place)}")
    if desc:
        parts.append(escape(desc))
    parts.append(f'🔗 <a href="{escape(url)}">Подробнее / регистрация</a>')
    return "\n".join(parts)


def keyboard(event_id: str, chosen: str | None = None) -> InlineKeyboardMarkup:
    row = []
    for key, label in STATUS_LABEL.items():
        text = f"• {label} •" if key == chosen else label
        row.append(InlineKeyboardButton(text, callback_data=f"r:{event_id}:{key}"))
    return InlineKeyboardMarkup([row])


def topics_keyboard(chat_id: int) -> InlineKeyboardMarkup:
    active = get_topics(chat_id)
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(("✅ " if k in active else "▫️ ") + t["label"],
                              callback_data=f"t:{k}")]
        for k, t in TOPICS.items()])


# ───────────────────────── Хендлеры ─────────────────────────
async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    db.execute("INSERT OR IGNORE INTO users VALUES(?)", (chat_id,))
    if not db.execute("SELECT 1 FROM user_topics WHERE chat_id=?", (chat_id,)).fetchone():
        db.executemany("INSERT INTO user_topics VALUES(?,?)",
                       [(chat_id, t) for t in DEFAULT_TOPICS])
    db.commit()
    await update.message.reply_text(
        "Привет! Я присылаю события в Москве по твоим темам.\n"
        "Жми «Пойду» — напомню за сутки и за 2 часа.\n\n"
        "/topics — выбрать темы\n"
        "/my — события, на которые ты идёшь\n"
        "/refresh — проверить новые события сейчас\n"
        "/stop — отписаться")
    await update.message.reply_text("Выбери темы:", reply_markup=topics_keyboard(chat_id))
    await refresh_and_send(ctx.application, only_chat=chat_id)


async def topics_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Твои темы (нажимай, чтобы включить/выключить):",
                                    reply_markup=topics_keyboard(update.effective_chat.id))


async def on_topic(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    chat_id = q.message.chat_id
    topic = q.data.split(":")[1]
    current = get_topics(chat_id)
    # зафиксировать текущий набор в БД (на случай «старого» пользователя)
    db.execute("DELETE FROM user_topics WHERE chat_id=?", (chat_id,))
    current ^= {topic}
    db.executemany("INSERT INTO user_topics VALUES(?,?)", [(chat_id, t) for t in current])
    db.commit()
    await q.answer("Включено" if topic in current else "Выключено")
    await q.edit_message_reply_markup(topics_keyboard(chat_id))
    if topic in current:  # сразу пришлём накопившиеся события по новой теме
        await refresh_and_send(ctx.application, only_chat=chat_id, fetch=False)


async def stop(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    db.execute("DELETE FROM users WHERE chat_id=?", (update.effective_chat.id,))
    db.commit()
    await update.message.reply_text("Отписал. Вернуться — /start")


async def refresh_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Ищу новые события…")
    n = await refresh_and_send(ctx.application, only_chat=update.effective_chat.id)
    if not n:
        await update.message.reply_text("Новых событий пока нет.")


async def my(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    now = datetime.now(timezone.utc).isoformat()
    rows = db.execute(
        f"""SELECT {', '.join('e.' + c for c in EV_COLS.split(','))}
            FROM rsvp r JOIN events e ON e.id=r.event_id
            WHERE r.chat_id=? AND r.status='yes' AND e.starts_at>?
            ORDER BY e.starts_at""", (update.effective_chat.id, now)).fetchall()
    if not rows:
        await update.message.reply_text("Пока нет событий со статусом «Пойду».")
        return
    for r in rows:
        await update.message.reply_text(fmt_event(r), parse_mode=ParseMode.HTML,
                                        disable_web_page_preview=True)


async def on_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    _, event_id, status = q.data.split(":")
    chat_id = q.message.chat_id
    db.execute("""INSERT INTO rsvp(chat_id,event_id,status) VALUES(?,?,?)
                  ON CONFLICT(chat_id,event_id) DO UPDATE SET status=excluded.status,
                  r24=0, r2=0""", (chat_id, event_id, status))
    db.commit()
    await q.answer("Сохранено: " + STATUS_LABEL[status])
    await q.edit_message_reply_markup(keyboard(event_id, status))


# ───────────────────────── Джобы ─────────────────────────
async def refresh_and_send(app: Application, only_chat: int | None = None,
                           fetch: bool = True) -> int:
    if fetch:
        async with httpx.AsyncClient(follow_redirects=True) as client:
            results = await asyncio.gather(*(s(client) for s in SOURCES))
        for events in results:
            for e in events:
                db.execute("INSERT OR REPLACE INTO events VALUES(?,?,?,?,?,?,?)",
                           (e["id"], e["title"], e["url"], e["starts_at"], e["place"],
                            e["description"], e["topics"]))
        db.commit()

    chats = [only_chat] if only_chat else [r[0] for r in db.execute("SELECT chat_id FROM users")]
    now = datetime.now(timezone.utc).isoformat()
    count = 0
    for chat_id in chats:
        wanted = get_topics(chat_id)
        rows = db.execute(
            f"""SELECT {EV_COLS} FROM events
                WHERE starts_at>? AND id NOT IN (SELECT event_id FROM sent WHERE chat_id=?)
                ORDER BY starts_at""", (now, chat_id)).fetchall()
        for r in rows:
            if not (set((r[6] or "").split(",")) & wanted):
                continue
            try:
                await app.bot.send_message(chat_id, fmt_event(r), parse_mode=ParseMode.HTML,
                                           reply_markup=keyboard(r[0]),
                                           disable_web_page_preview=True)
                db.execute("INSERT OR IGNORE INTO sent VALUES(?,?)", (chat_id, r[0]))
                db.commit()
                count += 1
                await asyncio.sleep(0.5)
            except Exception as ex:
                log.warning("send to %s failed: %s", chat_id, ex)
    return count


async def fetch_job(ctx: ContextTypes.DEFAULT_TYPE):
    n = await refresh_and_send(ctx.application)
    log.info("fetched, sent %d messages", n)


async def reminder_job(ctx: ContextTypes.DEFAULT_TYPE):
    now = datetime.now(timezone.utc)
    rows = db.execute(
        f"""SELECT r.chat_id, {', '.join('e.' + c for c in EV_COLS.split(','))}, r.r24, r.r2
            FROM rsvp r JOIN events e ON e.id=r.event_id
            WHERE r.status='yes' AND e.starts_at>?""", (now.isoformat(),)).fetchall()
    for chat_id, *ev, r24, r2 in rows:
        left = datetime.fromisoformat(ev[3]) - now
        if left <= timedelta(hours=2) and not r2:
            head, sql = "⏰ Через пару часов:", "r2=1, r24=1"
        elif left <= timedelta(hours=24) and not r24 and not r2:
            head, sql = "🔔 Скоро ты идёшь на:", "r24=1"
        else:
            continue
        try:
            await ctx.bot.send_message(chat_id, f"{head}\n\n{fmt_event(ev)}",
                                       parse_mode=ParseMode.HTML,
                                       disable_web_page_preview=True)
            db.execute(f"UPDATE rsvp SET {sql} WHERE chat_id=? AND event_id=?",
                       (chat_id, ev[0]))
            db.commit()
        except Exception as ex:
            log.warning("reminder failed: %s", ex)


def main():
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("stop", stop))
    app.add_handler(CommandHandler("my", my))
    app.add_handler(CommandHandler("topics", topics_cmd))
    app.add_handler(CommandHandler("refresh", refresh_cmd))
    app.add_handler(CallbackQueryHandler(on_button, pattern=r"^r:"))
    app.add_handler(CallbackQueryHandler(on_topic, pattern=r"^t:"))
    app.job_queue.run_repeating(fetch_job, interval=FETCH_EVERY_HOURS * 3600, first=30)
    app.job_queue.run_repeating(reminder_job, interval=600, first=60)
    app.run_polling()


if __name__ == "__main__":
    main()