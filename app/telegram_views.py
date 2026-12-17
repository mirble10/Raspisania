"""HTML-сообщения с отдельным блоком цитаты для каждой пары."""

from datetime import date
from html import escape

from app.schedule import Lesson

DAY_NAMES = (
    "ПОНЕДЕЛЬНИК", "ВТОРНИК", "СРЕДА", "ЧЕТВЕРГ",
    "ПЯТНИЦА", "СУББОТА", "ВОСКРЕСЕНЬЕ",
)
NUMBERS = {str(n): symbol for n, symbol in enumerate("①②③④⑤⑥⑦⑧⑨⑩", 1)}


def text_length(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def safe_text(value: str, limit: int = 400) -> str:
    """Ограничение длины с сохранением целых HTML-сущностей и эмодзи."""
    escaped = escape(value, quote=False)
    if text_length(escaped) <= limit:
        return escaped
    parts = []
    length = 0
    for char in value:
        piece = escape(char, quote=False)
        if length + text_length(piece) > limit - 1:
            break
        parts.append(piece)
        length += text_length(piece)
    return "".join(parts) + "…"


def lesson_block(lesson: Lesson) -> str:
    number = NUMBERS.get(lesson.number, safe_text(lesson.number, 20))
    time_label = (
        f"{lesson.start:%H:%M} — {lesson.end:%H:%M}"
        if lesson.end is not None else f"начало в {lesson.start:%H:%M}"
    )
    lines = [
        f"<b>{number}  {time_label}</b>",
        safe_text(lesson.subject),
    ]
    for prefix, value in (
        ("👤 ", lesson.teacher),
        ("📍 ", lesson.location),
        ("Формат: ", lesson.method),
        ("Тема: ", lesson.topic),
        ("Ресурс: ", lesson.resource),
        ("Задание: ", lesson.assignment),
    ):
        if value:
            lines.append(prefix + safe_text(value))
    return "<blockquote>" + "\n".join(lines) + "</blockquote>"


def day_messages(day: date, lessons: list[Lesson], group_name: str) -> list[str]:
    header = f"<b>{DAY_NAMES[day.weekday()]}, {day:%d.%m.%y}</b>\n{safe_text(group_name, 100)}"
    if not lessons:
        return [header + "\n\nНа сайте на этот день занятия не опубликованы."]
    messages = []
    current = header
    for lesson in sorted(lessons, key=lambda item: (item.start, item.number)):
        block = lesson_block(lesson)
        if text_length(current + "\n\n" + block) > 3800:
            messages.append(current)
            current = header
        current += "\n\n" + block
    messages.append(current)
    return messages
