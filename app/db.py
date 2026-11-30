"""SQLite-хранилище. Один процесс, одно соединение, WAL.

Номер заказа = InvId в Robokassa (orders.id, AUTOINCREMENT). Стартовое значение
задаётся RK_INV_ID_START, чтобы не пересечься с номерами, которые магазин мог
использовать раньше (InvId должен быть уникальным для каждой оплаты).
"""
from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    tg_id        INTEGER PRIMARY KEY,
    username     TEXT,
    first_name   TEXT,
    created_at   REAL NOT NULL,
    last_seen_at REAL NOT NULL,
    blocked      INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS leads (
    tg_id       INTEGER NOT NULL,
    product_key TEXT NOT NULL,
    created_at  REAL NOT NULL,
    magnet_sent INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (tg_id, product_key)
);

CREATE TABLE IF NOT EXISTS scheduled (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    tg_id       INTEGER NOT NULL,
    product_key TEXT NOT NULL,
    kind        TEXT NOT NULL,          -- followup | upsell_reminder | care | release
    step        INTEGER NOT NULL DEFAULT 0,
    ref_id      INTEGER,                -- offers.id для upsell_reminder
    due_at      REAL NOT NULL,
    status      TEXT NOT NULL DEFAULT 'pending',  -- pending|sent|skipped|superseded|cancelled|failed
    created_at  REAL NOT NULL,
    done_at     REAL,
    UNIQUE (tg_id, product_key, kind, step)
);
CREATE INDEX IF NOT EXISTS ix_scheduled_due ON scheduled(status, due_at);

CREATE TABLE IF NOT EXISTS orders (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,   -- = InvId
    tg_id             INTEGER NOT NULL,
    product_key       TEXT NOT NULL,     -- основной продукт (для upsell — предложенный)
    items             TEXT NOT NULL,     -- ключи продуктов к выдаче через запятую
    kind              TEXT NOT NULL,     -- single | bundle | upsell
    amount            TEXT NOT NULL,     -- сумма заказа, Decimal строкой
    base_amount       TEXT NOT NULL,     -- цена основного продукта отдельно
    offer_id          INTEGER,
    is_test           INTEGER NOT NULL,
    status            TEXT NOT NULL DEFAULT 'new',   -- new | paid
    created_at        REAL NOT NULL,
    paid_at           REAL,
    out_sum_received  TEXT,
    fee               TEXT,
    payment_method    TEXT,
    delivered_at      REAL,
    delivery_attempts INTEGER NOT NULL DEFAULT 0,
    last_error        TEXT
);
CREATE INDEX IF NOT EXISTS ix_orders_user ON orders(tg_id, status);

CREATE TABLE IF NOT EXISTS offers (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    tg_id           INTEGER NOT NULL,
    product_key     TEXT NOT NULL,       -- какой продукт предложили
    price           TEXT NOT NULL,
    source_order_id INTEGER NOT NULL,
    created_at      REAL NOT NULL,
    expires_at      REAL NOT NULL,
    status          TEXT NOT NULL DEFAULT 'shown',   -- shown | accepted
    UNIQUE (tg_id, product_key)
);

CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    tg_id       INTEGER,
    product_key TEXT,
    event       TEXT NOT NULL,
    created_at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_events ON events(event, product_key);
CREATE INDEX IF NOT EXISTS ix_events_tg ON events(tg_id);

CREATE TABLE IF NOT EXISTS care_optout (
    tg_id       INTEGER NOT NULL,
    product_key TEXT NOT NULL,
    created_at  REAL NOT NULL,
    PRIMARY KEY (tg_id, product_key)
);

CREATE TABLE IF NOT EXISTS file_cache (
    path    TEXT PRIMARY KEY,
    size    INTEGER NOT NULL,
    mtime   REAL NOT NULL,
    file_id TEXT NOT NULL
);

-- Самотест в боте (products.<ключ>.quiz): одна строка на человека и продукт.
-- Миграция — этот же CREATE TABLE IF NOT EXISTS: на рабочей базе таблица появится при первом запуске новой версии.
CREATE TABLE IF NOT EXISTS quiz (
    tg_id       INTEGER NOT NULL,
    product_key TEXT NOT NULL,
    answers     TEXT NOT NULL DEFAULT '',   -- баллы по порядку вопросов, по цифре на ответ: '0121…'
    step        INTEGER NOT NULL DEFAULT 0, -- сколько вопросов отвечено = номер текущего вопроса с 0
    started_at  REAL NOT NULL,
    updated_at  REAL NOT NULL,
    finished_at REAL,                       -- ответил на все вопросы
    result      TEXT,                       -- ключ типа (при ничьей — после выбора)
    tie         TEXT,                       -- типы вровень через запятую (ничья), иначе NULL
    msg_id      INTEGER,                    -- сообщение с текущим вопросом (его и меняем)
    PRIMARY KEY (tg_id, product_key)
);
"""


@dataclass
class Order:
    id: int
    tg_id: int
    product_key: str
    items: list[str]
    kind: str
    amount: Decimal
    base_amount: Decimal
    offer_id: int | None
    is_test: bool
    status: str
    created_at: float
    paid_at: float | None
    delivered_at: float | None
    delivery_attempts: int

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> "Order":
        return cls(
            id=r["id"],
            tg_id=r["tg_id"],
            product_key=r["product_key"],
            items=[x for x in r["items"].split(",") if x],
            kind=r["kind"],
            amount=Decimal(r["amount"]),
            base_amount=Decimal(r["base_amount"]),
            offer_id=r["offer_id"],
            is_test=bool(r["is_test"]),
            status=r["status"],
            created_at=r["created_at"],
            paid_at=r["paid_at"],
            delivered_at=r["delivered_at"],
            delivery_attempts=r["delivery_attempts"],
        )


@dataclass
class Offer:
    id: int
    tg_id: int
    product_key: str
    price: Decimal
    source_order_id: int
    created_at: float
    expires_at: float
    status: str

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> "Offer":
        return cls(
            id=r["id"], tg_id=r["tg_id"], product_key=r["product_key"], price=Decimal(r["price"]),
            source_order_id=r["source_order_id"], created_at=r["created_at"],
            expires_at=r["expires_at"], status=r["status"],
        )


class DB:
    def __init__(self, path: Path | str, inv_id_start: int = 100000):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.executescript(SCHEMA)
        # стартовый номер заказа (InvId)
        start = max(1, int(inv_id_start))
        exists = self.conn.execute("SELECT 1 FROM sqlite_sequence WHERE name='orders'").fetchone()
        if not exists:
            self.conn.execute("INSERT INTO sqlite_sequence(name, seq) VALUES ('orders', ?)", (start - 1,))

    def close(self) -> None:
        self.conn.close()

    def q(self, sql: str, args: Iterable[Any] = ()) -> list[sqlite3.Row]:
        return self.conn.execute(sql, tuple(args)).fetchall()

    def one(self, sql: str, args: Iterable[Any] = ()) -> sqlite3.Row | None:
        return self.conn.execute(sql, tuple(args)).fetchone()

    def ex(self, sql: str, args: Iterable[Any] = ()) -> sqlite3.Cursor:
        return self.conn.execute(sql, tuple(args))

    # ------------------------------------------------------------ users / leads
    def upsert_user(self, tg_id: int, username: str | None, first_name: str | None, now: float) -> None:
        self.ex(
            """INSERT INTO users(tg_id, username, first_name, created_at, last_seen_at, blocked)
               VALUES (?,?,?,?,?,0)
               ON CONFLICT(tg_id) DO UPDATE SET username=excluded.username,
                   first_name=excluded.first_name, last_seen_at=excluded.last_seen_at, blocked=0""",
            (tg_id, username, first_name, now, now),
        )

    def set_blocked(self, tg_id: int, blocked: bool = True) -> None:
        now = time.time()
        self.ex(
            """INSERT INTO users(tg_id, created_at, last_seen_at, blocked) VALUES (?,?,?,?)
               ON CONFLICT(tg_id) DO UPDATE SET blocked=excluded.blocked""",
            (tg_id, now, now, 1 if blocked else 0),
        )

    def is_blocked(self, tg_id: int) -> bool:
        r = self.one("SELECT blocked FROM users WHERE tg_id=?", (tg_id,))
        return bool(r and r["blocked"])

    def get_user(self, tg_id: int) -> sqlite3.Row | None:
        return self.one("SELECT * FROM users WHERE tg_id=?", (tg_id,))

    def add_lead(self, tg_id: int, product_key: str, now: float) -> bool:
        """True, если это новый лид по продукту."""
        cur = self.ex(
            "INSERT OR IGNORE INTO leads(tg_id, product_key, created_at) VALUES (?,?,?)",
            (tg_id, product_key, now),
        )
        return cur.rowcount == 1

    def mark_magnet_sent(self, tg_id: int, product_key: str) -> None:
        self.ex("UPDATE leads SET magnet_sent=1 WHERE tg_id=? AND product_key=?", (tg_id, product_key))

    def log_event(self, tg_id: int | None, product_key: str | None, event: str, now: float) -> None:
        self.ex(
            "INSERT INTO events(tg_id, product_key, event, created_at) VALUES (?,?,?,?)",
            (tg_id, product_key, event, now),
        )

    def has_event(self, tg_id: int, product_key: str, event: str) -> bool:
        """Было ли у человека такое событие по продукту (например, альбом превью уже показан)."""
        return self.one("SELECT 1 FROM events WHERE tg_id=? AND product_key=? AND event=? LIMIT 1",
                        (tg_id, product_key, event)) is not None

    def last_event_at(self, tg_id: int, event: str) -> float | None:
        """Когда у человека последний раз было событие (для антиспама ответов)."""
        r = self.one("SELECT MAX(created_at) m FROM events WHERE tg_id=? AND event=?", (tg_id, event))
        return r["m"] if r and r["m"] is not None else None

    # ------------------------------------------------------------ scheduled
    def schedule(self, tg_id: int, product_key: str, kind: str, step: int, due_at: float,
                 now: float, ref_id: int | None = None) -> bool:
        cur = self.ex(
            """INSERT OR IGNORE INTO scheduled(tg_id, product_key, kind, step, ref_id, due_at, created_at)
               VALUES (?,?,?,?,?,?,?)""",
            (tg_id, product_key, kind, step, ref_id, due_at, now),
        )
        return cur.rowcount == 1

    def due_jobs(self, now: float, limit: int = 50) -> list[sqlite3.Row]:
        return self.q(
            "SELECT * FROM scheduled WHERE status='pending' AND due_at<=? ORDER BY due_at, id LIMIT ?",
            (now, limit),
        )

    def finish_job(self, job_id: int, status: str, now: float) -> None:
        self.ex("UPDATE scheduled SET status=?, done_at=? WHERE id=?", (status, now, job_id))

    def reschedule(self, job_id: int, due_at: float) -> None:
        self.ex("UPDATE scheduled SET due_at=? WHERE id=? AND status='pending'", (due_at, job_id))

    def has_pending_until(self, tg_id: int, product_key: str, kind: str, until: float, exclude_id: int) -> bool:
        return self.one(
            """SELECT 1 FROM scheduled WHERE tg_id=? AND product_key=? AND kind=? AND status='pending'
               AND id<>? AND due_at<=?""",
            (tg_id, product_key, kind, exclude_id, until),
        ) is not None

    def last_care_sent(self, tg_id: int) -> float | None:
        r = self.one(
            "SELECT MAX(done_at) m FROM scheduled WHERE tg_id=? AND kind IN ('care','release') AND status='sent'",
            (tg_id,),
        )
        return r["m"] if r and r["m"] is not None else None

    # ------------------------------------------------------------ care opt-out
    def set_care_optout(self, tg_id: int, product_key: str, now: float) -> None:
        self.ex("INSERT OR IGNORE INTO care_optout(tg_id, product_key, created_at) VALUES (?,?,?)",
                (tg_id, product_key, now))

    def is_care_optout(self, tg_id: int, product_key: str) -> bool:
        return self.one("SELECT 1 FROM care_optout WHERE tg_id=? AND product_key=?",
                        (tg_id, product_key)) is not None

    def buyers_of(self, product_key: str) -> list[int]:
        out: list[int] = []
        for r in self.q("SELECT tg_id, items FROM orders WHERE status='paid' ORDER BY id"):
            if product_key in r["items"].split(",") and r["tg_id"] not in out:
                out.append(r["tg_id"])
        return out

    def cancel_jobs(self, tg_id: int, product_key: str, kind: str | None = None, now: float = 0) -> int:
        sql = "UPDATE scheduled SET status='cancelled', done_at=? WHERE tg_id=? AND product_key=? AND status='pending'"
        args: list[Any] = [now or time.time(), tg_id, product_key]
        if kind:
            sql += " AND kind=?"
            args.append(kind)
        return self.ex(sql, args).rowcount

    # ------------------------------------------------------------ orders
    def create_order(self, *, tg_id: int, product_key: str, items: list[str], kind: str,
                     amount: Decimal, base_amount: Decimal, is_test: bool, now: float,
                     offer_id: int | None = None) -> Order:
        cur = self.ex(
            """INSERT INTO orders(tg_id, product_key, items, kind, amount, base_amount, offer_id,
                                  is_test, created_at)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (tg_id, product_key, ",".join(items), kind, str(amount), str(base_amount), offer_id,
             1 if is_test else 0, now),
        )
        order = self.get_order(int(cur.lastrowid))
        assert order is not None
        return order

    def get_order(self, order_id: int) -> Order | None:
        r = self.one("SELECT * FROM orders WHERE id=?", (order_id,))
        return Order.from_row(r) if r else None

    def mark_paid(self, order_id: int, now: float, out_sum: str, fee: str | None,
                  payment_method: str | None) -> bool:
        """Атомарно переводит заказ в paid. True — если перевели сейчас (а не повтор)."""
        cur = self.ex(
            """UPDATE orders SET status='paid', paid_at=?, out_sum_received=?, fee=?, payment_method=?
               WHERE id=? AND status='new'""",
            (now, out_sum, fee, payment_method, order_id),
        )
        return cur.rowcount == 1

    def mark_delivered(self, order_id: int, now: float) -> None:
        self.ex("UPDATE orders SET delivered_at=?, last_error=NULL WHERE id=?", (now, order_id))

    def mark_delivery_failed(self, order_id: int, error: str, count: bool = True) -> None:
        """count=False — сбой из-за недоступности Telegram: попытку не засчитываем, бот будет
        повторять выдачу, пока связь не вернётся (иначе после 5 попыток заказ «застревал»)."""
        self.ex(
            "UPDATE orders SET delivery_attempts=delivery_attempts+?, last_error=? WHERE id=?",
            (1 if count else 0, error[:500], order_id),
        )

    def undelivered_paid(self, max_attempts: int) -> list[Order]:
        rows = self.q(
            """SELECT * FROM orders WHERE status='paid' AND delivered_at IS NULL
               AND delivery_attempts < ? ORDER BY id""",
            (max_attempts,),
        )
        return [Order.from_row(r) for r in rows]

    def paid_orders_of(self, tg_id: int) -> list[Order]:
        rows = self.q("SELECT * FROM orders WHERE tg_id=? AND status='paid' ORDER BY id", (tg_id,))
        return [Order.from_row(r) for r in rows]

    def owned_products(self, tg_id: int) -> set[str]:
        owned: set[str] = set()
        for o in self.paid_orders_of(tg_id):
            owned.update(o.items)
        return owned

    # ------------------------------------------------------------ offers
    def create_offer(self, *, tg_id: int, product_key: str, price: Decimal, source_order_id: int,
                     now: float, expires_at: float) -> Offer | None:
        """None — если этому человеку этот продукт уже предлагали (показываем один раз)."""
        cur = self.ex(
            """INSERT OR IGNORE INTO offers(tg_id, product_key, price, source_order_id, created_at, expires_at)
               VALUES (?,?,?,?,?,?)""",
            (tg_id, product_key, str(price), source_order_id, now, expires_at),
        )
        if cur.rowcount != 1:
            return None
        return self.get_offer(int(cur.lastrowid))

    def get_offer(self, offer_id: int) -> Offer | None:
        r = self.one("SELECT * FROM offers WHERE id=?", (offer_id,))
        return Offer.from_row(r) if r else None

    def accept_offer(self, offer_id: int) -> None:
        self.ex("UPDATE offers SET status='accepted' WHERE id=?", (offer_id,))

    # ------------------------------------------------------------ самотест (quiz)
    def get_quiz(self, tg_id: int, product_key: str) -> sqlite3.Row | None:
        return self.one("SELECT * FROM quiz WHERE tg_id=? AND product_key=?", (tg_id, product_key))

    def start_quiz(self, tg_id: int, product_key: str, now: float) -> bool:
        """True — тест начат сейчас (строки не было)."""
        cur = self.ex("INSERT OR IGNORE INTO quiz(tg_id, product_key, started_at, updated_at) VALUES (?,?,?,?)",
                      (tg_id, product_key, now, now))
        return cur.rowcount == 1

    def quiz_answer(self, tg_id: int, product_key: str, step: int, value: int, now: float) -> bool:
        """Записать ответ на вопрос step. Атомарно: только если человек сейчас именно на этом шаге —
        повторное нажатие старой кнопки и двойной клик ничего не меняют (False)."""
        cur = self.ex(
            """UPDATE quiz SET answers=answers || ?, step=step+1, updated_at=?
               WHERE tg_id=? AND product_key=? AND step=? AND finished_at IS NULL""",
            (str(int(value)), now, tg_id, product_key, step),
        )
        return cur.rowcount == 1

    def quiz_finish(self, tg_id: int, product_key: str, now: float, result: str | None, tie: str | None) -> None:
        self.ex("UPDATE quiz SET finished_at=?, result=?, tie=?, updated_at=? WHERE tg_id=? AND product_key=?",
                (now, result, tie, now, tg_id, product_key))

    def quiz_pick(self, tg_id: int, product_key: str, result: str, now: float) -> bool:
        """Выбор типа при ничьей — один раз (повторное нажатие → False)."""
        cur = self.ex(
            """UPDATE quiz SET result=?, updated_at=? WHERE tg_id=? AND product_key=?
               AND finished_at IS NOT NULL AND result IS NULL AND tie IS NOT NULL""",
            (result, now, tg_id, product_key),
        )
        return cur.rowcount == 1

    def quiz_set_msg(self, tg_id: int, product_key: str, msg_id: int | None, now: float) -> None:
        self.ex("UPDATE quiz SET msg_id=?, updated_at=? WHERE tg_id=? AND product_key=?",
                (msg_id, now, tg_id, product_key))

    def quizzes_of(self, tg_id: int) -> list[sqlite3.Row]:
        """Тесты человека, последний тронутый — первым (для ответа словом «да» / «нет»)."""
        return self.q("SELECT * FROM quiz WHERE tg_id=? ORDER BY updated_at DESC", (tg_id,))

    # ------------------------------------------------------------ file cache
    def get_file_id(self, path: str, size: int, mtime: float) -> str | None:
        r = self.one("SELECT file_id FROM file_cache WHERE path=? AND size=? AND mtime=?", (path, size, mtime))
        return r["file_id"] if r else None

    def put_file_id(self, path: str, size: int, mtime: float, file_id: str) -> None:
        self.ex(
            "INSERT OR REPLACE INTO file_cache(path, size, mtime, file_id) VALUES (?,?,?,?)",
            (path, size, mtime, file_id),
        )

    def drop_file_id(self, path: str) -> None:
        self.ex("DELETE FROM file_cache WHERE path=?", (path,))
