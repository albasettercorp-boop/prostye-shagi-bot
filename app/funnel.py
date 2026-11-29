"""Логика воронки: лид-магнит, дожимы, оплата, выдача, доп. продажи, статистика.

Модуль не зависит от aiogram: отправка сообщений идёт через интерфейс Messenger,
поэтому всё здесь проверяется тестами без Telegram.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Awaitable, Callable, Mapping, Protocol
from zoneinfo import ZoneInfo

from . import robokassa as rk
from .config import Catalog, FileSpec, Product, Settings
from .db import DB, Order

log = logging.getLogger(__name__)

MAX_DELIVERY_ATTEMPTS = 5
SALE_NOTE_DAYS = 7  # за сколько дней до sale_until дожимы получают строку «продажи до …»
CONSENT_REPEAT_SEC = 60  # повторное «Получить файл» в течение минуты — двойное нажатие, самотест не дублируем

# Событие «ответили человеку без ссылки на продукт» — по нему же считаем антиспам и /stats
NO_LINK_EVENT = "no_link_reply"
DEFAULT_NO_LINK = ("Привет! Бесплатные файлы приходят по ссылке из ролика или из шапки профиля — "
                   "просто перейди по ней, и файл сразу будет здесь.")
DEFAULT_COMING_SOON = "Скоро будет! «{title}» мы как раз доделываем — загляни сюда чуть позже."

# ------------------------------------------------------------------ messenger


@dataclass
class Button:
    text: str
    url: str | None = None
    callback: str | None = None


Keyboard = list[list[Button]]

OK = "ok"
BLOCKED = "blocked"
ERROR = "error"
PENDING = "pending"  # задача перенесена планировщиком, остаётся в очереди


class Messenger(Protocol):
    async def send_text(self, tg_id: int, text: str, keyboard: Keyboard | None = None) -> str: ...

    async def send_file(self, tg_id: int, spec: FileSpec, caption: str = "",
                        keyboard: Keyboard | None = None) -> str: ...


# ------------------------------------------------------------------ helpers


def rub(amount: Decimal | int) -> str:
    d = Decimal(str(amount))
    if d == d.to_integral_value():
        s = f"{int(d):,}".replace(",", " ")
    else:
        s = f"{d:,.2f}".replace(",", " ")
    return f"{s} ₽"


def in_quiet(hour: int, quiet: tuple[int, int]) -> bool:
    start, end = quiet
    if start > end:  # окно через полночь, например 23-9
        return hour >= start or hour < end
    return start <= hour < end


def shift_out_of_quiet(ts: float, tz: ZoneInfo, quiet: tuple[int, int] | None) -> float:
    """Если момент попадает в «тихие часы», переносим на их конец (например, на 9:00)."""
    if not quiet:
        return ts
    dt = datetime.fromtimestamp(ts, tz)
    if not in_quiet(dt.hour, quiet):
        return ts
    target = dt.replace(hour=quiet[1], minute=0, second=0, microsecond=0)
    if target <= dt:
        target += timedelta(days=1)
    return target.timestamp()


@dataclass
class PayDecision:
    action: str                 # redirect | page
    url: str = ""
    page: str = ""              # invalid | closed | owned | expired | error
    product: Product | None = None
    order: Order | None = None


# ------------------------------------------------------------------ funnel


class Funnel:
    def __init__(self, settings: Settings, catalog: Catalog, db: DB, messenger: Messenger,
                 clock: Callable[[], float] = time.time):
        self.s = settings
        self.catalog = catalog
        self.db = db
        self.m = messenger
        self.clock = clock
        self.tz = ZoneInfo(settings.timezone)
        self._tasks: set[asyncio.Task] = set()
        self._locks: dict[int, asyncio.Lock] = {}
        self._consent_locks: dict[tuple[int, str], asyncio.Lock] = {}

    # ---------------------------------------------------------- utils
    def now(self) -> float:
        return self.clock()

    def today(self) -> date:
        return datetime.fromtimestamp(self.now(), self.tz).date()

    def fmt_time(self, ts: float) -> str:
        dt = datetime.fromtimestamp(ts, self.tz)
        return dt.strftime("%d.%m в %H:%M") + (" (МСК)" if self.s.timezone == "Europe/Moscow" else "")

    def spawn(self, coro: Awaitable) -> None:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def drain(self) -> None:
        """Дождаться фоновых задач (для тестов и корректной остановки)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)
            # Python 3.12+: gather по уже завершённым задачам завершается сразу, не уступая цикл, и
            # done-callback (discard) не успевает убрать задачу из _tasks — без этой строки вечный цикл.
            await asyncio.sleep(0)

    def common(self, name: str, **fmt) -> str:
        base = dict(
            bot_name=self.catalog.bot_name, offer_url=self.s.offer_url, privacy_url=self.s.privacy_url,
            support=self.s.support_contact or self.catalog.support or "—",
        )
        base.update(fmt)
        return self.catalog.common_text(name, **base)

    def ptext(self, product: Product, name: str, **fmt) -> str:
        """Текст продукта (welcome, pay_screen, thanks…). Кроме своих переменных в нём работают общие
        {bot_name} {offer_url} {privacy_url} {support} и {title} {short} {price} — как обещает шапка
        products.yaml. Раньше передавались только «свои», и, например, {offer_url} в pay_screen ломал
        весь текст: покупатель видел «{price}» вместо цены."""
        base = dict(
            bot_name=self.catalog.bot_name, offer_url=self.s.offer_url, privacy_url=self.s.privacy_url,
            support=self.s.support_contact or self.catalog.support or "—",
            title=product.title, short=product.short, price=rub(product.price),
        )
        base.update(fmt)
        return product.text(name, **base)

    def user_seen(self, tg_id: int) -> None:
        """Человек сам что-то прислал или нажал — значит, бот не заблокирован. Иначе флаг «заблокировал»
        оставался после разблокировки (если человек не нажал /start), и напоминания ему молча не шли."""
        if self.db.is_blocked(tg_id):
            self.db.set_blocked(tg_id, False)

    async def notify_admins(self, text: str) -> None:
        for admin in self.s.admin_ids:
            try:
                await self.m.send_text(admin, text)
            except Exception:  # уведомление админу не должно ронять оплату
                log.exception("Не удалось уведомить админа %s", admin)

    def _send_result(self, tg_id: int, result: str) -> None:
        if result == BLOCKED:
            self.db.set_blocked(tg_id, True)

    # ---------------------------------------------------------- pay links
    def _link_sig(self, payload: str) -> str:
        return hmac.new(self.s.link_secret.encode(), payload.encode(), hashlib.sha256).hexdigest()[:24]

    def pay_link(self, kind: str, product_key: str, tg_id: int, offer_id: int = 0) -> str:
        """Короткая ссылка на наш сервер: /pay/<token>. Заказ и ссылка Robokassa
        создаются только в момент перехода, поэтому InvId всегда свежий."""
        payload = f"{kind}.{product_key}.{tg_id}.{offer_id}"
        return f"{self.s.public_base_url}/pay/{payload}.{self._link_sig(payload)}"

    def parse_token(self, token: str) -> tuple[str, str, int, int] | None:
        parts = token.split(".")
        if len(parts) != 5:
            return None
        kind, key, tg, offer, sig = parts
        payload = f"{kind}.{key}.{tg}.{offer}"
        if not hmac.compare_digest(sig, self._link_sig(payload)):
            return None
        if kind not in ("s", "b", "u"):
            return None
        try:
            return kind, key, int(tg), int(offer)
        except ValueError:
            return None

    def build_rk_url(self, order: Order, description: str) -> str:
        p1, _ = self.s.rk_passwords(order.is_test)
        receipt = None
        if self.s.rk_send_receipt:
            receipt = rk.make_receipt(description, order.amount, self.s.rk_receipt_tax, self.s.rk_receipt_sno)
        return rk.build_payment_url(
            merchant_login=self.s.rk_merchant_login,
            password1=p1,
            out_sum=order.amount,
            inv_id=order.id,
            description=description,
            shp={"Shp_kind": order.kind, "Shp_product": order.product_key, "Shp_tg": str(order.tg_id)},
            is_test=order.is_test,
            algo=self.s.rk_hash_algo,
            receipt=receipt,
            culture=self.s.rk_culture,
        )

    def open_pay_link(self, token: str) -> PayDecision:
        parsed = self.parse_token(token)
        if not parsed:
            return PayDecision("page", page="invalid")
        kind, key, tg_id, offer_id = parsed
        product = self.catalog.get(key)
        if not product:
            return PayDecision("page", page="invalid")
        owned = self.db.owned_products(tg_id)
        now = self.now()

        if kind == "u":
            offer = self.db.get_offer(offer_id)
            if not offer or offer.tg_id != tg_id or offer.product_key != key:
                return PayDecision("page", page="invalid", product=product)
            if key in owned:
                return PayDecision("page", page="owned", product=product)
            if now >= offer.expires_at:
                return PayDecision("page", page="expired", product=product)
            items, amount, desc = [key], offer.price, product.rk_description
            order_kind = "upsell"
        else:
            if not product.is_on_sale(self.today()):
                return PayDecision("page", page="closed", product=product)
            if key in owned:
                return PayDecision("page", page="owned", product=product)
            if kind == "b":
                b = product.bundle
                other = self.catalog.get(b.with_key) if b else None
                if not b or not other:
                    return PayDecision("page", page="invalid", product=product)
                if other.key in owned or not other.is_on_sale(self.today()):
                    # второй продукт уже есть — продаём только основной
                    kind = "s"
                else:
                    items, amount, desc = [key, other.key], b.price, b.rk_description
            if kind == "s":
                items, amount, desc = [key], product.price, product.rk_description
            order_kind = {"s": "single", "b": "bundle"}[kind]

        order = self.db.create_order(
            tg_id=tg_id, product_key=key, items=items, kind=order_kind, amount=amount,
            base_amount=product.price, is_test=self.s.rk_is_test, now=now,
            offer_id=offer_id if kind == "u" else None,
        )
        self.db.log_event(tg_id, key, f"pay_click_{order_kind}", now)
        try:
            url = self.build_rk_url(order, desc)
        except rk.RobokassaError:
            log.exception("Не удалось собрать ссылку Robokassa")
            return PayDecision("page", page="error", product=product)
        return PayDecision("redirect", url=url, product=product, order=order)

    # ---------------------------------------------------------- keyboards
    def pay_keyboard(self, tg_id: int, product: Product, owned: set[str] | None = None) -> Keyboard:
        owned = self.db.owned_products(tg_id) if owned is None else owned
        if product.key in owned or not product.is_on_sale(self.today()):
            return []
        rows: Keyboard = []
        bundle_other = None
        if product.bundle:
            other = self.catalog.get(product.bundle.with_key)
            if other and other.key not in owned and other.is_on_sale(self.today()):
                bundle_other = other
        single_tpl = "btn_single" if bundle_other else "btn_single_alone"
        rows.append([Button(
            self.common(single_tpl, short=product.short, price=rub(product.price))
            or f"Оплатить — {rub(product.price)}",
            url=self.pay_link("s", product.key, tg_id),
        )])
        if bundle_other and product.bundle:
            text = product.bundle.button or self.common(
                "btn_bundle", short=product.short, other=bundle_other.short, price=rub(product.bundle.price)
            )
            rows.append([Button(text, url=self.pay_link("b", product.key, tg_id))])
        return rows

    def menu_keyboard(self) -> Keyboard:
        today = self.today()
        return [
            [Button(p.short, callback=f"prod:{p.key}")]
            for p in self.catalog.products.values()
            if p.in_menu and p.is_on_sale(today)
        ]

    # ---------------------------------------------------------- bot entry points
    async def show_menu(self, tg_id: int) -> None:
        """Меню выбора продукта. Показывается только в режиме bot.start_mode: menu."""
        kb = self.menu_keyboard()
        await self.m.send_text(tg_id, self.common("menu") or "Выбери, что тебе интересно:", kb or None)

    async def show_entry(self, tg_id: int, from_text: bool = False) -> None:
        """Человек пришёл без ссылки на продукт: /start без параметра, неизвестный параметр,
        /files без покупок или произвольный текст (from_text=True).

        menu — как раньше: меню выбора продукта, на произвольный текст — /help.
        link — одно короткое сообщение «файлы приходят по ссылке из ролика или из шапки профиля»,
               без кнопок продуктов и без просьб что-то ввести. На произвольный текст — не чаще
               раза в bot.reply_cooldown_minutes на человека, остальное молча игнорируем.
               /start и /files отвечают всегда, но тоже отмечают время, чтобы следом за ними
               то же сообщение не пришло второй раз."""
        if self.catalog.start_mode == "menu":
            if from_text:
                await self.help(tg_id)
            else:
                await self.show_menu(tg_id)
            return
        now = self.now()
        if from_text:
            last = self.db.last_event_at(tg_id, NO_LINK_EVENT)
            if last is not None and now - last < self.catalog.reply_cooldown_minutes * 60:
                return
        # Отмечаем до отправки: между проверкой и записью нет await, поэтому два сообщения,
        # пришедшие одновременно, не получат два ответа.
        self.db.log_event(tg_id, None, NO_LINK_EVENT, now)
        res = await self.m.send_text(tg_id, self.common("start_no_link") or DEFAULT_NO_LINK)
        self._send_result(tg_id, res)

    async def start(self, tg_id: int, username: str | None, first_name: str | None,
                    payload: str | None) -> None:
        now = self.now()
        self.db.upsert_user(tg_id, username, first_name, now)
        product = self.catalog.get((payload or "").strip())
        if payload and not product:
            self.db.log_event(tg_id, None, f"start_unknown:{payload[:64]}", now)
        if not product:
            await self.show_entry(tg_id)
            return
        await self.open_product(tg_id, product.key)

    async def open_product(self, tg_id: int, key: str) -> None:
        product = self.catalog.get(key)
        if not product:
            await self.show_entry(tg_id)
            return
        now = self.now()
        owned = self.db.owned_products(tg_id)
        if key in owned:
            # Уже купил и снова перешёл по ссылке — сразу отдаём полный файл, без лишних шагов.
            self.db.log_event(tg_id, key, "start_owned", now)
            if key not in await self._deliver_pending(tg_id):
                await self._send_paid_file(tg_id, product)
            return
        if not product.is_on_sale(self.today()):
            await self._unavailable(tg_id, product, offer_menu=True)
            return
        is_new = self.db.add_lead(tg_id, key, now)
        self.db.log_event(tg_id, key, "start", now)
        lead = self.db.one("SELECT magnet_sent FROM leads WHERE tg_id=? AND product_key=?", (tg_id, key))
        if self.s.consent_mode == "click" and not (lead and lead["magnet_sent"]):
            await self.m.send_text(
                tg_id,
                (self.ptext(product, "welcome") + "\n\n" + self.common("consent_text")).strip(),
                [[Button(self.common("btn_consent") or "Получить файл", callback=f"get:{key}")]],
            )
            return
        await self.send_magnet(tg_id, product, first_time=is_new)

    async def _unavailable(self, tg_id: int, product: Product, offer_menu: bool = False) -> None:
        """Продукт сейчас нельзя получить. active: false — «скоро будет» (без лид-магнита и оплаты);
        прошёл sale_until — «продажи закрыты». Меню продуктов — только в режиме menu."""
        if not product.active:
            self.db.log_event(tg_id, product.key, "coming_soon", self.now())
            text = (self.ptext(product, "coming_soon")
                    or self.common("coming_soon", title=product.title)
                    or DEFAULT_COMING_SOON.format(title=product.title))
        else:
            text = self.ptext(product, "sale_closed") or self.common("sale_closed", title=product.title)
        res = await self.m.send_text(tg_id, text)
        self._send_result(tg_id, res)
        if offer_menu and self.catalog.start_mode == "menu":
            await self.show_menu(tg_id)

    async def _send_paid_file(self, tg_id: int, p: Product) -> str:
        """Платный файл купленного продукта (или «файл готовим», если PDF ещё нет)."""
        if p.paid.exists:
            res = await self.m.send_file(tg_id, p.paid, p.paid.caption)
            for extra in p.paid_extra:
                if res != OK:
                    break
                if extra.exists:
                    res = await self.m.send_file(tg_id, extra, extra.caption)
        else:
            res = await self.m.send_text(tg_id, self.common("file_missing_paid", title=p.title))
        self._send_result(tg_id, res)
        return res

    async def _deliver_pending(self, tg_id: int) -> set[str]:
        """Оплаченные, но ещё не выданные заказы человека (выдача идёт прямо сейчас или не удалась —
        например, бот был заблокирован) выдаём целиком через deliver_order: «спасибо», файлы, напоминания,
        уведомление админу. Отдельно файлы этих продуктов не шлём — иначе следом планировщик (или идущая
        выдача) пришлёт их второй раз. Возвращает ключи продуктов этих заказов."""
        keys: set[str] = set()
        for o in self.db.paid_orders_of(tg_id):
            if o.delivered_at is None:
                keys.update(o.items)
                await self.deliver_order(o.id)
        return keys

    async def consent_given(self, tg_id: int, key: str) -> None:
        product = self.catalog.get(key)
        if not product:
            return
        if not product.is_on_sale(self.today()):
            await self._unavailable(tg_id, product)
            return
        # aiogram обрабатывает апдейты параллельно: без замка двойное нажатие «Получить файл»
        # отправляло самотест дважды. Нажатие позже минуты — человек просит файл снова, присылаем.
        async with self._consent_locks.setdefault((tg_id, key), asyncio.Lock()):
            lead = self.db.one("SELECT magnet_sent FROM leads WHERE tg_id=? AND product_key=?", (tg_id, key))
            last = self.db.last_event_at(tg_id, "consent")
            if lead and lead["magnet_sent"] and last is not None and self.now() - last < CONSENT_REPEAT_SEC:
                return
            self.db.log_event(tg_id, key, "consent", self.now())
            await self.send_magnet(tg_id, product, first_time=True, skip_welcome=True)

    async def send_magnet(self, tg_id: int, product: Product, first_time: bool,
                          skip_welcome: bool = False) -> None:
        now = self.now()
        text = "" if skip_welcome else self.ptext(product, "welcome")
        if first_time and self.s.consent_mode == "notice" and (self.s.offer_url or self.s.privacy_url):
            notice = self.common("legal_notice")
            if notice:
                text = f"{text}\n\n{notice}".strip()
        if text:
            res = await self.m.send_text(tg_id, text)
            self._send_result(tg_id, res)
            if res == BLOCKED:
                return
        kb = [[Button(
            self.common("btn_more", short=product.short, price=rub(product.price)) or "Полная версия",
            callback=f"buy:{product.key}",
        )]]
        if product.lead_magnet and product.lead_magnet.exists:
            res = await self.m.send_file(tg_id, product.lead_magnet, product.lead_magnet.caption, kb)
        else:
            if product.lead_magnet:
                log.warning("Нет файла лид-магнита: %s", product.lead_magnet.path)
            res = await self.m.send_text(tg_id, self.common("file_missing") or "Файл скоро появится здесь.", kb)
        self._send_result(tg_id, res)
        if res == OK:
            self.db.mark_magnet_sent(tg_id, product.key)
        if first_time:
            self.schedule_followups(tg_id, product, now)

    def _local_ts(self, d: date, at: tuple[int, int]) -> float:
        return datetime(d.year, d.month, d.day, at[0], at[1], tzinfo=self.tz).timestamp()

    def followup_due(self, fu, lead_ts: float) -> float | None:
        """Момент дожима (до сдвига из тихих часов) или None, если этот шаг человеку не ставим."""
        lead_day = datetime.fromtimestamp(lead_ts, self.tz).date()
        if fu.on_date:
            if (fu.on_date - lead_day).days < fu.min_days_after_lead:
                return None  # дата слишком близко к лид-магниту или уже прошла — хватит цепочки
            return self._local_ts(fu.on_date, fu.at)
        if fu.day is not None:
            return self._local_ts(lead_day + timedelta(days=fu.day), fu.at)
        return lead_ts + fu.delay_minutes * 60

    def schedule_followups(self, tg_id: int, product: Product, now: float) -> None:
        for i, fu in enumerate(product.followups):
            due = self.followup_due(fu, now)
            if due is None or due <= now:
                continue
            due = shift_out_of_quiet(due, self.tz, self.s.quiet_hours)
            self.db.schedule(tg_id, product.key, "followup", i, due, now)

    def followup_text(self, product: Product, fu) -> str:
        """Текст дожима. Если у сезонного продукта до конца продаж ≤ SALE_NOTE_DAYS дней,
        добавляем строку о настоящем дедлайне (bot.texts.followup_sale_note) — если в самом
        тексте уже нет {sale_until}."""
        fmt = dict(title=product.title, short=product.short, price=rub(product.price), sale_until="")
        days_left = None
        if product.sale_until:
            fmt["sale_until"] = product.sale_until.strftime("%d.%m")
            days_left = (product.sale_until - self.today()).days
        text = self._fmt(fu.text, fmt)
        if days_left is not None and 0 <= days_left <= SALE_NOTE_DAYS and "{sale_until}" not in fu.text:
            note = self.common("followup_sale_note", **fmt)
            if note:
                text = f"{text.rstrip()}\n\n{note}"
        return text

    async def show_pay_screen(self, tg_id: int, key: str) -> None:
        product = self.catalog.get(key)
        if not product:
            return
        owned = self.db.owned_products(tg_id)
        if key in owned:
            await self.m.send_text(tg_id, self.common("already_owned", title=product.title))
            return
        kb = self.pay_keyboard(tg_id, product, owned)
        if not kb:
            await self._unavailable(tg_id, product)
            return
        self.db.log_event(tg_id, key, "pay_screen", self.now())
        text = self.ptext(product, "pay_screen") or self.common(
            "pay_screen", title=product.title, price=rub(product.price))
        await self.m.send_text(tg_id, text, kb)

    async def stop_reminders(self, tg_id: int, key: str) -> None:
        self.db.cancel_jobs(tg_id, key, "followup", self.now())
        self.db.log_event(tg_id, key, "stop_reminders", self.now())
        await self.m.send_text(tg_id, self.common("reminders_stopped") or "Хорошо, больше не напомню.")

    async def resend_files(self, tg_id: int) -> None:
        orders = self.db.paid_orders_of(tg_id)
        keys: list[str] = []
        for o in orders:
            for k in o.items:
                if k not in keys:
                    keys.append(k)
        if not keys:
            await self.m.send_text(tg_id, self.common("no_purchases") or "Покупок пока нет.")
            await self.show_entry(tg_id)
            return
        self.db.log_event(tg_id, None, "resend_files", self.now())
        pending = await self._deliver_pending(tg_id)
        for k in keys:
            p = self.catalog.get(k)
            if not p or k in pending:
                continue
            if await self._send_paid_file(tg_id, p) == BLOCKED:
                return

    async def help(self, tg_id: int) -> None:
        await self.m.send_text(tg_id, self.common("help"))

    # ---------------------------------------------------------- Robokassa ResultURL
    def handle_result(self, params: Mapping[str, str]) -> tuple[int, str]:
        """Обработка уведомления Robokassa. Возвращает (HTTP-код, тело ответа).

        Только здесь заказ становится оплаченным. Выдача файлов — в фоне,
        чтобы быстро ответить Robokassa «OK{InvId}».
        """
        inv_raw = (params.get("InvId") or "").strip()
        try:
            inv_id = int(inv_raw)
        except ValueError:
            return 400, "bad InvId"
        order = self.db.get_order(inv_id)
        if not order:
            log.warning("ResultURL: неизвестный заказ %s", inv_raw)
            return 400, "unknown order"
        _, p2 = self.s.rk_passwords(order.is_test)
        if not rk.verify_result(params, p2, self.s.rk_hash_algo):
            log.warning("ResultURL: неверная подпись для заказа %s", inv_id)
            return 400, "bad sign"
        try:
            got_sum = Decimal(params.get("OutSum", ""))
        except InvalidOperation:
            return 400, "bad OutSum"
        if got_sum != order.amount:
            log.error("ResultURL: сумма %s не совпадает с заказом %s (%s)", got_sum, inv_id, order.amount)
            self.spawn(self.notify_admins(
                f"ВНИМАНИЕ: по заказу #{inv_id} пришла сумма {got_sum}, а ожидалась {order.amount}. "
                f"Файл не выдан, проверьте в кабинете Robokassa."))
            return 400, "amount mismatch"
        shp_tg = params.get("Shp_tg")
        shp_product = params.get("Shp_product")
        if (shp_tg is not None and shp_tg != str(order.tg_id)) or (
                shp_product is not None and shp_product != order.product_key):
            log.error("ResultURL: Shp_ не совпадают с заказом %s", inv_id)
            return 400, "shp mismatch"

        newly = self.db.mark_paid(inv_id, self.now(), params.get("OutSum", ""), params.get("Fee"),
                                  params.get("PaymentMethod") or params.get("IncCurrLabel"))
        if newly:
            log.info("Оплачен заказ %s (%s, %s)", inv_id, order.kind, order.amount)
            self.spawn(self.deliver_order(inv_id))
        return 200, f"OK{inv_id}"

    # ---------------------------------------------------------- delivery
    async def deliver_order(self, order_id: int) -> bool:
        lock = self._locks.setdefault(order_id, asyncio.Lock())
        async with lock:
            order = self.db.get_order(order_id)
            if not order or order.status != "paid" or order.delivered_at:
                return False
            first_attempt = order.delivery_attempts == 0
            main = self.catalog.get(order.product_key)
            title = main.title if main else order.product_key
            try:
                ok, error, missing = await self._send_purchase(order)
            except Exception as e:  # noqa: BLE001 — иначе заказ повторялся бы каждый проход планировщика
                # («Спасибо» снова и снова), без счётчика попыток и без уведомления админу
                log.exception("Сбой выдачи заказа %s", order_id)
                ok, error, missing = False, f"сбой отправки: {e!r}"[:300], []
            user = self.db.get_user(order.tg_id)
            uname = f"@{user['username']}" if user and user["username"] else "без username"
            kind_ru = {"single": "продукт", "bundle": "ПАКЕТ", "upsell": "РАЗОВОЕ ПРЕДЛОЖЕНИЕ"}.get(order.kind, order.kind)
            test = " [ТЕСТ]" if order.is_test else ""
            if ok:
                now = self.now()
                self.db.mark_delivered(order_id, now)
                for k in order.items:
                    self.db.cancel_jobs(order.tg_id, k, "followup", now)
                    self.db.cancel_jobs(order.tg_id, k, "upsell_reminder", now)
                if order.offer_id:
                    self.db.accept_offer(order.offer_id)
                self.schedule_care(order)
                items_ru = ", ".join(self.catalog.get(k).title if self.catalog.get(k) else k for k in order.items)
                status = "файлы выданы" if first_attempt else f"файлы выданы с попытки {order.delivery_attempts + 1}"
                if missing:
                    status = (f"ПЛАТНОГО ФАЙЛА НЕТ: {'; '.join(missing)}. Покупатель получил «оплата получена, "
                              f"файл готовим». Положите файл — человек получит его по /files")
                # доп. файлы (телефон, обои) раньше пропускались молча: покупатель не получал файл, админ не знал
                extra_missing = [str(x.path) for k in order.items if (p := self.catalog.get(k)) and p.paid.exists
                                 for x in p.paid_extra if not x.exists]
                if extra_missing:
                    status += (f". НЕТ ДОП. ФАЙЛА: {'; '.join(extra_missing)} — покупатель получил остальные; "
                               f"положите файл — человек получит его по /files")
                await self.notify_admins(
                    f"Оплата{test}: {rub(order.amount)} — {kind_ru}: {items_ru}\n"
                    f"Заказ #{order.id}, пользователь {order.tg_id} ({uname}), {status}.")
                if order.kind != "upsell":
                    await self.maybe_upsell(order)
                return True
            self.db.mark_delivery_failed(order_id, error)
            if first_attempt:
                await self.notify_admins(
                    f"Оплата{test}: {rub(order.amount)} — {kind_ru}: {title}\nЗаказ #{order.id}, пользователь "
                    f"{order.tg_id} ({uname}). ФАЙЛ НЕ ВЫДАН: {error}. Бот повторит попытку; "
                    f"если человек заблокировал бота — файл придёт по /files после разблокировки.")
            return False

    async def _send_purchase(self, order: Order) -> tuple[bool, str, list[str]]:
        """Сообщения покупателю после оплаты. Возвращает (успех, ошибка, пути отсутствующих PDF).

        «Спасибо, вот ваш файл» уходит, только если файл действительно отправляется.
        Если платного PDF нет — только «Оплата получена, файл готовим» (file_missing_paid).
        Пакет, где есть только один файл: «спасибо» этого продукта + его файл + «готовим» для второго."""
        main = self.catalog.get(order.product_key)
        products = [p for p in (self.catalog.get(k) for k in order.items) if p]
        ready = [p for p in products if p.paid.exists]
        missing = [p for p in products if not p.paid.exists]

        def fail(res: str) -> tuple[bool, str, list[str]]:
            self._send_result(order.tg_id, res)
            return False, "пользователь заблокировал бота" if res == BLOCKED else "ошибка Telegram", []

        if ready or not products:
            if len(ready) > 1:
                text = (self.ptext(main, "thanks_bundle") if main else "") or self.common("thanks_bundle")
            elif ready:
                text = self.ptext(ready[0], "thanks") or self.common("thanks")
            else:  # продукта уже нет в каталоге — просто благодарим
                text = self.common("thanks")
            res = await self.m.send_text(order.tg_id, text or "Спасибо за покупку!")
            if res != OK:
                return fail(res)
        for p in ready:
            for spec in [p.paid] + [x for x in p.paid_extra if x.exists]:
                res = await self.m.send_file(order.tg_id, spec, spec.caption)
                if res != OK:
                    return fail(res)
        for p in missing:
            log.error("Нет платного файла %s для заказа %s", p.paid.path, order.id)
            res = await self.m.send_text(order.tg_id, self.common("file_missing_paid", title=p.title)
                                         or f"Оплата получена, спасибо! Файл «{p.title}» скоро придёт по /files.")
            if res != OK:
                return fail(res)
        return True, "", [str(p.paid.path) for p in missing]

    async def maybe_upsell(self, order: Order) -> None:
        main = self.catalog.get(order.product_key)
        if not main or not main.upsell:
            return
        u = main.upsell
        target = self.catalog.get(u.product_key)
        if not target or not target.active:
            return
        if u.product_key in self.db.owned_products(order.tg_id):
            return  # уже купил — не показываем
        now = self.now()
        expires = now + u.valid_hours * 3600
        offer = self.db.create_offer(tg_id=order.tg_id, product_key=target.key, price=u.price,
                                     source_order_id=order.id, now=now, expires_at=expires)
        if not offer:
            return  # уже предлагали раньше — второй раз не показываем
        fmt = dict(title=target.title, short=target.short, price=rub(u.price), old_price=rub(target.price),
                   until=self.fmt_time(expires), hours=f"{u.valid_hours:g}")
        text = self._fmt(u.text, fmt) or self.common("upsell_default", **fmt)
        button = self._fmt(u.button, fmt) or self.common("btn_upsell", **fmt)
        kb = [[Button(button, url=self.pay_link("u", target.key, order.tg_id, offer.id))]]
        res = await self.m.send_text(order.tg_id, text, kb)
        self._send_result(order.tg_id, res)
        self.db.log_event(order.tg_id, target.key, "upsell_shown", now)
        if u.reminder_hours_before_end:
            due = shift_out_of_quiet(expires - u.reminder_hours_before_end * 3600, self.tz, self.s.quiet_hours)
            if now < due < expires - 15 * 60:
                self.db.schedule(order.tg_id, target.key, "upsell_reminder", 0, due, now, ref_id=offer.id)

    @staticmethod
    def _fmt(tpl: str, fmt: dict) -> str:
        if not tpl:
            return ""
        try:
            return tpl.format(**fmt)
        except (KeyError, IndexError, ValueError):
            return tpl

    # ---------------------------------------------------------- scheduler
    async def process_due(self) -> int:
        """Один проход планировщика: дожимы, напоминания, повторная выдача."""
        now = self.now()
        done = 0
        for job in self.db.due_jobs(now):
            status = await self._run_job(job, now)
            if status == PENDING:
                continue
            self.db.finish_job(job["id"], status, self.now())
            done += 1
        for order in self.db.undelivered_paid(MAX_DELIVERY_ATTEMPTS):
            # повторяем не чаще раза в 2 минуты
            if order.paid_at and now - order.paid_at < 120 * order.delivery_attempts:
                continue
            if self.db.is_blocked(order.tg_id) and order.delivery_attempts > 0:
                continue
            await self.deliver_order(order.id)
        return done

    async def _run_job(self, job, now: float) -> str:
        if job["kind"] in ("care", "release"):
            return await self._run_care(job, now)
        tg_id, key = job["tg_id"], job["product_key"]
        product = self.catalog.get(key)
        if not product or self.db.is_blocked(tg_id):
            return "skipped"
        owned = self.db.owned_products(tg_id)
        if key in owned:
            return "skipped"
        quiet = self.s.quiet_hours
        if quiet and job["kind"] in ("followup", "upsell_reminder") and in_quiet(
                datetime.fromtimestamp(now, self.tz).hour, quiet):
            # планировщик мог проснуться ночью (перезапуск, простой) — ждём конца тихих часов
            self.db.reschedule(job["id"], shift_out_of_quiet(now, self.tz, quiet))
            return PENDING
        if job["kind"] == "followup":
            if not product.is_on_sale(self.today()) or job["step"] >= len(product.followups):
                return "skipped"
            fu = product.followups[job["step"]]
            kb = self.pay_keyboard(tg_id, product, owned)
            if not kb:
                return "skipped"
            kb.append([Button(self.common("btn_stop") or "Не напоминать", callback=f"stop:{key}")])
            text = self.followup_text(product, fu)
            res = await self.m.send_text(tg_id, text, kb)
            self._send_result(tg_id, res)
            if res == OK:
                self.db.log_event(tg_id, key, f"followup_{job['step']}", now)
                return "sent"
            return "failed"
        if job["kind"] == "upsell_reminder":
            offer = self.db.get_offer(job["ref_id"]) if job["ref_id"] else None
            if not offer or offer.status != "shown" or now >= offer.expires_at:
                return "skipped"
            src = self.db.get_order(offer.source_order_id)
            src_product = self.catalog.get(src.product_key) if src else None
            u = src_product.upsell if src_product else None
            fmt = dict(title=product.title, short=product.short, price=rub(offer.price),
                       old_price=rub(product.price), until=self.fmt_time(offer.expires_at))
            text = self._fmt(u.reminder_text if u else "", fmt) or self.common("upsell_reminder_default", **fmt)
            button = self._fmt(u.button if u else "", fmt) or self.common("btn_upsell", **fmt)
            kb = [[Button(button, url=self.pay_link("u", key, tg_id, offer.id))]]
            res = await self.m.send_text(tg_id, text, kb)
            self._send_result(tg_id, res)
            if res == OK:
                self.db.log_event(tg_id, key, "upsell_reminder", now)
                return "sent"
            return "failed"
        return "skipped"

    # ---------------------------------------------------------- напоминания покупателям
    def _at_send_time(self, d: date) -> float:
        h, m = self.catalog.care_send_time
        return datetime(d.year, d.month, d.day, h, m, tzinfo=self.tz).timestamp()

    def schedule_care(self, order: Order) -> int:
        """Ставит напоминания покупателю по расписанию after_purchase каждого купленного продукта.
        Относительные — в send_time через N календарных дней; датированные — в send_time этой даты,
        если она позже покупки хотя бы на сутки. Относительное напоминание, попавшее на день
        обязательного (force) датированного, не ставится — в этот день уже есть сообщение."""
        base = order.paid_at or self.now()
        paid_day = datetime.fromtimestamp(base, self.tz).date()
        now = self.now()
        quiet = self.catalog.care_quiet_hours
        added = 0
        for key in order.items:
            p = self.catalog.get(key)
            if not p or not p.care or self.db.is_care_optout(order.tg_id, key):
                continue
            plan: list[tuple[int, date, bool]] = []  # (шаг, день, обязательное)
            # Купил раньше старта (например, в декабре) — дни считаются от старта: after_days=3 → 3-е число.
            base_day = (p.care_start - timedelta(days=1)) if p.care_start and paid_day < p.care_start else paid_day
            for i, step in enumerate(p.care):
                if step.on_date:
                    if self._at_send_time(step.on_date) < base + 24 * 3600:
                        continue  # дата уже прошла или слишком близко к покупке
                    plan.append((i, step.on_date, step.force))
                else:
                    plan.append((i, base_day + timedelta(days=step.after_days or 0), step.force))
            forced_days = {d for _, d, f in plan if f}
            for i, day, forced in plan:
                if not forced and day in forced_days:
                    continue
                due = shift_out_of_quiet(self._at_send_time(day), self.tz, quiet)
                if due > now and self.db.schedule(order.tg_id, key, "care", i, due, now):
                    added += 1
        return added

    async def _run_care(self, job, now: float) -> str:
        tg_id, key, kind = job["tg_id"], job["product_key"], job["kind"]
        p = self.catalog.get(key)
        if not p or self.db.is_blocked(tg_id) or self.db.is_care_optout(tg_id, key):
            return "skipped"
        if key not in self.db.owned_products(tg_id):
            return "skipped"
        quiet = self.catalog.care_quiet_hours
        if quiet and in_quiet(datetime.fromtimestamp(now, self.tz).hour, quiet):
            # планировщик мог проснуться ночью (например, после перезапуска) — ждём утра
            self.db.reschedule(job["id"], shift_out_of_quiet(now, self.tz, quiet))
            return PENDING
        if kind == "care":
            if job["step"] >= len(p.care):
                return "skipped"
            step = p.care[job["step"]]
            text, force = step.text, step.force
        else:
            if not p.release:
                return "skipped"
            text, force = p.release.text, p.release.force
        if not force:
            last = self.db.last_care_sent(tg_id)
            gap = self.catalog.care_min_gap_hours * 3600
            if last is not None and now - last < gap:
                new_due = shift_out_of_quiet(last + gap, self.tz, quiet)
                if kind == "care" and self.db.has_pending_until(tg_id, key, "care", new_due, job["id"]):
                    return "superseded"  # к новому сроку подойдёт следующее напоминание — это пропускаем
                self.db.reschedule(job["id"], new_due)
                return PENDING
        text = self._fmt(text, dict(title=p.title, short=p.short))
        kb = [[Button(self.common("btn_stop") or "Не напоминать", callback=f"carestop:{key}")]]
        if kind == "release" and p.release and p.release.send_file and p.paid.exists:
            res = await self.m.send_text(tg_id, text)
            if res == OK:
                res = await self.m.send_file(tg_id, p.paid, p.paid.caption, kb)
        else:
            res = await self.m.send_text(tg_id, text, kb)
        self._send_result(tg_id, res)
        if res == OK:
            self.db.log_event(tg_id, key, f"{kind}_{job['step']}", now)
            return "sent"
        return "failed"

    async def care_stop(self, tg_id: int, key: str) -> None:
        p = self.catalog.get(key)
        if not p:
            return
        now = self.now()
        self.db.set_care_optout(tg_id, key, now)
        self.db.cancel_jobs(tg_id, key, "care", now)
        self.db.cancel_jobs(tg_id, key, "release", now)
        self.db.log_event(tg_id, key, "care_stop", now)
        await self.m.send_text(tg_id, self.common("care_stopped", title=p.title)
                               or f"Хорошо, больше не напоминаю про «{p.title}».")

    def notify_release(self, key: str) -> dict:
        """Админ-команда /notify_release: ставит сообщение о выходе материалов всем покупателям.
        Повторный вызов по тому же продукту ничего не дублирует."""
        p = self.catalog.get(key)
        if not p or not p.release:
            raise ValueError(key)
        now = self.now()
        due = shift_out_of_quiet(now, self.tz, self.catalog.care_quiet_hours)
        res = {"queued": 0, "already": 0, "optout": 0, "blocked": 0, "due": due}
        for tg in self.db.buyers_of(key):
            if self.db.is_care_optout(tg, key):
                res["optout"] += 1
            elif self.db.is_blocked(tg):
                res["blocked"] += 1
            elif self.db.schedule(tg, key, "release", 0, due, now):
                res["queued"] += 1
            else:
                res["already"] += 1
        self.db.log_event(None, key, "notify_release", now)
        return res

    def notify_release_text(self, arg: str | None) -> str:
        key = (arg or "").strip().split()[0] if (arg or "").strip() else ""
        with_release = [k for k, p in self.catalog.products.items() if p.release]
        if not key or key not in with_release:
            return ("Использование: /notify_release <продукт>\n"
                    f"Продукты с текстом о выходе материалов: {', '.join(with_release) or 'нет'}")
        r = self.notify_release(key)
        when = "сейчас" if r["due"] <= self.now() + 1 else f"{self.fmt_time(r['due'])} (тихие часы)"
        return (f"Рассылка «{self.catalog.get(key).title}»: в очереди {r['queued']}, уже получали {r['already']}, "
                f"отказались от напоминаний {r['optout']}, заблокировали бота {r['blocked']}. Отправка: {when}.")

    async def handle_text(self, tg_id: int, username: str | None, first_name: str | None, text: str | None) -> None:
        """Обычное сообщение (текст, стикер, фото…). Если человек сам написал кодовое слово
        (СТАРТ, АНТИСЛИВ) — молча открываем продукт, как по ссылке. Писать слово бот нигде не предлагает.
        Остальное — show_entry(from_text=True): в режиме link короткое сообщение про ссылку
        не чаще раза в bot.reply_cooldown_minutes, в режиме menu — /help."""
        p = self.catalog.by_code_word(text)
        if p:
            self.db.log_event(tg_id, p.key, "code_word", self.now())
            await self.start(tg_id, username, first_name, p.key)
            return
        self.db.upsert_user(tg_id, username, first_name, self.now())  # пишет — значит, не заблокировал бота
        await self.show_entry(tg_id, from_text=True)

    # ---------------------------------------------------------- stats
    def stats_text(self, include_test: bool = False) -> str:
        now = self.now()
        week = now - 7 * 86400
        test_filter = "" if include_test else " AND is_test=0"
        lines = [f"Статистика «{self.catalog.bot_name}» (всё время / 7 дней)"]
        total_rev = Decimal(0)
        total_rev_w = Decimal(0)

        def cnt(sql: str, args=()) -> int:
            r = self.db.one(sql, args)
            return int(r[0] or 0) if r else 0

        def money(sql: str, args=()) -> Decimal:
            return sum((Decimal(r[0]) for r in self.db.q(sql, args)), Decimal(0))

        for key, p in self.catalog.products.items():
            leads = cnt("SELECT COUNT(*) FROM leads WHERE product_key=?", (key,))
            leads_w = cnt("SELECT COUNT(*) FROM leads WHERE product_key=? AND created_at>=?", (key, week))
            clicks = cnt("SELECT COUNT(DISTINCT tg_id) FROM events WHERE product_key=? AND event LIKE 'pay_click_%'", (key,))
            paid = cnt(f"SELECT COUNT(*) FROM orders WHERE status='paid' AND product_key=?{test_filter}", (key,))
            paid_w = cnt(f"SELECT COUNT(*) FROM orders WHERE status='paid' AND product_key=? AND paid_at>=?{test_filter}", (key, week))
            rev = money(f"SELECT amount FROM orders WHERE status='paid' AND product_key=?{test_filter}", (key,))
            rev_w = money(f"SELECT amount FROM orders WHERE status='paid' AND product_key=? AND paid_at>=?{test_filter}", (key, week))
            total_rev += rev
            total_rev_w += rev_w
            conv = f"{paid / leads * 100:.1f}%" if leads else "—"
            if not p.active:
                state = " [неактивен: отвечаем «скоро будет»]"
            else:
                state = "" if p.is_on_sale(self.today()) else " [не продаётся]"
            lines += [
                "",
                f"{p.short} ({key}){state}",
                f"  Лиды: {leads} / {leads_w}",
                f"  Перешли к оплате (людей): {clicks}",
                f"  Оплаты: {paid} / {paid_w}, выручка: {rub(rev)} / {rub(rev_w)}",
                f"  Конверсия лид → оплата: {conv}",
            ]
            if not p.active:
                asked = cnt("SELECT COUNT(DISTINCT tg_id) FROM events WHERE product_key=? AND event='coming_soon'", (key,))
                lines.append(f"  Спрашивали, пока не готов (людей): {asked}")
            if p.followups:
                sent = [cnt("SELECT COUNT(*) FROM events WHERE product_key=? AND event=?", (key, f"followup_{i}"))
                        for i in range(len(p.followups))]
                stops = cnt("SELECT COUNT(DISTINCT tg_id) FROM events WHERE product_key=? AND event='stop_reminders'",
                            (key,))
                after = cnt(
                    f"SELECT COUNT(*) FROM orders o WHERE o.status='paid' AND o.product_key=?{test_filter} "
                    "AND EXISTS (SELECT 1 FROM events e WHERE e.tg_id=o.tg_id AND e.product_key=o.product_key "
                    "AND e.event LIKE 'followup_%' AND e.created_at<=o.paid_at)", (key,))
                steps = ", ".join(f"№{i + 1} — {n}" for i, n in enumerate(sent))
                lines.append(f"  Дожимы отправлено: {steps}; «Не напоминать»: {stops}; оплат после дожима: {after}")

        # доп. продажи
        b_rows = self.db.q(f"SELECT amount, base_amount, paid_at FROM orders WHERE status='paid' AND kind='bundle'{test_filter}")
        b_cnt = len(b_rows)
        b_rev = sum((Decimal(r["amount"]) for r in b_rows), Decimal(0))
        b_extra = sum((Decimal(r["amount"]) - Decimal(r["base_amount"]) for r in b_rows), Decimal(0))
        b_cnt_w = sum(1 for r in b_rows if r["paid_at"] >= week)
        shown = cnt("SELECT COUNT(*) FROM offers o JOIN orders s ON s.id=o.source_order_id"
                    + ("" if include_test else " WHERE s.is_test=0"))
        u_rows = self.db.q(f"SELECT amount, paid_at FROM orders WHERE status='paid' AND kind='upsell'{test_filter}")
        u_cnt = len(u_rows)
        u_rev = sum((Decimal(r["amount"]) for r in u_rows), Decimal(0))
        u_cnt_w = sum(1 for r in u_rows if r["paid_at"] >= week)
        u_conv = f"{u_cnt / shown * 100:.1f}%" if shown else "—"
        lines += [
            "",
            "Доп. продажи",
            f"  Пакеты: {b_cnt} / {b_cnt_w}, выручка {rub(b_rev)}, из неё доплата за второй продукт {rub(b_extra)}",
            f"  Разовое предложение: показано {shown}, принято {u_cnt} / {u_cnt_w} ({u_conv}), выручка {rub(u_rev)}",
            f"  Итого с доп. продаж: {rub(b_extra + u_rev)}",
            "",
            f"Вся выручка: {rub(total_rev)} / {rub(total_rev_w)}",
        ]
        care_sent = cnt("SELECT COUNT(*) FROM scheduled WHERE kind IN ('care','release') AND status='sent'")
        optouts = cnt("SELECT COUNT(*) FROM care_optout")
        lines.append(f"Напоминания покупателям: отправлено {care_sent}, нажали «Не напоминать» {optouts}")
        no_link = cnt("SELECT COUNT(*) FROM events WHERE event=?", (NO_LINK_EVENT,))
        no_link_people = cnt("SELECT COUNT(DISTINCT tg_id) FROM events WHERE event=?", (NO_LINK_EVENT,))
        lines.append(f"Пришли без ссылки на продукт (ответили «файлы по ссылке»): {no_link}, людей {no_link_people}")
        tests = cnt("SELECT COUNT(*) FROM orders WHERE status='paid' AND is_test=1")
        if tests and not include_test:
            lines.append(f"(Тестовых оплат IsTest=1 не учтено: {tests})")
        undelivered = cnt("SELECT COUNT(*) FROM orders WHERE status='paid' AND delivered_at IS NULL")
        if undelivered:
            lines.append(f"ВНИМАНИЕ: оплачено, но не выдано: {undelivered} (см. журнал)")
        return "\n".join(lines)
