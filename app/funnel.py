"""Логика воронки: лид-магнит, дожимы, оплата, выдача, доп. продажи, статистика.

Модуль не зависит от aiogram: отправка сообщений идёт через интерфейс Messenger,
поэтому всё здесь проверяется тестами без Telegram.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import logging
import re
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Awaitable, Callable, Mapping, Protocol
from zoneinfo import ZoneInfo

from . import robokassa as rk
from . import yookassa as yk
from .config import Catalog, FileSpec, Followup, Product, Settings, normalize_word
from .db import DB, Order

log = logging.getLogger(__name__)

MAX_DELIVERY_ATTEMPTS = 5
SALE_NOTE_DAYS = 7  # за сколько дней до sale_until дожимы получают строку «продажи до …»
CONSENT_REPEAT_SEC = 60  # повторное «Получить файл» в течение минуты — двойное нажатие, самотест не дублируем
START_REPEAT_SEC = 30  # повторный /start того же продукта в течение 30 с — не дублируем ответ
STALE_START_SEC = 60  # /start старше минуты — пришёл из очереди, пока бот был недоступен
# Метка источника в ссылке: ?start=<ключ продукта>-<метка>, например plan2027-r1 (ролик №1).
# Пишется событием src:<метка> у продукта; по нему сводка показывает заявки и оплаты по каждой ссылке.
# Ссылки без метки (?start=plan2027) работают как раньше.
SRC_EVENT = "src:"
SRC_NO_TAG = "без метки"
_SRC_TAG_RE = re.compile(r"[a-z0-9_-]{1,40}")
QUIZ_REPEAT_SEC = 60     # «Начать тест» / «Продолжить» второй раз за минуту — двойное нажатие, вопрос не дублируем
QUIZ_COUNT_RU = {2: "два типа", 3: "три типа", 4: "четыре типа"}
# Тексты самотеста по умолчанию (в products.yaml — quiz.texts и bot.texts)
QUIZ_TEXTS = {
    "question": "<b>Вопрос {n} из {total}</b>",
    "result_head": "<b>Твой тип — «{type}»</b>",
    "tie_question": "<b>Вровень {count}: {types} — по {score} из {max}.</b>\n{scores}\n\n"
                    "Какой больше похож на тебя? 👇",
}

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
    copy: str | None = None      # кнопка «скопировать текст» (Telegram CopyTextButton, до 256 символов)
    web_app: str | None = None   # https-адрес мини-приложения (открывается внутри Telegram)


Keyboard = list[list[Button]]

OK = "ok"
BLOCKED = "blocked"
ERROR = "error"
PENDING = "pending"  # задача перенесена планировщиком, остаётся в очереди


class Messenger(Protocol):
    async def send_text(self, tg_id: int, text: str, keyboard: Keyboard | None = None) -> str: ...

    async def send_file(self, tg_id: int, spec: FileSpec, caption: str = "",
                        keyboard: Keyboard | None = None) -> str: ...

    async def send_photo(self, tg_id: int, spec: FileSpec, caption: str = "",
                         keyboard: Keyboard | None = None) -> str: ...

    async def send_album(self, tg_id: int, specs: list[FileSpec], caption: str = "") -> str: ...

    async def send_video(self, tg_id: int, spec: FileSpec, caption: str = "",
                         keyboard: Keyboard | None = None) -> str: ...

    # самотест: вопрос меняется в том же сообщении
    async def send_text_id(self, tg_id: int, text: str, keyboard: Keyboard | None = None) -> tuple[str, int | None]: ...

    async def edit_text(self, tg_id: int, message_id: int, text: str, keyboard: Keyboard | None = None) -> str: ...

    async def remove_keyboard(self, tg_id: int, message_id: int) -> str: ...

    # итог самотеста приходит картинкой с подписью — сообщение с последним вопросом убираем
    async def delete_message(self, tg_id: int, message_id: int) -> str: ...


# ------------------------------------------------------------------ helpers


def visible_text(text: str) -> str:
    """Текст без HTML-тегов, как его видит человек."""
    return html.unescape(re.sub(r"<[^<>]*>", "", text or ""))


TG_CAPTION_MAX = 1024   # подпись к фото в Telegram: до 1024 знаков после разметки, считая в UTF-16


def caption_len(text: str) -> int:
    """Длина подписи так, как её считает Telegram: видимый текст без HTML, в единицах UTF-16 (эмодзи — 2)."""
    return len(visible_text(text).encode("utf-16-le")) // 2


def lower_first(text: str) -> str:
    return text[:1].lower() + text[1:] if text else text


def rub(amount: Decimal | int) -> str:
    d = Decimal(str(amount))
    if d == d.to_integral_value():
        s = f"{int(d):,}".replace(",", " ")
    else:
        s = f"{d:,.2f}".replace(",", " ")
    return f"{s} ₽"


MONTHS_GEN = ("января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября",
              "октября", "ноября", "декабря")


def join_ru(items: list[str]) -> str:
    """["3-й", "7-й", "14-й"] -> «3-й, 7-й и 14-й»."""
    items = [x for x in items if x]
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " и " + items[-1]


def ru_dates(days: list[date]) -> str:
    """[13.01, 17.01, 19.01, 24.01] -> «13, 17, 19 и 24 января»; через месяц — «28 января, 3 и 10 февраля»."""
    groups: list[tuple[tuple[int, int], list[int]]] = []
    for d in sorted(days):
        if groups and groups[-1][0] == (d.year, d.month):
            groups[-1][1].append(d.day)
        else:
            groups.append(((d.year, d.month), [d.day]))
    return ", ".join(f"{join_ru([str(x) for x in ds])} {MONTHS_GEN[m - 1]}" for (_, m), ds in groups)


NY_DROP = "\x00ny\x00"   # строка с {ny_evenings} убирается целиком, когда до Нового года меньше 3 вечеров


def ny_evenings(today: date) -> str:
    """{ny_evenings}: «11 вечеров» — вечеров до Нового года (31 − число декабря). Меньше 3 (на файл нужно 3)
    или не декабрь — NY_DROP: строку со сроком убираем (Сценарист, 20.12.2026)."""
    n = (date(today.year, 12, 31) - today).days
    if not 3 <= n <= 31:   # срок пишем только в декабре
        return NY_DROP
    word = "вечер" if n % 10 == 1 and n % 100 != 11 else (
        "вечера" if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14) else "вечеров")
    return f"{n} {word}"


def plural_ru(n: int, one: str, few: str, many: str) -> str:
    return one if n % 10 == 1 and n % 100 != 11 else (
        few if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14) else many)


def drop_ny_lines(text: str) -> str:
    if NY_DROP not in text:
        return text
    return "\n".join(line for line in text.split("\n") if NY_DROP not in line)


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
    description: str = ""       # для ЮKassa: платёж создаётся асинхронно в open_pay_link_async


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
        self._last_delivery_try: dict[int, float] = {}   # заказ → время последней попытки выдачи
        self._consent_locks: dict[tuple[int, str], asyncio.Lock] = {}
        self._album_locks: dict[tuple[int, str], asyncio.Lock] = {}
        self._quiz_locks: dict[tuple[int, str], asyncio.Lock] = {}
        self.yk_client = yk.YooKassaClient(settings.yk_shop_id, settings.yk_secret_key)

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

    def _pbase(self, product: Product) -> dict:
        return dict(
            bot_name=self.catalog.bot_name, offer_url=self.s.offer_url, privacy_url=self.s.privacy_url,
            support=self.s.support_contact or self.catalog.support or "—",
            title=product.title, short=product.short, price=rub(product.price),
            care_when=self.care_when(product), ny_evenings=ny_evenings(self.today()),
            first_n=self._first_n_mark(product),
        )

    def _real_paid_count(self, product: Product) -> int:
        r = self.db.one("SELECT COUNT(*) c FROM orders WHERE status='paid' AND is_test=0 AND product_key=?",
                        (product.key,))
        return int(r["c"]) if r else 0

    def _first_n_mark(self, product: Product) -> str:
        """{first_n}: пусто, пока настоящих оплат меньше review_first_n; потом строка с ним убирается."""
        if product.review_first_n and self._real_paid_count(product) < product.review_first_n:
            return ""
        return NY_DROP

    def _in_first_n(self, order: Order, product: Product) -> bool:
        """Покупатель — среди первых review_first_n по настоящим оплатам (тестовый заказ — если места ещё есть)."""
        n = product.review_first_n
        if not n:
            return False
        if order.is_test:
            return self._real_paid_count(product) < n
        r = self.db.one("SELECT COUNT(*) c FROM orders WHERE status='paid' AND is_test=0 AND product_key=? "
                        "AND (paid_at < ? OR (paid_at = ? AND id <= ?))",
                        (product.key, order.paid_at, order.paid_at, order.id))
        return bool(r) and int(r["c"]) <= n

    def ptext(self, product: Product, name: str, **fmt) -> str:
        """Текст продукта (welcome, pay_screen, thanks…). Кроме своих переменных в нём работают общие
        {bot_name} {offer_url} {privacy_url} {support} и {title} {short} {price} — как обещает шапка
        products.yaml. Раньше передавались только «свои», и, например, {offer_url} в pay_screen ломал
        весь текст: покупатель видел «{price}» вместо цены."""
        base = self._pbase(product)
        base.update(fmt)
        return drop_ny_lines(product.text(name, **base))

    def qtext(self, product: Product, name: str, **fmt) -> str:
        """Текст самотеста (quiz.texts.<name>, иначе значение по умолчанию) с теми же переменными, что ptext."""
        q = product.quiz
        raw = (q.texts.get(name) if q else None) or QUIZ_TEXTS.get(name, "")
        base = self._pbase(product)
        base.update(fmt)
        return self._fmt(raw, base).strip()

    def type_text(self, product: Product, key: str) -> str:
        """Сообщение под тип (кнопка типа или слово в чате): texts.type_<тип> или, если текст разнесён для
        самотеста, type_<тип>_diag + type_<тип>_offer + type_buy — те же слова одним сообщением."""
        whole = self.ptext(product, f"type_{key}")
        if whole:
            return whole
        parts = [self.ptext(product, f"type_{key}_diag"), self.ptext(product, f"type_{key}_offer"),
                 self.ptext(product, "type_buy")]
        return "\n\n".join(p.strip() for p in parts if p.strip())

    def care_when(self, product: Product) -> str:
        """{care_when} — когда бот напишет покупателю, если купить сегодня. Считается из after_purchase и
        care_start, как в schedule_care, поэтому даты в текстах не нужно менять руками:
        - сегодня раньше care_start (11.01) — даты: «13, 17, 19 и 24 января»;
        - иначе — «на 3-й, 7-й и 14-й день после покупки» и датированные напоминания, которые ещё
          успеют прийти (до 18.01 включительно — «… и 19 января»; с 19.01 — без даты)."""
        now = self.now()
        today = self.today()
        rel = sorted({s.after_days for s in product.care if s.after_days})
        dated = sorted({s.on_date for s in product.care
                        if s.on_date and self._at_send_time(s.on_date) >= now + 24 * 3600})
        if product.care_start and today < product.care_start:
            base_day = product.care_start - timedelta(days=1)
            return ru_dates([base_day + timedelta(days=d) for d in rel] + dated)
        parts = []
        if rel:
            parts.append("на " + join_ru([f"{d}-й" for d in rel]) + " день после покупки")
        if dated:
            parts.append(ru_dates(dated))
        return join_ru(parts)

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
            base_amount=product.price, is_test=self.s.pay_is_test, now=now,
            offer_id=offer_id if kind == "u" else None,
        )
        self.db.log_event(tg_id, key, f"pay_click_{order_kind}", now)
        if self.s.payment_provider == "yookassa":
            return PayDecision("yookassa", product=product, order=order, description=desc)
        try:
            url = self.build_rk_url(order, desc)
        except rk.RobokassaError:
            log.exception("Не удалось собрать ссылку Robokassa")
            return PayDecision("page", page="error", product=product)
        return PayDecision("redirect", url=url, product=product, order=order)

    async def open_pay_link_async(self, token: str) -> PayDecision:
        """Как open_pay_link, но для ЮKassa ещё и создаёт платёж (нужен запрос к API)."""
        d = self.open_pay_link(token)
        if d.action != "yookassa":
            return d
        order = d.order
        body = yk.payment_body(
            amount=order.amount, description=d.description, order_id=order.id, tg_id=order.tg_id,
            product_key=order.product_key,
            return_url=f"{self.s.public_base_url}/yookassa/return?order={order.id}",
        )
        try:
            payment = await self.yk_client.create_payment(body, idempotence_key=f"order-{order.id}")
            url = payment["confirmation"]["confirmation_url"]
        except (yk.YooKassaError, KeyError, TypeError, OSError, asyncio.TimeoutError):
            log.exception("Не удалось создать платёж ЮKassa для заказа %s", order.id)
            return PayDecision("page", page="error", product=d.product)
        log.info("ЮKassa: заказ %s → платёж %s", order.id, payment.get("id"))
        return PayDecision("redirect", url=url, product=d.product, order=order)

    async def handle_yk_notification(self, data: Mapping) -> tuple[int, str]:
        """HTTP-уведомление ЮKassa. Телу не верим: перепроверяем платёж через API.

        200 — приняли (ЮKassa больше не повторит), иначе ЮKassa повторит уведомление позже.
        """
        if not isinstance(data, Mapping) or data.get("type") != "notification":
            return 400, "bad body"
        event = data.get("event")
        obj = data.get("object") if isinstance(data.get("object"), Mapping) else {}
        if event != "payment.succeeded":
            log.info("ЮKassa: событие %s (%s) — пропускаю", event, obj.get("id"))
            return 200, "ignored"
        try:
            payment = await self.yk_client.get_payment(str(obj.get("id", "")))
        except (yk.YooKassaError, OSError, asyncio.TimeoutError):
            log.exception("ЮKassa: не удалось проверить платёж %s", obj.get("id"))
            return 502, "retry later"
        try:
            order_id = int((payment.get("metadata") or {}).get("order_id", ""))
        except ValueError:
            log.warning("ЮKassa: платёж %s без нашего order_id", payment.get("id"))
            return 200, "not ours"
        order = self.db.get_order(order_id)
        if not order:
            log.warning("ЮKassa: неизвестный заказ %s (платёж %s)", order_id, payment.get("id"))
            return 200, "unknown order"
        problem = yk.check_succeeded(payment, order.id, order.amount)
        if problem:
            log.error("ЮKassa: платёж %s по заказу %s не принят: %s", payment.get("id"), order.id, problem)
            self.spawn(self.notify_admins(
                f"ВНИМАНИЕ: ЮKassa, заказ #{order.id}, платёж {payment.get('id')}: {problem}. "
                f"Файл не выдан, проверьте в кабинете ЮKassa."))
            return 200, "rejected"
        method = (payment.get("payment_method") or {}).get("type") or ""
        newly = self.db.mark_paid(order.id, self.now(), yk.format_value(payment["amount"]["value"]),
                                  yk.fee_of(payment), f"yookassa:{method}:{payment.get('id')}"[:120])
        if newly:
            log.info("Оплачен заказ %s через ЮKassa (%s, %s)", order.id, order.kind, order.amount)
            self.spawn(self.deliver_order(order.id))
        return 200, "ok"

    # ---------------------------------------------------------- keyboards
    def pay_keyboard(self, tg_id: int, product: Product, owned: set[str] | None = None,
                     with_bundle: bool = False) -> Keyboard:
        """Кнопки оплаты. Комплект (with_bundle) — только на экране оплаты, где над кнопками есть
        объяснение bundle.pitch; в дожимах и подписях без объяснения — одна кнопка «Оплатить»."""
        owned = self.db.owned_products(tg_id) if owned is None else owned
        if product.key in owned or not product.is_on_sale(self.today()):
            return []
        rows: Keyboard = []
        bundle_other = None
        if product.bundle and with_bundle:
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

    def look_button(self, product: Product) -> Button:
        return Button(self.common("btn_look") or "Посмотреть, что внутри", callback=f"look:{product.key}")

    def offer_keyboard(self, tg_id: int, product: Product, owned: set[str] | None = None) -> Keyboard:
        """Под дожимами 2–5 и сообщениями «мой тип»: «Оплатить» и, если у продукта есть альбом превью,
        «Посмотреть, что внутри» (альбом один раз → экран оплаты). Пусто — купить нельзя."""
        kb = self.pay_keyboard(tg_id, product, owned)
        if kb and product.preview_album:
            kb.append([self.look_button(product)])
        return kb

    def types_keyboard(self, tg_id: int, product: Product, owned: set[str] | None = None) -> Keyboard:
        """Под дожимом с buttons: types — [Разгон] [Туман] / [Стекло] [Тишина] и «Посмотреть, что внутри»
        (без альбома — «Оплатить»). Пусто — купить нельзя."""
        pay = self.pay_keyboard(tg_id, product, owned)
        if not pay:
            return []
        btns = [Button(t.button, callback=f"type:{product.key}:{t.key}") for t in product.types]
        rows: Keyboard = [btns[i:i + 2] for i in range(0, len(btns), 2)]
        rows += [[self.look_button(product)]] if product.preview_album else pay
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
                    payload: str | None, sent_at: float | None = None) -> None:
        now = self.now()
        self.db.upsert_user(tg_id, username, first_name, now)
        product, src = self._split_start_payload(payload)
        if payload and not product:
            self.db.log_event(tg_id, None, f"start_unknown:{payload[:64]}", now)
        if not product:
            await self.show_entry(tg_id)
            return
        # Несколько старых /start подряд (накопились, пока бот был недоступен) — отвечаем один раз,
        # иначе после восстановления связи человек получает одно и то же сообщение несколько раз.
        stale = sent_at is not None and now - sent_at > STALE_START_SEC
        last = None if not stale else self.db.one("SELECT event, product_key, created_at FROM events WHERE tg_id=? "
                                                  f"AND event NOT LIKE '{SRC_EVENT}%' ORDER BY id DESC LIMIT 1",
                           (tg_id,))
        if (last and last["product_key"] == product.key and last["event"] in ("start", "start_owned", "start_repeat")
                and 0 <= now - last["created_at"] < START_REPEAT_SEC):
            self.db.log_event(tg_id, product.key, "start_repeat", now)
            return
        if src:
            self.db.log_event(tg_id, product.key, SRC_EVENT + src, now)
        await self.open_product(tg_id, product.key)

    def _split_start_payload(self, payload: str | None) -> tuple[Product | None, str | None]:
        """?start=plan2027 → (планер, None); ?start=plan2027-r1 → (планер, "r1").
        Метка — всё после первого «-», в нижнем регистре; кривая метка отбрасывается, продукт всё равно открывается."""
        raw = (payload or "").strip()
        product = self.catalog.get(raw)
        if product or "-" not in raw:
            return product, None
        base, tag = raw.split("-", 1)
        product = self.catalog.get(base)
        tag = tag.lower()
        return product, (tag if product and _SRC_TAG_RE.fullmatch(tag) else None)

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
        if product.quiz:
            await self._quiz_entry(tg_id, product, is_new)
            return
        lead = self.db.one("SELECT magnet_sent FROM leads WHERE tg_id=? AND product_key=?", (tg_id, key))
        # Кнопка перед файлом: везде в режиме click, а у продукта с texts.btn_get — и в режиме notice
        # (слоги: «боль + [Забрать ходилку]» → файл). Подпись кнопки продукта важнее общей.
        btn_get = self.ptext(product, "btn_get")
        if product.flow == "magnet_first":
            await self._magnet_first_entry(tg_id, product, bool(lead and lead["magnet_sent"]), is_new)
            return
        if product.flow == "gift_offer":
            await self._gift_entry(tg_id, product, bool(lead and lead["magnet_sent"]))
            return
        if product.video:
            # Видео-урок: ролик с подписью (welcome) и кнопкой «Досмотрел» → лид-магнит.
            # Пришёл по ссылке снова (промпты уже были) — урок всё равно показываем (05.12.2026, Владимир:
            # «со второго аккаунта урока нет»), а под ним сразу кнопка гайда: промпты уже выше в чате.
            if lead and lead["magnet_sent"]:
                kb = [[Button(self.ptext(product, "btn_more")
                              or self.common("btn_more", short=product.short, price=rub(product.price))
                              or "Полная версия", callback=f"buy:{key}")]]
            else:
                kb = [[Button(btn_get, callback=f"get:{key}")]]
            caption = product.video.caption or self.ptext(product, "welcome").rstrip()
            if product.video.exists:
                res = await self.m.send_video(tg_id, product.video, caption, kb)
                if res != ERROR:
                    self._send_result(tg_id, res)
                    return
                log.error("Видео-урок %s не ушло — отправляю текст с кнопкой", product.video.path)
            else:
                log.warning("Нет файла видео-урока: %s", product.video.path)
            await self.m.send_text(tg_id, self.ptext(product, "welcome").rstrip() or caption, kb)
            return
        if (self.s.consent_mode == "click" or btn_get) and not (lead and lead["magnet_sent"]):
            text = self.ptext(product, "welcome").rstrip()
            if self.s.consent_mode == "click":
                text = (text + "\n\n" + (self.ptext(product, "consent_text") or self.common("consent_text"))).strip()
            await self.m.send_text(
                tg_id, text,
                [[Button(btn_get or self.common("btn_consent") or "Получить файл", callback=f"get:{key}")]],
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
            if product.flow == "magnet_first":
                await self._lesson_watched(tg_id, product)
                return
            if product.flow == "gift_offer":
                # кнопка «Посмотрела ✅» из старых сообщений v2 — сразу оффер с оплатой
                last = self.db.last_event_at(tg_id, "offer")
                if last is None or self.now() - last >= CONSENT_REPEAT_SEC:
                    await self._send_pay_offer(tg_id, product)
                return
            lead = self.db.one("SELECT magnet_sent FROM leads WHERE tg_id=? AND product_key=?", (tg_id, key))
            last = self.db.last_event_at(tg_id, "consent")
            if lead and lead["magnet_sent"] and last is not None and self.now() - last < CONSENT_REPEAT_SEC:
                return
            self.db.log_event(tg_id, key, "consent", self.now())
            await self.send_magnet(tg_id, product, first_time=True, skip_welcome=True)

    # ---- flow: magnet_first (бесплатник v2, 17.12.2026)
    def buy_button(self, product: Product) -> Button:
        return Button(self.ptext(product, "btn_more")
                      or self.common("btn_more", short=product.short, price=rub(product.price))
                      or "Полная версия", callback=f"buy:{product.key}")

    async def _magnet_first_entry(self, tg_id: int, product: Product, magnet_was_sent: bool, is_new: bool) -> None:
        """/start: подарок сразу, без условий; через lesson_delay_sec — урок с кнопками «Посмотрела» и «купить».
        Подарок уже был — сразу оффер (шаг 4), урок и файлы повторно не шлём."""
        if magnet_was_sent:
            self.db.log_event(tg_id, product.key, "start_repeat_offer", self.now())
            await self._send_offer(tg_id, product)
            return
        res = await self._send_lead_file(tg_id, product, self.ptext(product, "magnet_caption").rstrip())
        if res == BLOCKED:
            return
        if res == OK:
            self.db.mark_magnet_sent(tg_id, product.key)
        self.schedule_followups(tg_id, product, self.now())
        if product.lesson_delay_sec:
            await asyncio.sleep(product.lesson_delay_sec)
        kb = [[Button(self.ptext(product, "btn_get"), callback=f"get:{product.key}")], [self.buy_button(product)]]
        caption = product.video.caption or self.ptext(product, "welcome").rstrip()
        if product.video.exists:
            res = await self.m.send_video(tg_id, product.video, caption, kb)
            if res != ERROR:
                self._send_result(tg_id, res)
                return
            log.error("Видео-урок %s не ушло — отправляю текст с кнопками", product.video.path)
        else:
            log.warning("Нет файла видео-урока: %s", product.video.path)
        res = await self.m.send_text(tg_id, caption, kb)
        self._send_result(tg_id, res)

    async def _send_lead_file(self, tg_id: int, product: Product, caption: str, kb: Keyboard | None = None) -> str:
        if product.lead_magnet and product.lead_magnet.exists:
            res = await self.m.send_file(tg_id, product.lead_magnet, caption, kb)
        else:
            if product.lead_magnet:
                log.warning("Нет файла лид-магнита: %s", product.lead_magnet.path)
            res = await self.m.send_text(tg_id, self.common("file_missing") or "Файл скоро появится здесь.", kb)
        self._send_result(tg_id, res)
        return res

    async def _lesson_watched(self, tg_id: int, product: Product) -> None:
        """«Посмотрела ✅» → ещё файлы (bonus_files, первый с подписью texts.bonus_caption) → оффер.
        Двойное нажатие в течение минуты — игнорируем. Подарка ещё нет (кнопка из старого сообщения) — сначала он."""
        key = product.key
        last = self.db.last_event_at(tg_id, "lesson_watched")
        if last is not None and self.now() - last < CONSENT_REPEAT_SEC:
            return
        self.db.log_event(tg_id, key, "lesson_watched", self.now())
        lead = self.db.one("SELECT magnet_sent FROM leads WHERE tg_id=? AND product_key=?", (tg_id, key))
        if not (lead and lead["magnet_sent"]):
            self.db.add_lead(tg_id, key, self.now())
            res = await self._send_lead_file(tg_id, product, self.ptext(product, "magnet_caption").rstrip())
            if res == BLOCKED:
                return
            if res == OK:
                self.db.mark_magnet_sent(tg_id, key)
                self.schedule_followups(tg_id, product, self.now())
        if await self._send_bonus(tg_id, product, self.ptext(product, "bonus_caption").rstrip()) == BLOCKED:
            return
        await self._send_offer(tg_id, product)

    async def _send_bonus(self, tg_id: int, product: Product, caption: str) -> str | None:
        """bonus_files; подпись — у первого файла. Файлов нет на сервере — сообщение «скоро появится»."""
        res = None
        for spec in product.bonus_files:
            if not spec.exists:
                log.warning("Нет бесплатного файла после урока: %s", spec.path)
                continue
            res = await self.m.send_file(tg_id, spec, spec.caption or caption)
            caption = ""
            self._send_result(tg_id, res)
            if res == BLOCKED:
                return res
        if res is None and product.bonus_files:
            res = await self.m.send_text(tg_id, self.common("file_missing") or "Файл скоро появится здесь.")
        return res

    async def _send_offer(self, tg_id: int, product: Product) -> None:
        """Шаг 4: настоящие страницы гайда (альбом, один раз на человека) + оффер с одной кнопкой покупки."""
        kb = await self._can_buy(tg_id, product, lambda t, p, o: [[self.buy_button(p)]])
        if kb is None:
            return
        if await self.send_preview_album(tg_id, product) == BLOCKED:
            return
        self.db.log_event(tg_id, product.key, "offer", self.now())
        res = await self.m.send_text(tg_id, self.ptext(product, "magnet_offer").rstrip(), kb)
        self._send_result(tg_id, res)

    # ---- flow: gift_offer (короткая цепочка, 20.12.2026): подарок → через минуту оффер → ЮKassa
    async def _gift_entry(self, tg_id: int, product: Product, gift_was_sent: bool) -> None:
        """/start: подарок без кнопок — урок video (если lesson), сразу под ним лид-магнит с подписью
        texts.lesson_caption (урок ушёл) или texts.magnet_caption, затем bonus_files. Через offer_delay_sec
        планировщик шлёт оффер (job kind=offer). Подарок уже был — сразу оффер, файлы повторно не шлём."""
        key = product.key
        if gift_was_sent:
            self.db.log_event(tg_id, key, "start_repeat_offer", self.now())
            if await self._send_deferred_lead(tg_id, product) == BLOCKED:   # обещанный PDF ещё не пришёл
                return
            await self._send_pay_offer(tg_id, product)
            return
        caption = self.ptext(product, "magnet_caption").rstrip()
        if product.lesson and product.video:
            if product.video.exists:
                pq0 = product.pre_question
                vcap = pq0.video_caption if pq0 and pq0.gift_prompt and pq0.video_caption else product.video.caption
                res = await self.m.send_video(tg_id, product.video, vcap)
                self._send_result(tg_id, res)
                if res == BLOCKED:
                    return
                if res == OK and self.ptext(product, "lesson_caption").strip():
                    caption = self.ptext(product, "lesson_caption").rstrip()   # подпись «сначала видео, под ним…»
            else:
                log.warning("Нет файла видео-урока: %s", product.video.path)
        pq = product.pre_question
        if pq and pq.gift_prompt:
            # 22.12.2026: сразу промпт 1 текстом (нажала — скопировался), PDF — после вопроса
            # пояснение, промпт отдельным сообщением (только он), что делать после — 3 сообщения
            for text, kb in self.gift_prompt_parts(pq, key, self.s.public_base_url):
                res = await self.m.send_text(tg_id, text, kb)
                self._send_result(tg_id, res)
                if res != OK:
                    break
        else:
            res = await self._send_lead_file(tg_id, product, caption)
        if res == BLOCKED:
            return
        if res == OK:
            self.db.mark_magnet_sent(tg_id, key)
        now = self.now()
        self.db.log_event(tg_id, key, "gift", now)
        if await self._send_bonus(tg_id, product, self.ptext(product, "bonus_caption").rstrip()) == BLOCKED:
            return
        self.schedule_followups(tg_id, product, now)
        if product.pre_question:
            # ставка №1 (21.12.2026): сначала вопрос с кнопками, оффер — по нажатию или через timeout_sec
            self.db.schedule(tg_id, key, "question", 0, now + product.pre_question.delay_sec, now)
        elif product.offer_delay_sec:
            self.db.schedule(tg_id, key, "offer", 0, now + product.offer_delay_sec, now)
        else:
            await self._send_pay_offer(tg_id, product)

    def _event_after(self, tg_id: int, key: str, event: str, after: str) -> bool:
        """Было ли событие event после последнего события after (по этому продукту)."""
        r = self.db.one("SELECT MAX(created_at) m FROM events WHERE tg_id=? AND product_key=? AND event=?",
                        (tg_id, key, after))
        since = r["m"] if r and r["m"] is not None else 0
        return self.db.one("SELECT 1 FROM events WHERE tg_id=? AND product_key=? AND event=? AND created_at>=? "
                           "LIMIT 1", (tg_id, key, event, since)) is not None

    async def _send_pre_question(self, tg_id: int, product: Product, now: float) -> str:
        """Job kind=question: вопрос с кнопками pq:<ключ>:<n>. Оффер уже пришёл (вернулась по кнопке в PDF) —
        вопрос не шлём. Отправили — страховочный оффер через timeout_sec, если кнопку не нажмут."""
        pq, key = product.pre_question, product.key
        if not pq or not product.is_on_sale(self.today()) or self._event_after(tg_id, key, "offer", "gift"):
            return "skipped"
        kb = [[Button(b.label, callback=f"pq:{key}:{i}")] for i, b in enumerate(pq.buttons)]
        res = await self.m.send_text(tg_id, self.pq_text(pq, pq.text), kb)
        self._send_result(tg_id, res)
        if res != OK:
            return "failed"
        self.db.log_event(tg_id, key, "question_shown", now)
        self.db.schedule(tg_id, key, "offer", 1, now + pq.timeout_sec, now)   # step 1 — страховочный
        return "sent"

    COPY_MAX = 256   # предел Telegram для CopyTextButton

    @classmethod
    def gift_prompt_parts(cls, pq, key: str = "", base_url: str = "") -> list[tuple[str, Keyboard]]:
        """gift_text делится по {prompt}: текст до, сам промпт, текст после. Пустые части не шлём.
        Промпт: с prompt_page и https-сервером — короткий текст + кнопка мини-страницы /p/<ключ> (большая кнопка
        «Скопировать») и запасная «Показать промпт здесь»; иначе — блок <pre> (нажатие копирует), короткий — с
        кнопкой «Скопировать промпт»."""
        before, _, after = pq.gift_text.partition("{prompt}")
        prompt = pq.gift_prompt.strip()
        if pq.prompt_fold:
            mid = (f"<blockquote expandable>{html.escape(prompt, quote=False)}</blockquote>",
                   [[Button(pq.prompt_fold, copy=prompt) if len(prompt) <= cls.COPY_MAX
                     else Button(pq.prompt_fold, callback=f"pqp:{key}")]])   # короткий — копирует сразу, без счёта
        elif pq.prompt_page and base_url.startswith("https://"):
            mid = (html.escape(pq.prompt_page.strip(), quote=False),
                   [[Button("📋 Скопировать промпт", web_app=f"{base_url}/p/{key}")],
                    [Button("Не открылось — показать промпт здесь", callback=f"pqp:{key}")]])
        else:
            kb = [[Button("Скопировать промпт", copy=prompt)]] if len(prompt) <= cls.COPY_MAX else []
            mid = (f"<pre>{html.escape(prompt, quote=False)}</pre>", kb)
        parts = [(html.escape(before.strip(), quote=False), []), mid,
                 (html.escape(after.strip(), quote=False), [])]
        return [p for p in parts if p[0]]

    async def send_prompt_block(self, tg_id: int, key: str) -> str | None:
        """Кнопка «Скопировать промпт» (pqp:<ключ>): засчитываем нажатие (prompt_copy) и шлём промпт блоком <pre> —
        касание по нему копирует весь текст. Возвращает текст всплывашки."""
        p = self.catalog.products.get(key)
        pq = p.pre_question if p else None
        if not (pq and pq.gift_prompt):
            return None
        self.db.log_event(tg_id, key, "prompt_copy", self.now())
        res = await self.m.send_text(tg_id, f"<pre>{html.escape(pq.gift_prompt.strip(), quote=False)}</pre>")
        self._send_result(tg_id, res)
        return pq.prompt_copy_toast or None

    async def _send_deferred_lead(self, tg_id: int, product: Product) -> str:
        """PDF после вопроса (нажала или промолчала), один раз на человека."""
        pq = product.pre_question
        if not (pq and pq.gift_prompt) or self.db.has_event(tg_id, product.key, "lead_after_question"):
            return OK
        res = await self._send_lead_file(tg_id, product, self.pq_text(pq, pq.lead_caption))
        if res == OK:
            self.db.log_event(tg_id, product.key, "lead_after_question", self.now())
        return res

    @staticmethod
    def pq_text(pq, tpl: str) -> str:
        """Текст вопроса/ответа с цифрами кейса: {podp} → «31 подписчик» (склонение по числу), {views}, {zayavki}."""
        fmt = dict(pq.case)
        if fmt.get("podp", "").isdigit():
            n = int(fmt["podp"])
            fmt["podp"] = f"{n} {plural_ru(n, 'подписчик', 'подписчика', 'подписчиков')}"
        return Funnel._fmt(tpl, fmt)

    async def pre_answer(self, tg_id: int, key: str, idx: int, message_id: int | None = None) -> str | None:
        """Нажата кнопка вопроса перед оффером: ответ под кнопку → сразу оффер; страховочный оффер отменяем.
        Повторное нажатие (или другая кнопка того же вопроса) ничего не шлёт."""
        product = self.catalog.get(key)
        pq = product.pre_question if product else None
        if not pq or not 0 <= idx < len(pq.buttons):
            return None
        async with self._quiz_lock(tg_id, key):
            if self.db.has_event(tg_id, key, "question_answer"):
                return None
            now = self.now()
            self.db.log_event(tg_id, key, "question_answer", now)
            self.db.log_event(tg_id, key, f"question_answer_{idx}", now)
            self.db.cancel_jobs(tg_id, key, "offer", now)
            if message_id:
                await self.m.remove_keyboard(tg_id, message_id)
            if await self._send_deferred_lead(tg_id, product) == BLOCKED:
                return None
            res = await self.m.send_text(tg_id, self.pq_text(pq, pq.buttons[idx].answer))
            self._send_result(tg_id, res)
            if res == BLOCKED:
                return None
            await self._send_pay_offer(tg_id, product)
        return None

    async def _send_pay_offer(self, tg_id: int, product: Product) -> str | None:
        """Оффер: альбом страниц (один раз на человека) → скрины кейса → texts.magnet_offer с одной кнопкой
        «Оплатить — цена», которая сразу ведёт в оплату (/pay/<token>), без экрана оплаты и без комплекта."""
        kb = await self._can_buy(tg_id, product, lambda t, p, o: self.pay_keyboard(t, p, o))
        if kb is None:
            return None
        if await self.send_preview_album(tg_id, product) == BLOCKED:
            return BLOCKED
        photos = [x for x in product.case_photos if x.exists]
        if len(photos) < len(product.case_photos):
            log.warning("Оффер %s: нет скринов кейса %s", product.key,
                        ", ".join(str(x.path) for x in product.case_photos if not x.exists))
        if photos:
            res = (await self.m.send_photo(tg_id, photos[0], "") if len(photos) == 1
                   else await self.m.send_album(tg_id, photos, ""))
            self._send_result(tg_id, res)
            if res == BLOCKED:
                return res
        self.db.log_event(tg_id, product.key, "offer", self.now())
        res = await self.m.send_text(tg_id, self.ptext(product, "magnet_offer").rstrip(), kb)
        self._send_result(tg_id, res)
        return res

    async def send_magnet(self, tg_id: int, product: Product, first_time: bool,
                          skip_welcome: bool = False) -> None:
        now = self.now()
        text = "" if skip_welcome else self.ptext(product, "welcome")
        if first_time and self.s.consent_mode == "notice" and (self.s.offer_url or self.s.privacy_url):
            notice = self.common("legal_notice")
            if notice:
                text = f"{text.rstrip()}\n\n{notice}".strip()
        if text:
            res = await self.m.send_text(tg_id, text)
            self._send_result(tg_id, res)
            if res == BLOCKED:
                return
        kb = [[Button(
            self.ptext(product, "btn_more")
            or self.common("btn_more", short=product.short, price=rub(product.price)) or "Полная версия",
            callback=f"buy:{product.key}",
        )]]
        step = self.ptext(product, "btn_magnet_next").strip()
        if step and self.ptext(product, "magnet_offer").strip() and self.ptext(product, "magnet_caption_next").strip():
            # Подарок и продажа — разными сообщениями: под файлом короткая подпись и кнопка шага,
            # оффер приходит только по нажатию (magnet_offer). С телефона одно длинное сообщение не читают.
            caption = self.ptext(product, "magnet_caption_next").rstrip()
            kb = [[Button(step, callback=f"mo:{product.key}")]]
        else:
            caption = product.lead_magnet.caption if product.lead_magnet else ""
        if product.lead_magnet and product.lead_magnet.exists:
            res = await self.m.send_file(tg_id, product.lead_magnet, caption, kb)
        else:
            if product.lead_magnet:
                log.warning("Нет файла лид-магнита: %s", product.lead_magnet.path)
            res = await self.m.send_text(tg_id, self.common("file_missing") or "Файл скоро появится здесь.", kb)
        self._send_result(tg_id, res)
        if res == OK:
            self.db.mark_magnet_sent(tg_id, product.key)
        if first_time:
            self.schedule_followups(tg_id, product, now)

    async def magnet_offer(self, tg_id: int, key: str, message_id: int | None = None) -> str | None:
        """Кнопка шага под бесплатным файлом (texts.btn_magnet_next) → короткий оффер (texts.magnet_offer)
        с кнопкой покупки. Кнопку под файлом снимаем, чтобы второй раз не нажимали."""
        product = self.catalog.get(key)
        if not product:
            return None
        if not product.is_on_sale(self.today()):
            await self._unavailable(tg_id, product)
            return None
        self.db.log_event(tg_id, key, "magnet_next", self.now())
        if message_id:
            await self._strip_keyboard(tg_id, message_id)
        kb = [[Button(
            self.ptext(product, "btn_more")
            or self.common("btn_more", short=product.short, price=rub(product.price)) or "Полная версия",
            callback=f"buy:{product.key}",
        )]]
        res = await self.m.send_text(tg_id, self.ptext(product, "magnet_offer").rstrip(), kb)
        self._send_result(tg_id, res)
        return None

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

    def followup_text(self, product: Product, fu: Followup, raw: str | None = None, **extra) -> str:
        """Текст дожима (raw — другой вариант текста, например by_quiz; extra — свои переменные, {n} {total}).
        Если у сезонного продукта до конца продаж ≤ SALE_NOTE_DAYS дней, добавляем строку о настоящем
        дедлайне (bot.texts.followup_sale_note) — если в самом тексте уже нет {sale_until}."""
        raw = fu.text if raw is None else raw
        fmt = dict(title=product.title, short=product.short, price=rub(product.price), sale_until="",
                   care_when=self.care_when(product), ny_evenings=ny_evenings(self.today()),
                   first_n=self._first_n_mark(product))
        days_left = None
        if product.sale_until:
            fmt["sale_until"] = product.sale_until.strftime("%d.%m")
            days_left = (product.sale_until - self.today()).days
        text = drop_ny_lines(self._fmt(raw, {**fmt, **extra}))
        if days_left is not None and 0 <= days_left <= SALE_NOTE_DAYS and "{sale_until}" not in raw:
            note = self.common("followup_sale_note", **fmt)
            if note:
                text = f"{text.rstrip()}\n\n{note}"
        return text

    async def _can_buy(self, tg_id: int, product: Product, keyboard) -> Keyboard | None:
        """Клавиатура покупки или None, если купить нельзя (уже есть — «уже есть», продажи закрыты —
        «закрыты»; это сообщение уже отправлено)."""
        owned = self.db.owned_products(tg_id)
        if product.key in owned:
            await self.m.send_text(tg_id, self.common("already_owned", title=product.title))
            return None
        kb = keyboard(tg_id, product, owned)
        if not kb:
            await self._unavailable(tg_id, product)
            return None
        return kb

    async def show_pay_screen(self, tg_id: int, key: str, via: str = "buy") -> None:
        """Экран оплаты. via=buy — кнопка «Полная версия» под самотестом, via=look — «Посмотреть, что внутри».
        Если у продукта есть альбом превью, сначала он (один раз на человека), потом текст pay_screen
        с кнопками «Оплатить» и «Вопросы» (если есть texts.faq)."""
        product = self.catalog.get(key)
        if not product:
            return
        if product.flow == "gift_offer":
            # старые кнопки «Хочу гайд» — тот же оффер с одной кнопкой оплаты, экрана оплаты нет
            await self._send_pay_offer(tg_id, product)
            return
        kb = await self._can_buy(tg_id, product, lambda t, p, o: self.pay_keyboard(t, p, o, with_bundle=True))
        if kb is None:
            return
        bundle_shown = len(kb) > 1
        if via == "look":
            self.db.log_event(tg_id, key, "look", self.now())
        if await self.send_preview_album(tg_id, product) == BLOCKED:
            return
        self.db.log_event(tg_id, key, "pay_screen", self.now())
        if product.texts.get("faq"):
            kb.append([Button(self.common("btn_faq") or "Вопросы", callback=f"faq:{key}")])
        text = self.ptext(product, "pay_screen") or self.common(
            "pay_screen", title=product.title, price=rub(product.price))
        if bundle_shown and product.bundle and product.bundle.pitch:
            text = text.rstrip() + "\n\n" + product.bundle.pitch
        res = await self.m.send_text(tg_id, text, kb)
        self._send_result(tg_id, res)

    async def send_preview_album(self, tg_id: int, product: Product) -> str | None:
        """Альбом превью — один раз на человека (событие preview_album). None — альбома нет или уже был.
        Замок: двойное нажатие не пришлёт альбом дважды, и экран оплаты не обгонит альбом."""
        album = product.preview_album
        if not album:
            return None
        async with self._album_locks.setdefault((tg_id, product.key), asyncio.Lock()):
            if self.db.has_event(tg_id, product.key, "preview_album"):
                return None
            photos = [x for x in album.photos if x.exists]
            if len(photos) < len(album.photos):
                log.warning("Альбом %s: нет файлов %s", product.key,
                            ", ".join(str(x.path) for x in album.photos if not x.exists))
            if not photos:
                return None
            if len(photos) == 1:
                res = await self.m.send_photo(tg_id, photos[0], album.caption)
            else:
                res = await self.m.send_album(tg_id, photos, album.caption)
            self._send_result(tg_id, res)
            if res == OK:
                self.db.log_event(tg_id, product.key, "preview_album", self.now())
            return res

    async def show_faq(self, tg_id: int, key: str) -> None:
        """«Вопросы» на экране оплаты → texts.faq с одной кнопкой оплаты."""
        product = self.catalog.get(key)
        if not product:
            return
        kb = await self._can_buy(tg_id, product, self.pay_keyboard)
        if kb is None:
            return
        text = self.ptext(product, "faq")
        if not text:
            await self.show_pay_screen(tg_id, key)
            return
        self.db.log_event(tg_id, key, "faq", self.now())
        res = await self.m.send_text(tg_id, text, kb)
        self._send_result(tg_id, res)

    async def show_type(self, tg_id: int, key: str, type_key: str) -> None:
        """Кнопка «мой тип» (или название типа, написанное в чат) → texts.type_<тип> с кнопками
        «Оплатить» и «Посмотреть, что внутри». Это ответ на действие человека, а не дожим:
        расписание дожимов не меняется. Событие type_<тип> — в журнал и /stats."""
        product = self.catalog.get(key)
        t = product.type_by_key(type_key) if product else None
        if not product or not t:
            return
        kb = await self._can_buy(tg_id, product, self.offer_keyboard)
        if kb is None:
            return
        self.db.log_event(tg_id, key, f"type_{t.key}", self.now())
        res = await self.m.send_text(tg_id, self.type_text(product, t.key), kb)
        self._send_result(tg_id, res)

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
            net_before = getattr(self.m, "net_failures", 0)
            sent_before = getattr(self.m, "sent_ok", 0)
            self._last_delivery_try[order_id] = self.now()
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
                # файла ещё нет («оплата получена, готовим») — «Гайд у тебя ✅» противоречило бы этому
                if order.kind != "upsell" and not missing:
                    await self.maybe_upsell(order)
                return True
            # «Нет связи» — только если в этой попытке не ушло ни одного сообщения. Если «Спасибо» ушло,
            # а файл нет — считаем попытку как обычно, иначе «Спасибо» повторялось бы каждые 2 минуты.
            network = (getattr(self.m, "net_failures", 0) > net_before
                       and getattr(self.m, "sent_ok", 0) == sent_before)
            self.db.mark_delivery_failed(order_id, error or "Telegram недоступен", count=not network)
            if network:
                # Telegram недоступен: попытку не засчитываем, планировщик повторит через 2 минуты —
                # и так до тех пор, пока связь не вернётся. Уведомить админа сейчас всё равно нельзя.
                return False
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
                if order.kind == "single" and self._in_first_n(order, ready[0]):
                    text = self.ptext(ready[0], "thanks_review")   # первым N — «пришли PDF, проверю»
                    self.db.log_event(order.tg_id, ready[0].key, "review_invited", self.now())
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
            if now - self._last_delivery_try.get(order.id, 0) < 120:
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
            text = None
            if fu.by_quiz and product.quiz:
                text, kb = self._quiz_followup(tg_id, product, fu, owned)
            elif fu.buttons == "types" and product.types:
                kb = self.types_keyboard(tg_id, product, owned)
            elif product.flow == "gift_offer":
                kb = self.pay_keyboard(tg_id, product, owned)   # та же одна кнопка «Оплатить», сразу в оплату
            else:
                kb = self.offer_keyboard(tg_id, product, owned)
            if not kb:
                return "skipped"
            kb.append([Button(self.common("btn_stop") or "Не напоминать", callback=f"stop:{key}")])
            text = text or self.followup_text(product, fu)
            if (product.flow == "magnet_first" and job["step"] == 0 and product.bonus_files
                    and not self.db.has_event(tg_id, key, "lesson_watched")
                    and not self.db.has_event(tg_id, key, "bonus_late")):
                # Урок не досмотрела — обещанные промпты всё равно отдаём, перед первым дожимом (17.12.2026)
                if await self._send_bonus(tg_id, product, self.ptext(product, "bonus_late_caption").rstrip()
                                          or self.ptext(product, "bonus_caption").rstrip()) == BLOCKED:
                    return "failed"
                self.db.log_event(tg_id, key, "bonus_late", now)
            res = None
            if fu.photo and fu.photo.exists:
                res = await self.m.send_photo(tg_id, fu.photo, text, kb)
            elif fu.photo:
                log.warning("Нет фото дожима %s: %s — отправляю текстом", key, fu.photo.path)
            if res in (None, ERROR):  # нет фото или Telegram его не принял — тот же дожим текстом
                res = await self.m.send_text(tg_id, text, kb)
            self._send_result(tg_id, res)
            if res == OK:
                self.db.log_event(tg_id, key, f"followup_{job['step']}", now)
                return "sent"
            return "failed"
        if job["kind"] == "question":
            return await self._send_pre_question(tg_id, product, now)
        if job["kind"] == "offer":
            if not product.is_on_sale(self.today()):
                return "skipped"
            if product.pre_question and self._event_after(tg_id, key, "offer", "question_shown") \
                    and self.db.has_event(tg_id, key, "question_shown"):
                return "skipped"   # оффер уже пришёл после вопроса (кнопка в PDF) — страховочный не нужен
            if product.pre_question and job["step"] == 1:
                self.db.log_event(tg_id, key, "question_timeout", now)
                if await self._send_deferred_lead(tg_id, product) == BLOCKED:
                    return "failed"
            if product.pre_question and job["step"] == 1 and product.pre_question.timeout_text:
                res = await self.m.send_text(tg_id, self.pq_text(product.pre_question, product.pre_question.timeout_text))
                self._send_result(tg_id, res)
                if res != OK:
                    return "failed"
            res = await self._send_pay_offer(tg_id, product)
            return "sent" if res == OK else ("skipped" if res is None else "failed")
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

    def reset_self_text(self, tg_id: int, arg: str | None) -> str:
        """Админ-команда /reset <продукт>: стирает СВОЙ путь по продукту (заявка, события, тест, дожимы,
        отказ от напоминаний, тестовые заказы), чтобы пройти воронку заново как новый человек.
        Боевые оплаченные заказы не трогает: если продукт куплен по-настоящему, это скажет."""
        key = (arg or "").strip().split()[0] if (arg or "").strip() else ""
        if not key or not self.catalog.get(key):
            return f"Использование: /reset <продукт>\nПродукты: {', '.join(self.catalog.products)}"
        args = (tg_id, key)
        n_jobs = self.db.ex("DELETE FROM scheduled WHERE tg_id=? AND product_key=?", args).rowcount
        self.db.ex("DELETE FROM leads WHERE tg_id=? AND product_key=?", args)
        n_ev = self.db.ex("DELETE FROM events WHERE tg_id=? AND product_key=?", args).rowcount
        self.db.ex("DELETE FROM quiz WHERE tg_id=? AND product_key=?", args)
        self.db.ex("DELETE FROM care_optout WHERE tg_id=? AND product_key=?", args)
        n_test = self.db.ex("DELETE FROM orders WHERE tg_id=? AND product_key=? AND is_test=1", args).rowcount
        real = self.db.one("SELECT COUNT(*) c FROM orders WHERE tg_id=? AND product_key=? AND status='paid'", args)["c"]
        tail = ("\nВнимание: есть настоящая оплата этого продукта — по ссылке бот сразу пришлёт полный файл."
                if real else "")
        return (f"Готово: путь по «{self.catalog.get(key).title}» обнулён (событий {n_ev}, дожимов {n_jobs}, "
                f"тестовых заказов {n_test}). Открой ссылку ?start={key} — всё пойдёт как у нового человека.{tail}")

    async def handle_text(self, tg_id: int, username: str | None, first_name: str | None, text: str | None) -> None:
        """Обычное сообщение (текст, стикер, фото…). Если человек сам написал кодовое слово
        (ГАЙД, СХЕМА, АНТИСЛИВ) — молча открываем продукт, как по ссылке. Писать слово бот нигде не предлагает.
        Остальное — show_entry(from_text=True): в режиме link короткое сообщение про ссылку
        не чаще раза в bot.reply_cooldown_minutes, в режиме menu — /help."""
        p, src = self.catalog.by_code_word_src(text)
        if p:
            self.db.log_event(tg_id, p.key, "code_word", self.now())
            # Метка сегмента слова (СХЕМА → g) идёт как хвост ссылки: ?start=mama-g
            await self.start(tg_id, username, first_name, f"{p.key}-{src}" if src else p.key)
            return
        self.db.upsert_user(tg_id, username, first_name, self.now())  # пишет — значит, не заблокировал бота
        if await self._quiz_from_text(tg_id, text):
            return
        match = self._type_from_text(tg_id, text)
        if match:
            await self.show_type(tg_id, match[0].key, match[1].key)
            return
        if await self._forward_from_buyer(tg_id, username, first_name, text):
            return
        await self.show_entry(tg_id, from_text=True)

    def buyer_forward_products(self, tg_id: int) -> list[Product]:
        """Купленные продукты с forward_buyer_messages: сообщения этого человека идут админам."""
        if not self.s.admin_ids:
            return []
        owned = self.db.owned_products(tg_id)
        return [p for k in sorted(owned) if (p := self.catalog.get(k)) and p.forward_buyer_messages]

    async def buyer_file(self, tg_id: int, username: str | None, first_name: str | None, caption: str | None,
                         is_pdf: bool) -> None:
        """Купивший прислал файл или фото (сам файл бот уже переслал админам): подпись админу с id и /reply,
        человеку — короткое «получила» (texts.buyer_file_ack)."""
        prods = self.buyer_forward_products(tg_id)
        if not prods:
            return
        who = html.escape(" ".join(x for x in (first_name, f"@{username}" if username else "") if x) or "без имени")
        self.db.log_event(tg_id, prods[0].key, "review_file" if is_pdf else "buyer_message", self.now())
        note = f"\n\n{html.escape(caption)}" if caption else ""
        await self.notify_admins(
            f"📎 {'Файл на проверку' if is_pdf else 'Фото/файл'} от покупателя ({', '.join(p.short for p in prods)}): "
            f"{who}, id {tg_id} — переслан выше.{note}\n\n"
            + ("Проверка: лист из 5 пунктов, ответ — " if is_pdf else "Ответить: ")
            + f"<code>/reply {tg_id} текст</code>")
        ack = self.ptext(prods[0], "buyer_file_ack").strip()
        if ack:
            self._send_result(tg_id, await self.m.send_text(tg_id, ack))

    async def _forward_from_buyer(self, tg_id: int, username: str | None, first_name: str | None,
                                  text: str | None) -> bool:
        """Купил продукт с forward_buyer_messages — его сообщение уходит админам (ответ: /reply <id> текст),
        автоответа «файлы по ссылке» нет. True — переслали."""
        prods = self.buyer_forward_products(tg_id)
        if not prods:
            return False
        who = html.escape(" ".join(x for x in (first_name, f"@{username}" if username else "") if x) or "без имени")
        body = html.escape(text) if text else "[фото, файл или стикер — бот пересылает только текст]"
        self.db.log_event(tg_id, prods[0].key, "buyer_message", self.now())
        await self.notify_admins(
            f"✉️ Покупатель ({', '.join(p.short for p in prods)}): {who}, id {tg_id}\n\n{body}\n\n"
            f"Ответить: <code>/reply {tg_id} текст</code>")
        return True

    async def admin_reply(self, args: str | None) -> str:
        """Админ-команда /reply <id> <текст>: сообщение человеку от имени бота."""
        parts = (args or "").strip().split(maxsplit=1)
        if len(parts) < 2 or not parts[0].isdigit():
            return "Формат: /reply <id> <текст>"
        tg_id, text = int(parts[0]), parts[1]
        res = await self.m.send_text(tg_id, html.escape(text))
        self._send_result(tg_id, res)
        if res == OK:
            prods = self.buyer_forward_products(tg_id)
            self.db.log_event(tg_id, prods[0].key if prods else None, "admin_reply", self.now())
            return f"Отправлено пользователю {tg_id}."
        return f"Не отправлено ({res})" + (": человек заблокировал бота." if res == BLOCKED else ".")

    def _type_from_text(self, tg_id: int, text: str | None):
        """Человек сам написал название типа («Туман», «стёкло», "«Тишина»") — тот же ответ, что на кнопку.
        Если тип есть у нескольких продуктов — берём тот, чей лид-магнит человек брал последним. Продукт уже
        куплен или не продаётся — обычный ответ на текст (None)."""
        matches = self.catalog.by_type_word(text)
        if not matches:
            return None
        rows = self.db.q("SELECT product_key FROM leads WHERE tg_id=? ORDER BY created_at DESC", (tg_id,))
        order = {r["product_key"]: i for i, r in enumerate(rows)}
        matches.sort(key=lambda m: order.get(m[0].key, len(order)))
        owned = self.db.owned_products(tg_id)
        for product, t in matches:
            if product.key not in owned and product.is_on_sale(self.today()):
                return product, t
        return None

    # ---------------------------------------------------------- самотест в боте (products.<ключ>.quiz)
    # Ход: /start → приветствие с [Начать тест] (нажатие = согласие) → вопросы по одному в ОДНОМ сообщении
    # (editMessageText) → подсчёт → три сообщения: диагноз, PDF самотеста, продажа под тип.
    # Ничья — выбор типа кнопками. Состояние — таблица quiz; шаг зашит в callback_data «q:<продукт>:<шаг>:<балл>»,
    # поэтому старая кнопка и двойное нажатие ничего не ломают (ответ пишется, только если шаг совпал).

    def _quiz_lock(self, tg_id: int, key: str) -> asyncio.Lock:
        return self._quiz_locks.setdefault((tg_id, key), asyncio.Lock())

    def _consented(self, tg_id: int, key: str) -> bool:
        """Человек уже соглашался (нажимал «Получить файл» / «Начать тест») или уже получал файл."""
        if self.db.has_event(tg_id, key, "consent") or self.db.get_quiz(tg_id, key):
            return True
        lead = self.db.one("SELECT magnet_sent FROM leads WHERE tg_id=? AND product_key=?", (tg_id, key))
        return bool(lead and lead["magnet_sent"])

    def _type_name(self, product: Product, type_key: str) -> str:
        t = product.type_by_key(type_key)
        return t.button if t else type_key

    def quiz_scores_line(self, product: Product, scores: dict[str, int]) -> str:
        """«Разгон 3 · Туман 5 · Стекло 2 · Тишина 1»."""
        return " · ".join(f"{self._type_name(product, b.type_key)} {scores[b.letter]}" for b in product.quiz.blocks)

    def quiz_question_text(self, product: Product, step: int) -> str:
        q = product.quiz
        text = f"{self.qtext(product, 'question', n=step + 1, total=q.total)}\n\n{q.questions[step].text}"
        if step == 0 and q.hint:
            text += f"\n\n<i>{q.hint}</i>"
        return text

    def quiz_keyboard(self, product: Product, step: int) -> Keyboard:
        """[Нет] [Иногда] [Да] в одну строку; шаг — в callback_data."""
        return [[Button(a.button, callback=f"q:{product.key}:{step}:{a.value}") for a in product.quiz.answers]]

    def quiz_start_keyboard(self, product: Product, continue_: bool = False) -> Keyboard:
        name = "btn_quiz_continue" if continue_ else "btn_quiz_start"
        text = self.common(name) or ("Продолжить" if continue_ else "Начать тест")
        return [[Button(text, callback=f"qs:{product.key}")]]

    def quiz_offer_keyboard(self, tg_id: int, product: Product, owned: set[str] | None = None) -> Keyboard:
        """Под продажей после теста: [Посмотреть, что внутри] и [Оплатить — 990 ₽]. Пусто — купить нельзя."""
        pay = self.pay_keyboard(tg_id, product, owned)
        if not pay:
            return []
        return ([[self.look_button(product)]] if product.preview_album else []) + pay

    def quiz_offer_text(self, product: Product, type_key: str) -> str:
        """Продажа под тип: «В планере для тебя…» (texts.type_<тип>_offer) + короткий список того, что ещё
        внутри (quiz.offer_stack; пункты, уже названные в абзаце типа, пропускаются) + texts.type_buy."""
        q = product.quiz
        offer = self.ptext(product, f"type_{type_key}_offer").strip()
        seen = visible_text(offer).lower()
        base = self._pbase(product)
        items = [self._fmt(it.text, base) for it in q.stack if not (it.skip_if and it.skip_if.lower() in seen)]
        parts = [offer]
        if items:
            head = self._fmt(q.stack_head, base)
            parts.append((head + "\n" if head else "") + "\n".join(f"{q.stack_bullet} {x}" for x in items))
        buy = self.ptext(product, "type_buy").strip()
        if buy:
            parts.append(buy)
        return "\n\n".join(p for p in parts if p)

    def quiz_diag_text(self, product: Product, row) -> str:
        """Диагноз: «Твой тип — «…»», баллы по блокам, пояснение (везде ≤ 2 / два типа вровень) и
        texts.type_<тип>_diag — узнавание и «✍️ Сделай сегодня». Без оффера."""
        q = product.quiz
        type_key = row["result"]
        scores = q.scores(row["answers"])
        _, _, low = q.outcome(scores)
        tied = row["tie"].split(",") if row["tie"] else []
        name = self._type_name(product, type_key)
        lines = [self.qtext(product, "result_head", type=name), self.quiz_scores_line(product, scores)]
        if low and self.qtext(product, "low_note", type=name):
            lines.append(self.qtext(product, "low_note", type=name))
        if len(tied) == 2:
            other = next(t for t in tied if t != type_key)
            note = self.qtext(product, "tie_two_note", type=name, other=self._type_name(product, other))
            if note:
                lines.append(note)
        return "\n".join(lines) + "\n\n" + self.ptext(product, f"type_{type_key}_diag").strip()

    def quiz_tie_text(self, product: Product, row) -> tuple[str, Keyboard]:
        q = product.quiz
        tied = row["tie"].split(",")
        scores = q.scores(row["answers"])
        top = scores[q.block_of_type(tied[0]).letter]
        per_block = max(sum(1 for x in q.questions if x.block == b.letter) for b in q.blocks)
        names = [f"«{self._type_name(product, t)}»" for t in tied]
        head = self.qtext(product, "tie_question", count=QUIZ_COUNT_RU.get(len(tied), f"{len(tied)} типа"),
                          types=join_ru(names), score=top, max=per_block * max(a.value for a in q.answers),
                          scores=self.quiz_scores_line(product, scores))
        portraits = "\n".join(f"<b>«{self._type_name(product, t)}»</b> — {lower_first(q.block_of_type(t).portrait)}"
                              for t in tied)
        kb = [[Button(self._type_name(product, t), callback=f"qt:{product.key}:{t}")] for t in tied]
        return f"{head}\n\n{portraits}", kb

    async def _strip_keyboard(self, tg_id: int, message_id: int | None) -> None:
        """Убрать кнопки у прошлого сообщения теста (best effort: его кнопки и так безопасны)."""
        if not message_id:
            return
        try:
            await self.m.remove_keyboard(tg_id, message_id)
        except Exception:  # noqa: BLE001 — косметика, не должна ломать тест
            log.exception("Не удалось убрать кнопки у сообщения %s", message_id)

    async def _quiz_show(self, tg_id: int, product: Product, text: str, kb: Keyboard,
                         edit_mid: int | None, old_mid: int | None) -> str:
        """Показать сообщение теста: нажали кнопку (edit_mid) — меняем это же сообщение; написали словом,
        «Продолжить» или правка не удалась — новое сообщение, а у старого убираем кнопки."""
        key = product.key
        if edit_mid:
            res = await self.m.edit_text(tg_id, edit_mid, text, kb)
            if res == OK:
                if old_mid and old_mid != edit_mid:
                    await self._strip_keyboard(tg_id, old_mid)
                self.db.quiz_set_msg(tg_id, key, edit_mid, self.now())
                return OK
            if res == BLOCKED:
                self._send_result(tg_id, res)
                return res
        if old_mid and old_mid != edit_mid:
            await self._strip_keyboard(tg_id, old_mid)
        res, mid = await self.m.send_text_id(tg_id, text, kb)
        self._send_result(tg_id, res)
        if res == OK:
            self.db.quiz_set_msg(tg_id, key, mid, self.now())
        return res

    async def _quiz_entry(self, tg_id: int, product: Product, is_new: bool) -> None:
        """/start продукта с самотестом. Не начинал — приветствие с одной кнопкой [Начать тест]; тест идёт —
        текущий вопрос новым сообщением; ничья не выбрана — выбор типа; пройден — результат ещё раз."""
        key = product.key
        row = self.db.get_quiz(tg_id, key)
        if row and row["finished_at"]:
            if row["result"]:
                await self._quiz_result(tg_id, product, row, None, row["msg_id"])
            else:
                text, kb = self.quiz_tie_text(product, row)
                await self._quiz_show(tg_id, product, text, kb, None, row["msg_id"])
            return
        if row:
            await self._quiz_show(tg_id, product, self.quiz_question_text(product, row["step"]),
                                  self.quiz_keyboard(product, row["step"]), None, row["msg_id"])
            return
        text = product.quiz.intro
        if self.s.consent_mode == "click":
            if not self._consented(tg_id, key):
                text += "\n\n" + self.common("quiz_consent_text")
        elif is_new and (self.s.offer_url or self.s.privacy_url) and self.common("legal_notice"):
            text += "\n\n" + self.common("legal_notice")
        cover = product.quiz.intro_photo
        res = ERROR
        if cover and cover.exists and caption_len(text.strip()) <= TG_CAPTION_MAX:
            # обложка теста: картинка, приветствие подписью и [Начать тест] под ней
            res = await self.m.send_photo(tg_id, cover, text.strip(), self.quiz_start_keyboard(product))
        elif cover and not cover.exists:
            log.warning("Нет обложки теста: %s", cover.path)
        if res == ERROR:
            res = await self.m.send_text(tg_id, text.strip(), self.quiz_start_keyboard(product))
        self._send_result(tg_id, res)
        if self.s.consent_mode != "click" and is_new:
            self.schedule_followups(tg_id, product, self.now())   # notice: лид — с /start, как раньше с PDF

    async def _quiz_guard(self, tg_id: int, product: Product) -> bool:
        """Можно ли сейчас проходить тест: купил — «уже есть», продажи закрыты — «закрыты» (сообщение отправлено)."""
        if product.key in self.db.owned_products(tg_id):
            await self.m.send_text(tg_id, self.common("already_owned", title=product.title))
            return False
        if not product.is_on_sale(self.today()):
            await self._unavailable(tg_id, product)
            return False
        return True

    async def quiz_start(self, tg_id: int, key: str, message_id: int | None = None) -> str | None:
        """[Начать тест] в приветствии, [Начать тест] / [Продолжить] под дожимом. Нажатие = согласие.
        Возвращает текст всплывающей подсказки (или None)."""
        product = self.catalog.get(key)
        if not product or not product.quiz or not await self._quiz_guard(tg_id, product):
            return None
        async with self._quiz_lock(tg_id, key):
            now = self.now()
            row = self.db.get_quiz(tg_id, key)
            if row is None:
                first = not self._consented(tg_id, key)
                self.db.add_lead(tg_id, key, now)
                self.db.log_event(tg_id, key, "consent", now)
                self.db.start_quiz(tg_id, key, now)
                self.db.log_event(tg_id, key, "quiz_start", now)
                if first:
                    self.schedule_followups(tg_id, product, now)
                await self._quiz_show(tg_id, product, self.quiz_question_text(product, 0),
                                      self.quiz_keyboard(product, 0), None, None)
                return None
            if row["finished_at"]:
                if not row["result"]:
                    text, kb = self.quiz_tie_text(product, row)
                    await self._quiz_show(tg_id, product, text, kb, None, row["msg_id"])
                    return None
                return self.common("quiz_toast_done", type=self._type_name(product, row["result"])) or None
            if row["msg_id"] and now - row["updated_at"] < QUIZ_REPEAT_SEC:
                return self.common("quiz_toast_here") or None   # двойное нажатие: вопрос только что пришёл
            await self._quiz_show(tg_id, product, self.quiz_question_text(product, row["step"]),
                                  self.quiz_keyboard(product, row["step"]), None, row["msg_id"])
            return None

    async def quiz_answer(self, tg_id: int, key: str, step: int | None, value: int,
                          message_id: int | None = None) -> str | None:
        """Ответ на вопрос step (None — на текущий: ответ словом). Шаг не совпал — старая кнопка или двойное
        нажатие: ничего не меняем, подсказка «этот вопрос уже позади»."""
        product = self.catalog.get(key)
        q = product.quiz if product else None
        if not q or q.answer_by_value(value) is None or not await self._quiz_guard(tg_id, product):
            return None
        async with self._quiz_lock(tg_id, key):
            row = self.db.get_quiz(tg_id, key)
            if not row:
                return None
            step = row["step"] if step is None else step
            if (row["finished_at"] or row["step"] != step
                    or not self.db.quiz_answer(tg_id, key, step, value, self.now())):
                return self.common("quiz_toast_stale") or None
            # меняем только текущее сообщение теста; нажатие под другим сообщением — ответ новым сообщением
            message_id = message_id if message_id and message_id == row["msg_id"] else None
            if step + 1 < q.total:
                await self._quiz_show(tg_id, product, self.quiz_question_text(product, step + 1),
                                      self.quiz_keyboard(product, step + 1), message_id, row["msg_id"])
                return None
            await self._quiz_finish(tg_id, product, message_id, row["msg_id"])
            return None

    async def _quiz_finish(self, tg_id: int, product: Product, edit_mid: int | None, old_mid: int | None) -> None:
        q, key, now = product.quiz, product.key, self.now()
        row = self.db.get_quiz(tg_id, key)
        result, tied, low = q.outcome(q.scores(row["answers"]))
        self.db.quiz_finish(tg_id, key, now, result, ",".join(tied) or None)
        self.db.log_event(tg_id, key, "quiz_done", now)
        if low:
            self.db.log_event(tg_id, key, "quiz_low", now)
        row = self.db.get_quiz(tg_id, key)
        if tied:
            self.db.log_event(tg_id, key, "quiz_tie", now)
            text, kb = self.quiz_tie_text(product, row)
            await self._quiz_show(tg_id, product, text, kb, edit_mid, old_mid)
            return
        await self._quiz_result(tg_id, product, row, edit_mid, old_mid)

    async def quiz_pick(self, tg_id: int, key: str, type_key: str, message_id: int | None = None) -> str | None:
        """Выбор типа при ничьей (кнопка или название типа словом) — один раз."""
        product = self.catalog.get(key)
        if not product or not product.quiz or not await self._quiz_guard(tg_id, product):
            return None
        async with self._quiz_lock(tg_id, key):
            row = self.db.get_quiz(tg_id, key)
            if (not row or not row["tie"] or row["result"] or type_key not in row["tie"].split(",")
                    or not self.db.quiz_pick(tg_id, key, type_key, self.now())):
                return self.common("quiz_toast_stale") or None
            self.db.log_event(tg_id, key, "quiz_pick", self.now())
            # выбор под вопросом о ничьей — диагноз в том же сообщении; под дожимом — новым сообщением
            message_id = message_id if message_id and message_id == row["msg_id"] else None
            await self._quiz_result(tg_id, product, self.db.get_quiz(tg_id, key), message_id, row["msg_id"])
            return None

    async def _quiz_result(self, tg_id: int, product: Product, row, edit_mid: int | None,
                           old_mid: int | None) -> None:
        """Сообщения подряд: 1) карточка типа с диагнозом в подписи (нет карточки или текст длиннее подписи —
        диагноз текстом, карточка следом), 2) PDF самотеста без кнопки, 3) продажа под тип с
        [Посмотреть, что внутри] и [Оплатить]. Купившему (или после конца продаж) третьего нет."""
        type_key = row["result"]
        if not product.type_by_key(type_key):
            log.error("Самотест %s: тип %r не найден", product.key, type_key)
            return
        if not self.db.has_event(tg_id, product.key, f"quiz_type_{type_key}"):
            self.db.log_event(tg_id, product.key, f"quiz_type_{type_key}", self.now())
        diag = self.quiz_diag_text(product, row)
        card = product.type_by_key(type_key).card
        if card and not card.exists:
            log.warning("Нет карточки типа: %s", card.path)
        if card and card.exists and caption_len(diag) <= TG_CAPTION_MAX:
            # 01.12: карточка «Твой тип срыва — …» и диагноз — одним сообщением: картинка, текст под ней
            if await self._quiz_card_result(tg_id, product, card, diag, edit_mid, old_mid) == BLOCKED:
                return
        else:
            if await self._quiz_show(tg_id, product, diag, [], edit_mid, old_mid) == BLOCKED:
                return
            if card and card.exists:   # диагноз не влез в подпись (1024) — карточка отдельно, как раньше
                res = await self.m.send_photo(tg_id, card, self.qtext(product, "card_caption") or "")
                self._send_result(tg_id, res)
                if res == BLOCKED:
                    return
        kb = self.quiz_offer_keyboard(tg_id, product)
        # quiz.texts.btn_next — продажа не сразу: под PDF кнопка шага, оффер приходит по нажатию (05.12.2026)
        step_btn = self.qtext(product, "btn_next") if kb else ""
        lm = product.lead_magnet
        if lm and lm.exists:
            caption = self.qtext(product, "pdf_caption") or lm.caption
            if step_btn and self.qtext(product, "pdf_caption_next"):
                caption = self.qtext(product, "pdf_caption_next")
            res = await self.m.send_file(tg_id, lm, caption,
                                         [[Button(step_btn, callback=f"qo:{product.key}")]] if step_btn else None)
            self._send_result(tg_id, res)
            if res == BLOCKED:
                return
            if res == OK:
                self.db.mark_magnet_sent(tg_id, product.key)
                if step_btn:
                    return
        elif lm:
            log.warning("Нет файла лид-магнита: %s", lm.path)
        if not kb:
            return
        res = await self.m.send_text(tg_id, self.quiz_offer_text(product, type_key), kb)
        self._send_result(tg_id, res)

    async def quiz_offer(self, tg_id: int, key: str, message_id: int | None = None) -> str | None:
        """Кнопка шага под PDF самотеста (quiz.texts.btn_next) → продажа под тип с [Посмотреть, что внутри]
        и [Оплатить]. Кнопку под PDF снимаем, чтобы второй раз не нажимали."""
        product = self.catalog.get(key)
        if not product or not product.quiz or not await self._quiz_guard(tg_id, product):
            return None
        row = self.db.get_quiz(tg_id, key)
        if not row or not row["result"]:
            return None
        self.db.log_event(tg_id, key, "quiz_next", self.now())
        if message_id:
            await self._strip_keyboard(tg_id, message_id)
        kb = self.quiz_offer_keyboard(tg_id, product)
        if not kb:
            return None
        res = await self.m.send_text(tg_id, self.quiz_offer_text(product, row["result"]), kb)
        self._send_result(tg_id, res)
        return None

    async def _quiz_card_result(self, tg_id: int, product: Product, card: FileSpec, diag: str,
                                edit_mid: int | None, old_mid: int | None) -> str:
        """Итог теста одним сообщением: карточка типа с диагнозом в подписи. Сообщение, в котором шёл тест
        (последний вопрос / выбор при ничьей), убираем — не вышло убрать, снимаем с него кнопки. Фото не ушло —
        диагноз текстом в том же сообщении теста, как раньше, чтобы человек не остался без результата."""
        res = await self.m.send_photo(tg_id, card, diag)
        if res == ERROR:
            return await self._quiz_show(tg_id, product, diag, [], edit_mid, old_mid)
        self._send_result(tg_id, res)
        if res != OK:
            return res
        if edit_mid and await self.m.delete_message(tg_id, edit_mid) != OK:
            await self._strip_keyboard(tg_id, edit_mid)
        if old_mid and old_mid != edit_mid:
            await self._strip_keyboard(tg_id, old_mid)
        self.db.quiz_set_msg(tg_id, product.key, None, self.now())
        return OK

    def _quiz_followup(self, tg_id: int, product: Product, fu: Followup, owned: set[str]) -> tuple[str, Keyboard]:
        """Дожим by_quiz по состоянию теста: не начал → [Начать тест]; бросил на вопросе N → [Продолжить];
        прошёл → [Посмотреть, что внутри] [Оплатить] (ничья не выбрана — ещё и кнопки типов вровень)."""
        q = product.quiz
        row = self.db.get_quiz(tg_id, product.key)
        extra = dict(total=q.total, n=1)
        if row and row["finished_at"]:
            state = "done"
            kb: Keyboard = []
            if row["tie"] and not row["result"]:
                kb = [[Button(self._type_name(product, t), callback=f"qt:{product.key}:{t}")]
                      for t in row["tie"].split(",")]
            pay = self.quiz_offer_keyboard(tg_id, product, owned)
            kb = kb + pay if pay else []
        elif row and row["step"] > 0:
            state = "in_progress"
            extra["n"] = row["step"] + 1
            kb = self.quiz_start_keyboard(product, continue_=True)
        else:
            state = "not_started"
            kb = self.quiz_start_keyboard(product)
        return self.followup_text(product, fu, fu.by_quiz[state], **extra), kb

    async def _quiz_from_text(self, tg_id: int, text: str | None) -> bool:
        """Человек написал «да», «нет», «иногда» во время теста — ответ на текущий вопрос; написал название
        типа, пока ждём выбора при ничьей, — выбор. True — сообщение обработано."""
        rows = self.db.quizzes_of(tg_id)
        if not rows:
            return False
        owned = self.db.owned_products(tg_id)
        norm = normalize_word(text or "")
        for row in rows:
            product = self.catalog.get(row["product_key"])
            if not product or not product.quiz or product.key in owned or not product.is_on_sale(self.today()):
                continue
            if row["finished_at"] is None:
                a = product.quiz.answer_by_word(text)
                if a:
                    self.db.log_event(tg_id, product.key, "quiz_text_answer", self.now())
                    await self.quiz_answer(tg_id, product.key, None, a.value)
                    return True
            elif row["tie"] and not row["result"]:
                t = next((t for t in product.types if t.word == norm and t.key in row["tie"].split(",")), None)
                if t:
                    await self.quiz_pick(tg_id, product.key, t.key)
                    return True
        return False

    # ---------------------------------------------------------- stats
    # ------------------------------------------------------------ дневная сводка
    DAILY_EVENT = "daily_report"

    def _day_bounds(self, day: date) -> tuple[float, float]:
        start = datetime(day.year, day.month, day.day, tzinfo=self.tz)
        return start.timestamp(), (start + timedelta(days=1)).timestamp()

    def _by_source(self, key: str, t0: float | None = None, t1: float | None = None,
                   include_test: bool = False) -> list[tuple[str, int, int, Decimal]]:
        """По меткам ссылок (?start=<ключ>-<метка>) за период или за всё время (t0=None):
        [(метка, пришли людей, оплат, выручка)]. Оплата засчитывается последней метке, по которой
        человек заходил в этот продукт до оплаты; нет метки — «без метки»."""
        rng_e = "" if t0 is None else " AND created_at>=? AND created_at<?"
        rng_o = "" if t0 is None else " AND paid_at>=? AND paid_at<?"
        rng_l = "" if t0 is None else " AND l.created_at>=? AND l.created_at<?"
        span = () if t0 is None else (t0, t1)
        test_filter = "" if include_test else " AND is_test=0"
        rows: dict[str, list] = {}
        for r in self.db.q(f"SELECT substr(event, {len(SRC_EVENT) + 1}) tag, COUNT(DISTINCT tg_id) n FROM events "
                           f"WHERE product_key=? AND event LIKE '{SRC_EVENT}%'{rng_e} GROUP BY tag", (key, *span)):
            rows[r["tag"]] = [int(r["n"]), 0, Decimal(0)]
        no_tag = self.db.one(f"SELECT COUNT(*) FROM leads l WHERE l.product_key=?{rng_l} AND NOT EXISTS "
                             f"(SELECT 1 FROM events e WHERE e.tg_id=l.tg_id AND e.product_key=l.product_key "
                             f"AND e.event LIKE '{SRC_EVENT}%')", (key, *span))
        if no_tag and no_tag[0]:
            rows[SRC_NO_TAG] = [int(no_tag[0]), 0, Decimal(0)]
        for o in self.db.q(f"SELECT tg_id, amount, paid_at FROM orders WHERE status='paid' AND product_key=?"
                           f"{rng_o}{test_filter}", (key, *span)):
            ev = self.db.one(f"SELECT event FROM events WHERE tg_id=? AND product_key=? AND event LIKE '{SRC_EVENT}%' "
                             "AND created_at<=? ORDER BY created_at DESC, id DESC LIMIT 1",
                             (o["tg_id"], key, o["paid_at"]))
            tag = ev[0][len(SRC_EVENT):] if ev else SRC_NO_TAG
            row = rows.setdefault(tag, [0, 0, Decimal(0)])
            row[1] += 1
            row[2] += Decimal(o["amount"])
        ordered = sorted((t for t in rows if t != SRC_NO_TAG), key=lambda t: (-rows[t][1], -rows[t][0], t))
        if SRC_NO_TAG in rows:
            ordered.append(SRC_NO_TAG)
        return [(t, rows[t][0], rows[t][1], rows[t][2]) for t in ordered]

    @staticmethod
    def _source_line(tag: str, came: int, paid: int, rev: Decimal) -> str:
        line = f"{tag} — пришли {came}, оплат {paid}"
        if paid:
            line += f" на {rub(rev)}"
            if came:
                line += f" ({paid / came * 100:.0f}%)"
        return line

    def sources_text(self, include_test: bool = False) -> str:
        """/src — откуда пришли люди и оплаты по меткам ссылок, за всё время, по каждому продукту."""
        lines = ["🔗 Откуда пришли — по меткам в ссылках (всё время)",
                 f"Ссылка с меткой: {self.s.bot_link}?start=КЛЮЧ-МЕТКА, например ?start=plan2027-r1"]
        for key, p in self.catalog.products.items():
            rows = self._by_source(key, include_test=include_test)
            if not rows and not p.active:
                continue
            lines += ["", f"{p.short} ({key})"]
            lines += [f"  {self._source_line(*r)}" for r in rows] or ["  пока никого"]
        if not include_test:
            lines += ["", "Тестовые оплаты не учтены (/src тест — с ними)"]
        return "\n".join(lines)

    def daily_report_text(self, day: date | None = None, include_test: bool = False) -> str:
        """Сводка за один день (по местному времени) — отдельно по каждому продукту бота.
        Цепочка: новые в боте → тест → экран оплаты → «оплатить» → оплаты, плюс после какого дожима купили."""
        day = day or (self.today() - timedelta(days=1))
        t0, t1 = self._day_bounds(day)
        test_filter = "" if include_test else " AND is_test=0"
        wd = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"][day.weekday()]
        lines = [f"📊 Сводка за {day:%d.%m} ({wd}) — по продуктам"]
        total_paid, total_rev = 0, Decimal(0)

        def cnt(sql: str, args=()) -> int:
            r = self.db.one(sql, args)
            return int(r[0] or 0) if r else 0

        for key, p in self.catalog.products.items():
            people = lambda ev, k=key: cnt(  # noqa: E731
                "SELECT COUNT(DISTINCT tg_id) FROM events WHERE product_key=? AND event=? AND created_at>=? AND created_at<?",
                (k, ev, t0, t1))
            new = cnt("SELECT COUNT(*) FROM leads WHERE product_key=? AND created_at>=? AND created_at<?", (key, t0, t1))
            q_start = cnt("SELECT COUNT(*) FROM quiz WHERE product_key=? AND started_at>=? AND started_at<?", (key, t0, t1))
            q_done = cnt("SELECT COUNT(*) FROM quiz WHERE product_key=? AND finished_at>=? AND finished_at<?", (key, t0, t1))
            pay_screen = people("pay_screen")
            clicks = cnt("SELECT COUNT(DISTINCT tg_id) FROM events WHERE product_key=? AND event LIKE 'pay_click_%' "
                         "AND created_at>=? AND created_at<?", (key, t0, t1))
            paid_rows = self.db.q(f"SELECT tg_id, amount, paid_at FROM orders WHERE status='paid' AND product_key=? "
                                  f"AND paid_at>=? AND paid_at<?{test_filter}", (key, t0, t1))
            paid = len(paid_rows)
            rev = sum((Decimal(r["amount"]) for r in paid_rows), Decimal(0))
            stops = people("stop_reminders")
            asked = people("coming_soon")
            if not (new or q_start or pay_screen or clicks or paid or stops or asked):
                if not p.active:
                    continue
                lines += ["", f"{p.short} ({key}) — за день никого"]
                continue
            total_paid += paid
            total_rev += rev
            lines += ["", f"{p.short} ({key})" + ("" if p.active else " [не продаётся: «скоро будет»]"),
                      f"  Новых в боте: {new}"]
            if not p.active:
                lines.append(f"  Спрашивали продукт (людей): {asked}")
                continue
            if p.quiz:
                lines.append(f"  Самотест: начали {q_start}, прошли {q_done}")
            lines.append(f"  Экран оплаты: {pay_screen} · нажали «оплатить»: {clicks} (людей)")
            conv = f" — {paid / new * 100:.1f}% от новых" if new else ""
            lines.append(f"  Оплаты: {paid} на {rub(rev)}{conv}")
            src_rows = self._by_source(key, t0, t1, include_test)
            if any(r[0] != SRC_NO_TAG for r in src_rows):
                lines.append("  По ссылкам:")
                lines += [f"    {self._source_line(*r)}" for r in src_rows]
            if paid and p.followups:
                after: dict[str, int] = {}
                for r in paid_rows:
                    ev = self.db.one("SELECT event FROM events WHERE tg_id=? AND product_key=? AND event LIKE 'followup_%' "
                                     "AND created_at<=? ORDER BY created_at DESC, id DESC LIMIT 1",
                                     (r["tg_id"], key, r["paid_at"]))
                    label = f"после дожима №{int(ev[0].split('_')[1]) + 1}" if ev else "до дожимов"
                    after[label] = after.get(label, 0) + 1
                lines.append("  Когда купили: " + ", ".join(f"{k} — {v}" for k, v in sorted(after.items())))
            if p.followups:
                lines.append(f"  Нажали «Не напоминать»: {stops}")
            all_leads = cnt("SELECT COUNT(*) FROM leads WHERE product_key=?", (key,))
            all_paid = self.db.q(f"SELECT amount FROM orders WHERE status='paid' AND product_key=?{test_filter}", (key,))
            lines.append(f"  С запуска: новых {all_leads}, оплат {len(all_paid)}, "
                         f"выручка {rub(sum((Decimal(r['amount']) for r in all_paid), Decimal(0)))}")
        lines += ["", f"Итого за день: оплат {total_paid}, выручка {rub(total_rev)}"]
        if not include_test:
            n_test = cnt("SELECT COUNT(*) FROM orders WHERE status='paid' AND is_test=1 AND paid_at>=? AND paid_at<?",
                         (t0, t1))
            if n_test:
                lines.append(f"Тестовых оплат не учтено: {n_test}")
        lines.append("Подробно по всем шагам — /stats · по ссылкам за всё время — /src")
        return "\n".join(lines)

    async def maybe_send_daily_report(self) -> bool:
        """Раз в день в DAILY_REPORT_AT (местное время) шлёт админам сводку за вчера. Повтор после рестарта не шлёт."""
        at = self.s.daily_report_at
        if not at or not self.s.admin_ids:
            return False
        now_dt = datetime.fromtimestamp(self.now(), self.tz)
        if (now_dt.hour, now_dt.minute) < at:
            return False
        tag = f"{self.DAILY_EVENT}:{now_dt.date():%Y-%m-%d}"
        if self.db.one("SELECT 1 FROM events WHERE event=? LIMIT 1", (tag,)):
            return False
        self.db.log_event(None, None, tag, self.now())
        await self.notify_admins(self.daily_report_text(now_dt.date() - timedelta(days=1)))
        return True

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
            if p.flow == "gift_offer":
                # шаги короткой цепочки (20.12.2026): подарок → оффер → нажали «Оплатить» → оплатили; людей.
                # Тестовые аккаунты bot.stats_exclude в шагах не считаем (Коуч, 21.12.2026).
                excl = ""
                if self.catalog.stats_exclude and not include_test:
                    excl = " AND tg_id NOT IN (" + ",".join(str(int(x)) for x in sorted(self.catalog.stats_exclude)) + ")"

                def step_counts(since: float) -> list[int]:
                    ev = lambda cond: cnt(  # noqa: E731
                        f"SELECT COUNT(DISTINCT tg_id) FROM events WHERE product_key=? AND {cond} AND created_at>=?"
                        f"{excl}", (key, since))
                    return [ev("event='gift'"), ev("event='offer'"), ev("event LIKE 'pay_click_%'"),
                            cnt(f"SELECT COUNT(DISTINCT tg_id) FROM orders WHERE status='paid' AND product_key=? "
                                f"AND paid_at>=?{test_filter}{excl}", (key, since))]
                all_t, week_t = step_counts(0), step_counts(week)
                names = ("подарок", "оффер", "нажали «Оплатить»", "оплатили")
                lines.append("  Шаги (людей, всё время / 7 дней): " + " → ".join(
                    f"{n} {a} / {w}" for n, a, w in zip(names, all_t, week_t)))
                # По дням запуска (когорта — день подарка): из получивших подарок в этот день сколько дошли дальше
                gifts = self.db.q("SELECT tg_id, MIN(created_at) t FROM events WHERE product_key=? AND event='gift'"
                                  f"{excl} GROUP BY tg_id", (key,))
                by_day: dict[date, list[int]] = {}
                for r in gifts:
                    by_day.setdefault(datetime.fromtimestamp(r["t"], self.tz).date(), []).append(r["tg_id"])
                if by_day:
                    lines.append("  По дням подарка (подарок → оффер → нажали «Оплатить» → оплатили):")
                for d in sorted(by_day)[-8:]:
                    ids = by_day[d]
                    marks = ",".join("?" * len(ids))
                    reach = lambda cond: cnt(  # noqa: E731
                        f"SELECT COUNT(DISTINCT tg_id) FROM events WHERE product_key=? AND {cond} "
                        f"AND tg_id IN ({marks})", (key, *ids))
                    paid_d = cnt(f"SELECT COUNT(DISTINCT tg_id) FROM orders WHERE status='paid' AND product_key=?"
                                 f"{test_filter} AND tg_id IN ({marks})", (key, *ids))
                    offer_d, click_d = reach("event='offer'"), reach("event LIKE 'pay_click_%'")
                    lines.append(f"    {d.strftime('%d.%m')}: {len(ids)} → {offer_d} → {click_d} → {paid_d}")
                if p.pre_question:
                    # ставка №1: вопрос показан → нажат (по кнопкам) → оффер → «Оплатить» → оплата; людей
                    def q_counts(since: float) -> tuple[int, list[int], int, int, int]:
                        shown_sql = ("SELECT tg_id FROM events WHERE product_key=? AND event='question_shown' "
                                     f"AND created_at>=?{excl}")
                        among = lambda cond: cnt(  # noqa: E731
                            f"SELECT COUNT(DISTINCT tg_id) FROM events WHERE product_key=? AND {cond} "
                            f"AND tg_id IN ({shown_sql})", (key, key, since))
                        shown = cnt(f"SELECT COUNT(DISTINCT tg_id) FROM ({shown_sql})", (key, since))
                        per = [among(f"event='question_answer_{i}'") for i in range(len(p.pre_question.buttons))]
                        paid_q = cnt(f"SELECT COUNT(DISTINCT tg_id) FROM orders WHERE status='paid' AND product_key=?"
                                     f"{test_filter} AND tg_id IN ({shown_sql})", (key, key, since))
                        return (shown, per, among("event='question_timeout'"), among("event='lead_after_question'"),
                                among("event='offer'"), among("event LIKE 'pay_click_%'"), paid_q)
                    for label, since in (("всё время", 0), ("7 дней", week)):
                        shown, per, silent, pdf_q, off_q, click_q, paid_q = q_counts(since)
                        btns = ", ".join(f"«{b.label}» {n}" for b, n in zip(p.pre_question.buttons, per))
                        pdf_part = f" → PDF {pdf_q}" if p.pre_question.gift_prompt else ""
                        lines.append(f"  Вопрос перед оффером ({label}, людей): показан {shown} → нажали {sum(per)} "
                                     f"({btns}), промолчали {silent}{pdf_part} → оффер {off_q} → нажали «Оплатить» "
                                     f"{click_q} → оплатили {paid_q}")
                    if p.pre_question.prompt_fold or p.pre_question.prompt_page:
                        g_sql = f"SELECT tg_id FROM events WHERE product_key=? AND event='gift' AND created_at>=?{excl}"
                        parts_ = []
                        for label, since in (("всё время", 0), ("7 дней", week)):
                            got = cnt(f"SELECT COUNT(DISTINCT tg_id) FROM ({g_sql})", (key, since))
                            cp = cnt("SELECT COUNT(DISTINCT tg_id) FROM events WHERE product_key=? AND "
                                     f"event='prompt_copy' AND tg_id IN ({g_sql})", (key, key, since))
                            parts_.append(f"{label}: получили {got} → нажали «Скопировать промпт» {cp}")
                        lines.append("  Промпт 1 (людей): " + "; ".join(parts_))
            if p.review_first_n or p.forward_buyer_messages:
                ev_n = lambda ev: cnt("SELECT COUNT(*) FROM events WHERE product_key=? AND event=?", (key, ev))  # noqa: E731
                invited = cnt("SELECT COUNT(DISTINCT tg_id) FROM events WHERE product_key=? AND event='review_invited'",
                              (key,))
                lines.append(f"  Проверка файла (первым {p.review_first_n}): пригласили {invited}, "
                             f"файлов на проверку: {ev_n('review_file')}, сообщений: {ev_n('buyer_message')}, "
                             f"ответов: {ev_n('admin_reply')}")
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
            people = lambda ev: cnt("SELECT COUNT(DISTINCT tg_id) FROM events WHERE product_key=? AND event=?",  # noqa: E731
                                    (key, ev))
            if p.types:
                lines.append("  Нажали «мой тип» (людей): " + ", ".join(f"{t.button} — {people(f'type_{t.key}')}"
                                                                     for t in p.types))
            if p.preview_album or p.texts.get("faq"):
                lines.append(f"  Смотрели альбом: {people('preview_album')}; экран оплаты: {people('pay_screen')}; "
                             f"«Вопросы»: {people('faq')} (людей)")
            if p.quiz:
                started = cnt("SELECT COUNT(*) FROM quiz WHERE product_key=?", (key,))
                done = cnt("SELECT COUNT(*) FROM quiz WHERE product_key=? AND finished_at IS NOT NULL", (key,))
                done_pct = f" ({done / started * 100:.0f}%)" if started else ""
                by_type = {r["result"]: r["c"] for r in self.db.q(
                    "SELECT result, COUNT(*) c FROM quiz WHERE product_key=? AND result IS NOT NULL GROUP BY result",
                    (key,))}
                waiting = cnt("SELECT COUNT(*) FROM quiz WHERE product_key=? AND finished_at IS NOT NULL "
                              "AND result IS NULL", (key,))
                paid_after = cnt(
                    "SELECT COUNT(*) FROM quiz q WHERE q.product_key=? AND q.finished_at IS NOT NULL AND EXISTS "
                    "(SELECT 1 FROM orders o WHERE o.tg_id=q.tg_id AND o.status='paid'"
                    f"{test_filter.replace('is_test', 'o.is_test')} "
                    "AND (',' || o.items || ',') LIKE ('%,' || q.product_key || ',%'))", (key,))
                q_conv = f"{paid_after / done * 100:.1f}%" if done else "—"
                lines += [
                    f"  Самотест в боте: начали {started}, прошли {done}{done_pct}, бросили {started - done}",
                    "  Типы по итогам теста (людей): "
                    + ", ".join(f"{self._type_name(p, b.type_key)} — {by_type.get(b.type_key, 0)}"
                                for b in p.quiz.blocks)
                    + (f"; из них «везде ≤ {p.quiz.low_max}»: {people('quiz_low')}" if p.quiz.low_type else "")
                    + f"; ничья → выбрали сами: {people('quiz_pick')}"
                    + (f", ещё не выбрали: {waiting}" if waiting else ""),
                    f"  Конверсия «прошёл тест → оплатил»: {paid_after} из {done} ({q_conv})",
                ]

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
