"""Записи в SQLite. Файл bookings.db лежит рядом и не удаляется при новом запуске."""

import sqlite3
from datetime import date, datetime, time, timedelta
from pathlib import Path

DB_PATH = Path(__file__).with_name("bookings.db")
DT_FMT = "%Y-%m-%d %H:%M"


def connect() -> sqlite3.Connection:
    # None: обычный запрос сохраняется сразу, а общая транзакция только в create_booking.
    conn = sqlite3.connect(DB_PATH, timeout=5, isolation_level=None)
    conn.row_factory = sqlite3.Row
    return conn


def _read(sql: str, params: tuple = ()) -> list[dict]:
    conn = connect()
    try:
        rows = conn.execute(sql, params).fetchall()
        return [{key: row[key] for key in row.keys()} for row in rows]
    finally:
        conn.close()


def _stamp(value: datetime) -> str:
    return value.strftime(DT_FMT)


def init() -> None:
    conn = connect()
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS bookings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                phone TEXT NOT NULL,
                service TEXT NOT NULL,
                start TEXT NOT NULL,
                end TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('booked', 'cancelled')),
                created_at TEXT NOT NULL
            )
            """
        )
    finally:
        conn.close()


def create_booking(
    user_id: int,
    name: str,
    phone: str,
    service: str,
    start: datetime,
    end: datetime,
) -> int | None:
    """Сохраняет запись и возвращает её номер. None — это время уже занято."""
    start_s, end_s = _stamp(start), _stamp(end)
    conn = connect()
    try:
        # Блокировка до проверки, чтобы два клиента не взяли один и тот же час.
        conn.execute("BEGIN IMMEDIATE")
        taken = conn.execute(
            """
            SELECT 1 FROM bookings
            WHERE status = 'booked' AND start < ? AND end > ?
            LIMIT 1
            """,
            (end_s, start_s),
        ).fetchone()
        if taken:
            conn.rollback()
            return None
        cur = conn.execute(
            """
            INSERT INTO bookings
                (user_id, name, phone, service, start, end, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, 'booked', ?)
            """,
            (
                user_id,
                name,
                phone,
                service,
                start_s,
                end_s,
                datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            ),
        )
        booking_id = int(cur.lastrowid)
        conn.commit()
        return booking_id
    finally:
        conn.close()


def busy_on(day: date) -> list[tuple[datetime, datetime]]:
    lo = datetime.combine(day, time.min)
    hi = lo + timedelta(days=1)
    rows = _read(
        """
        SELECT start, end FROM bookings
        WHERE status = 'booked' AND start >= ? AND start < ?
        """,
        (_stamp(lo), _stamp(hi)),
    )
    return [
        (datetime.strptime(row["start"], DT_FMT), datetime.strptime(row["end"], DT_FMT))
        for row in rows
    ]


def active_bookings(user_id: int, now: datetime) -> list[dict]:
    return _read(
        """
        SELECT * FROM bookings
        WHERE user_id = ? AND status = 'booked' AND end > ?
        ORDER BY start
        """,
        (user_id, _stamp(now)),
    )


def bookings_between(first_day: date, last_day: date) -> list[dict]:
    """Записи со статусом booked, у которых начало попадает в [first_day, last_day)."""
    lo = datetime.combine(first_day, time.min)
    hi = datetime.combine(last_day, time.min)
    return _read(
        """
        SELECT * FROM bookings
        WHERE status = 'booked' AND start >= ? AND start < ?
        ORDER BY start
        """,
        (_stamp(lo), _stamp(hi)),
    )


def cancel_for_user(booking_id: int, user_id: int, now: datetime) -> bool:
    conn = connect()
    try:
        cur = conn.execute(
            """
            UPDATE bookings
            SET status = 'cancelled'
            WHERE id = ? AND user_id = ? AND status = 'booked' AND end > ?
            """,
            (booking_id, user_id, _stamp(now)),
        )
        return cur.rowcount == 1
    finally:
        conn.close()


def cancel_by_id(booking_id: int) -> str:
    conn = connect()
    try:
        row = conn.execute(
            "SELECT status FROM bookings WHERE id = ?",
            (booking_id,),
        ).fetchone()
        if row is None:
            return "missing"
        if row["status"] != "booked":
            return "already"
        conn.execute(
            "UPDATE bookings SET status = 'cancelled' WHERE id = ? AND status = 'booked'",
            (booking_id,),
        )
        return "ok"
    finally:
        conn.close()
