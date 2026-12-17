"""Запуск Telegram-бота: .venv/bin/python bot.py"""

import asyncio
from contextlib import closing
from datetime import date, datetime, timedelta
import logging
import os
from pathlib import Path
import sqlite3
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from telegram import (
    BotCommand, InlineKeyboardButton, InlineKeyboardMarkup,
    ReplyKeyboardMarkup, Update,
)
from telegram.constants import ParseMode
from telegram.error import InvalidToken, TelegramError
from telegram.ext import (
    Application, CallbackQueryHandler, CommandHandler, ContextTypes,
    MessageHandler, filters,
)

from app.schedule import ScheduleClient, ScheduleError, Week
from app.telegram_views import day_messages, safe_text

ROOT = Path(__file__).resolve().parent
logger = logging.getLogger(__name__)
TODAY, TOMORROW = "📅 Сегодня", "📆 Завтра"
THIS_WEEK, NEXT_WEEK = "🗓 Неделя", "➡️ Следующая неделя"
NEXT_LESSON, GROUP = "⏭ Ближайшая пара", "👥 Выбрать группу"
ACTIONS = {
    TODAY: "today", TOMORROW: "tomorrow", THIS_WEEK: "week",
    NEXT_WEEK: "nextweek", NEXT_LESSON: "next",
}
COMMANDS = {
    "start": "Открыть меню", "today": "Расписание на сегодня",
    "week": "Расписание на неделю",
    "nextweek": "Следующая неделя", "next": "Ближайшая пара",
    "group": "Выбрать группу", "help": "Помощь",
}
CALLBACK_PATTERN = r"^(?:(?:week|group|groups):\d+|day:\d{4}-\d{2}-\d{2}(?::\d+)?)$"


def menu():
    return ReplyKeyboardMarkup(
        [[TODAY, NEXT_LESSON], [THIS_WEEK, NEXT_WEEK], [GROUP]],
        resize_keyboard=True,
    )


class GroupStore:
    def __init__(self, path: Path):
        self.path = path
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("CREATE TABLE IF NOT EXISTS groups (user_id INTEGER PRIMARY KEY, group_id INTEGER NOT NULL)")
            db.commit()

    def get(self, user_id: int, default: int) -> int:
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT group_id FROM groups WHERE user_id = ?", (user_id,)).fetchone()
            return row[0] if row else default

    def set(self, user_id: int, group_id: int):
        with closing(sqlite3.connect(self.path)) as db:
            db.execute(
                "INSERT INTO groups (user_id, group_id) VALUES (?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET group_id = excluded.group_id",
                (user_id, group_id),
            )
            db.commit()


def selected_group(update, context):
    return context.bot_data["store"].get(
        update.effective_user.id, context.bot_data["default_group"],
    )


async def reply(update, text, reply_markup=None):
    await update.effective_message.reply_text(
        text, parse_mode=ParseMode.HTML,
        disable_web_page_preview=True, reply_markup=reply_markup,
    )


def week_buttons(week: Week):
    buttons = []
    if week.previous_id is not None:
        buttons.append(InlineKeyboardButton("← Предыдущая", callback_data=f"week:{week.previous_id}"))
    if week.next_id is not None:
        buttons.append(InlineKeyboardButton("Следующая →", callback_data=f"week:{week.next_id}"))
    rows = [buttons] if buttons else []
    rows.append([InlineKeyboardButton("Открыть на сайте", url=week.url)])
    return InlineKeyboardMarkup(rows)


def day_buttons(day: date, week: Week):
    buttons = []
    for label, offset in (("← Предыдущий день", -1), ("Следующий день →", 1)):
        target = day + timedelta(days=offset)
        anchor = week.id
        if target < week.start:
            anchor = week.previous_id
            if anchor is None:
                continue
        elif target > week.end:
            anchor = week.next_id
            if anchor is None:
                continue
        data = f"day:{target.isoformat()}"
        if anchor is not None:
            data += f":{anchor}"
        buttons.append(InlineKeyboardButton(label, callback_data=data))
    rows = [buttons] if buttons else []
    rows.append([InlineKeyboardButton("Открыть на сайте", url=week.url)])
    return InlineKeyboardMarkup(rows)


async def send_week(update, week):
    await reply(
        update,
        f"<b>🗓 {safe_text(week.group_name, 100)}</b>\n{week.start:%d.%m.%Y} — {week.end:%d.%m.%Y}",
        menu(),
    )
    messages = []
    for day in sorted({lesson.date for lesson in week.lessons}):
        messages.extend(day_messages(day, [item for item in week.lessons if item.date == day], week.group_name))
    if not messages:
        messages = ["На сайте на эту неделю занятия пока не опубликованы."]
    for index, text in enumerate(messages):
        await reply(update, text, week_buttons(week) if index == len(messages) - 1 else None)


async def show_schedule(update, context, mode, week_id=None, target_date=None):
    client = context.bot_data["schedule"]
    group_id = selected_group(update, context)
    now = datetime.now(context.bot_data["timezone"])
    try:
        if mode in ("today", "tomorrow", "day"):
            day = target_date if target_date is not None else now.date() + timedelta(days=mode == "tomorrow")
            week = await client.for_date(group_id, day, week_id)
            lessons = [lesson for lesson in week.lessons if lesson.date == day]
            messages = day_messages(day, lessons, week.group_name)
            for index, text in enumerate(messages):
                await reply(update, text, day_buttons(day, week) if index == len(messages) - 1 else None)
        elif mode == "next":
            week = await client.get_week(group_id)
            for _ in range(2):
                upcoming = [
                    lesson for lesson in week.lessons
                    if datetime.combine(lesson.date, lesson.start, tzinfo=now.tzinfo) >= now
                ]
                if upcoming:
                    lesson = upcoming[0]
                    await reply(update, "<b>⏭ Ближайшая пара</b>\n\n" + day_messages(lesson.date, [lesson], week.group_name)[0], menu())
                    return
                if week.next_id is None:
                    break
                week = await client.get_week(group_id, week.next_id)
            await reply(update, "На этой и следующей неделе будущих занятий пока не опубликовано.", menu())
        else:
            week = await client.get_week(group_id, week_id)
            if mode == "nextweek":
                if week.next_id is None:
                    raise ScheduleError("На сайте пока нет ссылки на следующую неделю.")
                week = await client.get_week(group_id, week.next_id)
            await send_week(update, week)
    except ScheduleError as error:
        await reply(update, safe_text(str(error)), menu())


async def show_groups(update, context, page=0, edit=False):
    groups = await context.bot_data["schedule"].get_groups()
    items = sorted(groups.items(), key=lambda item: item[1])
    page_size = 12
    pages = max(1, (len(items) + page_size - 1) // page_size)
    page = max(0, min(page, pages - 1))
    choices = items[page * page_size:(page + 1) * page_size]
    buttons = [
        [InlineKeyboardButton(name, callback_data=f"group:{group_id}") for group_id, name in choices[index:index + 3]]
        for index in range(0, len(choices), 3)
    ]
    navigation = []
    if page:
        navigation.append(InlineKeyboardButton("←", callback_data=f"groups:{page - 1}"))
    if page + 1 < pages:
        navigation.append(InlineKeyboardButton("→", callback_data=f"groups:{page + 1}"))
    if navigation:
        buttons.append(navigation)
    text = f"<b>Выбери группу · {page + 1}/{pages}</b>\nИли напиши её название, например <code>ИБ-8</code>."
    markup = InlineKeyboardMarkup(buttons)
    if edit:
        # Повторный клик по старой странице не должен давать Message is not modified.
        if update.callback_query.message.text_html == text and update.callback_query.message.reply_markup == markup:
            return
        await update.callback_query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
    else:
        await reply(update, text, markup)


def normalize_group(value):
    return value.upper().replace("Ё", "Е").replace("–", "-").replace("—", "-").replace(" ", "")


async def choose_group(update, context, group_id, edit=False):
    groups = await context.bot_data["schedule"].get_groups()
    if group_id not in groups:
        await reply(update, "Группа не найдена. Открой /group и выбери из списка.", menu())
        return
    context.bot_data["store"].set(update.effective_user.id, group_id)
    text = f"Группа сохранена: <b>{safe_text(groups[group_id])}</b>."
    if edit:
        await update.callback_query.edit_message_text(text, parse_mode=ParseMode.HTML)
    else:
        await reply(update, text, menu())
    await show_schedule(update, context, "today")


async def command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    name = update.effective_message.text.split()[0].split("@")[0][1:].lower()
    if name in ("start", "help"):
        await reply(
            update,
            "<b>🎓 Расписание колледжа ПГУТИ</b>\n\n"
            "Выбирай день или неделю кнопками внизу.\n"
            "Дни и недели можно листать стрелками под расписанием.\n"
            "Для смены группы нажми «👥 Выбрать группу» или напиши /group ИБ-8.\n"
            "Бот запоминает твою группу. Время — самарское (UTC+4).",
            menu(),
        )
        if name == "start":
            await show_schedule(update, context, "today")
    elif name == "group":
        if context.args:
            await group_text(update, context, " ".join(context.args))
        else:
            await show_groups(update, context)
    else:
        await show_schedule(update, context, name)


async def group_text(update, context, text):
    groups = await context.bot_data["schedule"].get_groups()
    match = next((group_id for group_id, name in groups.items() if normalize_group(name) == normalize_group(text)), None)
    if match is None:
        await reply(update, "Такую группу не нашёл. Выбери из списка через /group.", menu())
    else:
        await choose_group(update, context, match)


async def message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.effective_message.text.strip()
    if text in ACTIONS:
        await show_schedule(update, context, ACTIONS[text])
    elif text == GROUP:
        await show_groups(update, context)
    else:
        await group_text(update, context, text)


async def callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    action, value = query.data.split(":", 1)
    if action == "week":
        await show_schedule(update, context, "week", int(value))
    elif action == "day":
        day, _, anchor = value.partition(":")
        await show_schedule(
            update, context, "day", int(anchor) if anchor else None,
            target_date=date.fromisoformat(day),
        )
    elif action == "groups":
        await show_groups(update, context, int(value), edit=True)
    else:
        await choose_group(update, context, int(value), edit=True)


async def on_error(update, context):
    # Полные сетевые исключения могут содержать URL с токеном Telegram.
    logger.error("Ошибка бота: %s", type(context.error).__name__)
    if isinstance(update, Update) and update.effective_message:
        text = str(context.error) if isinstance(context.error, ScheduleError) else "Не удалось выполнить запрос. Попробуй ещё раз через /start."
        try:
            await reply(update, safe_text(text), menu())
        except TelegramError:
            logger.warning("Не удалось доставить сообщение об ошибке.")


async def post_init(application):
    application.bot_data["schedule"] = ScheduleClient(application.bot_data["default_group"])
    await application.bot.set_my_commands([BotCommand(name, label) for name, label in COMMANDS.items()])


async def post_shutdown(application):
    client = application.bot_data.get("schedule")
    if client:
        await client.close()


def main():
    load_dotenv(ROOT / ".env")
    token = os.environ.get("BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("Укажи BOT_TOKEN в .env. Пример настроек — в .env.example.")
    try:
        default_group = int(os.environ.get("DEFAULT_GROUP_ID", "174"))
        timezone = ZoneInfo(os.environ.get("BOT_TIMEZONE", "Europe/Samara"))
        if default_group <= 0:
            raise ValueError
    except (ValueError, KeyError) as error:
        raise SystemExit("Проверь DEFAULT_GROUP_ID и BOT_TIMEZONE в .env.") from error

    application = Application.builder().token(token).post_init(post_init).post_shutdown(post_shutdown).build()
    application.bot_data.update(
        default_group=default_group, timezone=timezone,
        store=GroupStore(ROOT / "schedule_bot.db"),
    )
    application.add_handler(CommandHandler([*COMMANDS, "tomorrow"], command))
    application.add_handler(CallbackQueryHandler(
        callback, pattern=CALLBACK_PATTERN,
    ))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, message))
    application.add_error_handler(on_error)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    # В Python 3.14 цикл событий больше не создаётся неявно.
    asyncio.set_event_loop(asyncio.new_event_loop())
    try:
        application.run_polling(allowed_updates=["message", "callback_query"])
    except InvalidToken:
        raise SystemExit("Telegram отклонил BOT_TOKEN. Проверь токен от @BotFather.") from None


if __name__ == "__main__":
    main()
