#!/usr/bin/env python3
"""Telegram-бот записи в мастерскую. Запуск: python bot.py"""

import asyncio
import os
from datetime import date, datetime, time, timedelta
from pathlib import Path

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from dotenv import load_dotenv

import db

# code -> (название, длительность в минутах). Начало слота каждые 30 минут.
SERVICES: dict[str, tuple[str, int]] = {
    "cut": ("Стрижка", 30),
    "color": ("Окрашивание", 90),
    "style": ("Укладка", 45),
}

WEEKDAYS = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")
OPEN = time(10, 0)
CLOSE = time(19, 0)
STEP = timedelta(minutes=30)
HORIZON_DAYS = 7
MENU = "Запись в мастерскую.\nВыберите услугу:"

load_dotenv(Path(__file__).with_name(".env"))
TOKEN = os.getenv("BOT_TOKEN", "").strip().strip('"').strip("'")
router = Router()


class Book(StatesGroup):
    name = State()
    phone = State()


class Admin(StatesGroup):
    number = State()


def parse_admin_ids(raw: str) -> set[int]:
    ids: set[int] = set()
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        if part.isdigit():
            ids.add(int(part))
        else:
            safe = part.encode("ascii", "backslashreplace").decode("ascii")
            print(f"ADMIN_IDS: skipped {safe} (need a numeric Telegram id)")
    return ids


ADMIN_IDS = parse_admin_ids(os.getenv("ADMIN_IDS", ""))


def overlaps(
    start: datetime,
    end: datetime,
    busy: list[tuple[datetime, datetime]],
) -> bool:
    return any(start < stop and end > begin for begin, stop in busy)


def free_slots(day: date, duration: int, now: datetime) -> list[datetime]:
    """Начала слотов с 10:00. Услуга должна закончиться не позже 19:00."""
    if duration <= 0:
        return []
    busy = db.busy_on(day)
    cur = datetime.combine(day, OPEN)
    close = datetime.combine(day, CLOSE)
    slots: list[datetime] = []
    while True:
        end = cur + timedelta(minutes=duration)
        if end > close:
            break
        if cur > now and not overlaps(cur, end, busy):
            slots.append(cur)
        cur += STEP
    return slots


def parse_day(raw: str, today: date) -> date | None:
    try:
        day = date.fromisoformat(raw)
    except ValueError:
        return None
    last = today + timedelta(days=HORIZON_DAYS - 1)
    if today <= day <= last:
        return day
    return None


def parse_slot(
    code: str, raw: str, now: datetime
) -> tuple[str, int, datetime, datetime] | None:
    service = SERVICES.get(code)
    if service is None:
        return None
    try:
        start = datetime.strptime(raw, "%Y-%m-%dT%H:%M")
    except ValueError:
        return None
    if parse_day(start.date().isoformat(), now.date()) is None or start <= now:
        return None
    title, minutes = service
    end = start + timedelta(minutes=minutes)
    open_at = datetime.combine(start.date(), OPEN)
    close_at = datetime.combine(start.date(), CLOSE)
    if start < open_at or end > close_at:
        return None
    if int((start - open_at).total_seconds()) % int(STEP.total_seconds()) != 0:
        return None
    return title, minutes, start, end


def main_kb(user_id: int) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text=f"{title} · {minutes} мин", callback_data=f"service:{code}")]
        for code, (title, minutes) in SERVICES.items()
    ]
    rows.append([InlineKeyboardButton(text="Мои записи", callback_data="my")])
    if user_id in ADMIN_IDS:
        rows.append([InlineKeyboardButton(text="Сегодня и завтра", callback_data="admin")])
        rows.append(
            [InlineKeyboardButton(text="Отменить по номеру", callback_data="admin_cancel")]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def days_kb(code: str, today: date) -> InlineKeyboardMarkup:
    rows = []
    for offset in range(HORIZON_DAYS):
        day = today + timedelta(days=offset)
        if offset == 0:
            label = f"сегодня {day:%d.%m}"
        else:
            label = f"{WEEKDAYS[day.weekday()]} {day:%d.%m}"
        rows.append(
            [InlineKeyboardButton(text=label, callback_data=f"day:{code}:{day.isoformat()}")]
        )
    rows.append([InlineKeyboardButton(text="« Услуги", callback_data="menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def times_kb(code: str, slots: list[datetime]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for slot in slots:
        row.append(
            InlineKeyboardButton(
                text=f"{slot:%H:%M}",
                callback_data=f"time:{code}:{slot.strftime('%Y-%m-%dT%H:%M')}",
            )
        )
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton(text="« Дни", callback_data=f"back:{code}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def split_payload(data: str) -> tuple[str, str] | None:
    parts = data.split(":", 2)
    if len(parts) != 3 or not parts[1] or not parts[2]:
        return None
    return parts[1], parts[2]


def phone_ok(text: str) -> str | None:
    raw = " ".join(text.split())
    if not raw or len(raw) > 30:
        return None
    if any(ch not in "0123456789+()- " for ch in raw):
        return None
    digits = sum(ch.isdigit() for ch in raw)
    if not 10 <= digits <= 15:
        return None
    return raw


def render_schedule(rows: list[dict], today: date) -> str:
    buckets = {today: [], today + timedelta(days=1): []}
    for row in rows:
        start = datetime.strptime(row["start"], db.DT_FMT)
        end = datetime.strptime(row["end"], db.DT_FMT)
        if start.date() not in buckets:
            continue
        buckets[start.date()].append(
            f"№{row['id']} {row['name']} {row['phone']} — "
            f"{row['service']} {start:%H:%M}-{end:%H:%M}"
        )
    parts = []
    for day, title in ((today, "Сегодня"), (today + timedelta(days=1), "Завтра")):
        body = "\n".join(buckets[day]) if buckets[day] else "нет записей"
        parts.append(f"{title}:\n{body}")
    return "\n\n".join(parts)


async def show_menu(target: Message, user_id: int, state: FSMContext) -> None:
    await state.clear()
    await target.answer(MENU, reply_markup=main_kb(user_id))


async def show_days(query: CallbackQuery, code: str) -> None:
    service = SERVICES.get(code)
    if service is None or query.message is None:
        await query.answer("Нет такой услуги")
        return
    title, minutes = service
    await query.answer()
    await query.message.answer(
        f"{title}, {minutes} мин. Выберите день:",
        reply_markup=days_kb(code, datetime.now().date()),
    )


@router.message(CommandStart())
async def on_start(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    await show_menu(message, message.from_user.id, state)


@router.callback_query(F.data == "menu")
async def on_menu(query: CallbackQuery, state: FSMContext) -> None:
    if query.message is None:
        await query.answer()
        return
    await query.answer()
    await show_menu(query.message, query.from_user.id, state)


@router.callback_query(F.data.startswith("service:"))
async def on_service(query: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await show_days(query, query.data.split(":", 1)[1])


@router.callback_query(F.data.startswith("back:"))
async def on_back(query: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await show_days(query, query.data.split(":", 1)[1])


@router.callback_query(F.data.startswith("day:"))
async def on_day(query: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    payload = split_payload(query.data)
    now = datetime.now()
    if payload is None or query.message is None:
        await query.answer("Выберите день заново")
        return
    code, raw = payload
    service = SERVICES.get(code)
    day = parse_day(raw, now.date())
    if service is None or day is None:
        await query.answer("Выберите день заново")
        return
    title, minutes = service
    slots = free_slots(day, minutes, now)
    await query.answer()
    if not slots:
        await query.message.answer(
            "На этот день свободного времени нет.",
            reply_markup=days_kb(code, now.date()),
        )
        return
    await query.message.answer(
        f"{title}, {minutes} мин. Выберите время:",
        reply_markup=times_kb(code, slots),
    )


@router.callback_query(F.data.startswith("time:"))
async def on_time(query: CallbackQuery, state: FSMContext) -> None:
    payload = split_payload(query.data or "")
    now = datetime.now()
    if payload is None or query.message is None:
        await query.answer("Это время недоступно")
        return
    code, raw = payload
    parsed = parse_slot(code, raw, now)
    if parsed is None:
        await query.answer("Это время недоступно")
        return
    title, _minutes, start, end = parsed
    if overlaps(start, end, db.busy_on(start.date())):
        await query.answer("Уже занято")
        slots = free_slots(start.date(), SERVICES[code][1], now)
        markup = times_kb(code, slots) if slots else days_kb(code, now.date())
        await query.message.answer(
            "Это время уже занято. Выберите другое:",
            reply_markup=markup,
        )
        return
    await state.clear()
    await state.set_state(Book.name)
    await state.update_data(
        code=code,
        service=title,
        start=start.strftime(db.DT_FMT),
        end=end.strftime(db.DT_FMT),
    )
    await query.answer()
    await query.message.answer(
        f"{title}, {start:%d.%m} {start:%H:%M}-{end:%H:%M}.\nКак вас зовут?"
    )


@router.message(Book.name)
async def on_name(message: Message, state: FSMContext) -> None:
    name = " ".join((message.text or "").split())
    if not name or len(name) > 80:
        await message.answer("Напишите имя.")
        return
    await state.update_data(name=name)
    await state.set_state(Book.phone)
    await message.answer("Телефон:")


@router.message(Book.phone)
async def on_phone(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    phone = phone_ok(message.text or "")
    if phone is None:
        await message.answer("Нужен телефон, минимум 10 цифр.")
        return
    data = await state.get_data()
    needed = {"code", "service", "name", "start", "end"}
    if not needed <= data.keys():
        await state.clear()
        await message.answer("Нажмите /start.")
        return
    code = data["code"]
    service_name = data["service"]
    client_name = data["name"]
    start = datetime.strptime(data["start"], db.DT_FMT)
    end = datetime.strptime(data["end"], db.DT_FMT)
    now = datetime.now()
    if parse_slot(code, start.strftime("%Y-%m-%dT%H:%M"), now) is None:
        await state.clear()
        await message.answer(
            "Это время уже недоступно. Выберите другое:",
            reply_markup=days_kb(code, now.date()),
        )
        return
    booking_id = db.create_booking(
        message.from_user.id,
        client_name,
        phone,
        service_name,
        start,
        end,
    )
    await state.clear()
    if booking_id is None:
        minutes = SERVICES.get(code, ("", 0))[1]
        slots = free_slots(start.date(), minutes, datetime.now())
        markup = times_kb(code, slots) if slots else days_kb(code, now.date())
        await message.answer("Это время уже занято. Выберите другое:", reply_markup=markup)
        return
    when = f"{start:%d.%m} {start:%H:%M}-{end:%H:%M}"
    await message.answer(
        f"Запись №{booking_id}.\n{service_name}, {when}.\n{client_name}, {phone}.",
        reply_markup=main_kb(message.from_user.id),
    )


@router.callback_query(F.data == "my")
async def on_my(query: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    if query.message is None:
        await query.answer()
        return
    rows = db.active_bookings(query.from_user.id, datetime.now())
    await query.answer()
    if not rows:
        await query.message.answer(
            "Активных записей нет.",
            reply_markup=main_kb(query.from_user.id),
        )
        return
    lines = ["Ваши записи:"]
    buttons: list[list[InlineKeyboardButton]] = []
    for row in rows:
        start = datetime.strptime(row["start"], db.DT_FMT)
        end = datetime.strptime(row["end"], db.DT_FMT)
        lines.append(
            f"№{row['id']} — {row['service']}, {start:%d.%m} {start:%H:%M}-{end:%H:%M}"
        )
        buttons.append(
            [
                InlineKeyboardButton(
                    text=f"Отменить №{row['id']}",
                    callback_data=f"cancel:{row['id']}",
                )
            ]
        )
    buttons.append([InlineKeyboardButton(text="« Услуги", callback_data="menu")])
    await query.message.answer(
        "\n".join(lines),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )


@router.callback_query(F.data.startswith("cancel:"))
async def on_cancel(query: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    raw = query.data.split(":", 1)[1]
    if query.message is None or not raw.isdigit():
        await query.answer("Нельзя отменить эту запись", show_alert=True)
        return
    if not db.cancel_for_user(int(raw), query.from_user.id, datetime.now()):
        await query.answer("Нельзя отменить эту запись", show_alert=True)
        return
    await query.answer()
    await query.message.answer(
        f"Запись №{int(raw)} отменена.",
        reply_markup=main_kb(query.from_user.id),
    )


@router.callback_query(F.data == "admin")
async def on_admin(query: CallbackQuery, state: FSMContext) -> None:
    if query.from_user.id not in ADMIN_IDS:
        await query.answer("Недоступно", show_alert=True)
        return
    if query.message is None:
        await query.answer()
        return
    await state.clear()
    today = datetime.now().date()
    rows = db.bookings_between(today, today + timedelta(days=2))
    await query.answer()
    await query.message.answer(
        render_schedule(rows, today),
        reply_markup=main_kb(query.from_user.id),
    )


@router.callback_query(F.data == "admin_cancel")
async def on_admin_cancel(query: CallbackQuery, state: FSMContext) -> None:
    if query.from_user.id not in ADMIN_IDS:
        await query.answer("Недоступно", show_alert=True)
        return
    if query.message is None:
        await query.answer()
        return
    await state.clear()
    await state.set_state(Admin.number)
    await query.answer()
    await query.message.answer("Номер записи:")


@router.message(Admin.number)
async def on_admin_number(message: Message, state: FSMContext) -> None:
    if message.from_user is None or message.from_user.id not in ADMIN_IDS:
        await state.clear()
        return
    raw = (message.text or "").strip().lstrip("№#").strip()
    if not raw.isdigit():
        await message.answer("Нужен номер записи.")
        return
    result = db.cancel_by_id(int(raw))
    await state.clear()
    text = {
        "ok": f"Запись №{int(raw)} отменена.",
        "already": f"Запись №{int(raw)} уже отменена.",
        "missing": "Запись не найдена.",
    }[result]
    await message.answer(text, reply_markup=main_kb(message.from_user.id))


@router.message()
async def fallback(message: Message) -> None:
    await message.answer("Нажмите /start, чтобы записаться.")


async def main() -> None:
    if not TOKEN:
        raise SystemExit(
            "BOT_TOKEN is empty. Copy .env.example to .env and paste the token from BotFather."
        )
    db.init()
    bot = Bot(TOKEN)
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)
    await bot.set_my_commands([BotCommand(command="start", description="Услуги и запись")])
    # Если этот токен раньше работал через вебхук, без этого long polling молчит.
    await bot.delete_webhook(drop_pending_updates=False)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
