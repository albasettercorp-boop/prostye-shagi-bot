"""Настройки из .env и каталог продуктов из products.yaml.

Секреты (токен бота, логин и пароли Robokassa) читаются ТОЛЬКО из переменных
окружения. В коде и в products.yaml их нет.
"""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import yaml

log = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# Telegram deep-link: «A-Z, a-z, 0-9, _ and - are allowed», до 64 символов
# https://core.telegram.org/bots/features#deep-linking
# Ограничиваем 32 символами: ключ ещё входит в callback_data кнопок («stop:<ключ>»),
# а там лимит 1-64 байта (https://core.telegram.org/bots/api#inlinekeyboardbutton).
PRODUCT_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")

# Robokassa: Description — «до 100 символов, без спецсимволов»
# https://docs.robokassa.ru/ru/pay-interface
# Что такое «спецсимволы», в документации не уточняется, поэтому разрешаем
# только буквы, цифры, пробел и . , - ( )
RK_DESCRIPTION_RE = re.compile(r"^[0-9A-Za-zА-Яа-яЁё .,()\-]+$")
RK_DESCRIPTION_MAX = 100

HASH_ALGOS = ("md5", "ripemd160", "sha1", "sha256", "sha384", "sha512")

# Как человек попадает к продукту (bot.start_mode в products.yaml):
#   link — только по ссылке ?start=<ключ> (из автоответа или шапки профиля); меню продуктов не показывается
#   menu — старый режим: /start без параметра показывает меню выбора продукта
START_MODES = ("link", "menu")


class ConfigError(Exception):
    pass


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _env_bool(name: str, default: bool = False) -> bool:
    raw = _env(name)
    if not raw:
        return default
    return raw.lower() in ("1", "true", "yes", "on", "да")


def _env_int(name: str, default: int) -> int:
    raw = _env(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as e:
        raise ConfigError(f"{name} должно быть целым числом, сейчас: {raw!r}") from e


@dataclass
class Settings:
    bot_token: str = ""
    bot_username: str = ""
    admin_ids: tuple[int, ...] = ()
    public_base_url: str = "http://127.0.0.1:8080"
    http_host: str = "127.0.0.1"
    http_port: int = 8080
    db_path: Path = PROJECT_ROOT / "data" / "bot.sqlite3"
    products_file: Path = PROJECT_ROOT / "products.yaml"
    public_dir: Path = PROJECT_ROOT / "public"

    rk_merchant_login: str = ""
    rk_password1: str = ""
    rk_password2: str = ""
    rk_test_password1: str = ""
    rk_test_password2: str = ""
    rk_is_test: bool = True
    rk_hash_algo: str = "md5"
    rk_send_receipt: bool = False
    rk_receipt_tax: str = "none"
    rk_receipt_sno: str = ""
    rk_culture: str = "ru"
    rk_inv_id_start: int = 100000

    link_secret: str = ""
    offer_url: str = ""
    privacy_url: str = ""
    support_contact: str = ""

    timezone: str = "Europe/Moscow"
    quiet_hours: tuple[int, int] | None = (21, 10)
    consent_mode: str = "notice"  # notice | click
    scheduler_interval_sec: int = 20

    def rk_passwords(self, is_test: bool) -> tuple[str, str]:
        """Пароли №1 и №2 для боевого или тестового режима.

        В тестовом режиме Robokassa использует отдельные тестовые пароли
        (https://docs.robokassa.ru/ru/testing-mode).
        """
        if is_test:
            return self.rk_test_password1, self.rk_test_password2
        return self.rk_password1, self.rk_password2

    @property
    def bot_link(self) -> str:
        return f"https://t.me/{self.bot_username}" if self.bot_username else "https://t.me/"

    def check_for_run(self) -> list[str]:
        """Что не заполнено для боевого запуска (список проблем)."""
        problems = []
        if not self.bot_token:
            problems.append("BOT_TOKEN не задан")
        if not self.rk_merchant_login:
            problems.append("RK_MERCHANT_LOGIN не задан")
        p1, p2 = self.rk_passwords(self.rk_is_test)
        mode = "тестовые (RK_TEST_PASSWORD1/2)" if self.rk_is_test else "боевые (RK_PASSWORD1/2)"
        if not p1 or not p2:
            problems.append(f"Пароли Robokassa {mode} не заданы")
        if not self.link_secret or len(self.link_secret) < 16:
            problems.append("LINK_SECRET не задан или короче 16 символов")
        if not self.public_base_url.startswith("https://"):
            problems.append("PUBLIC_BASE_URL должен начинаться с https:// (для боевого режима)")
        if not self.admin_ids:
            problems.append("ADMIN_IDS не задан — уведомления об оплатах некому слать")
        return problems


def _parse_quiet_hours(raw: str) -> tuple[int, int] | None:
    raw = raw.strip()
    if not raw or raw.lower() in ("off", "no", "0", "нет"):
        return None
    m = re.fullmatch(r"(\d{1,2})\s*-\s*(\d{1,2})", raw)
    if not m:
        raise ConfigError(f"QUIET_HOURS в формате '23-9', сейчас: {raw!r}")
    a, b = int(m.group(1)), int(m.group(2))
    if not (0 <= a <= 23 and 0 <= b <= 23) or a == b:
        raise ConfigError(f"QUIET_HOURS: часы 0..23 и не равны друг другу, сейчас: {raw!r}")
    return a, b


def load_settings() -> Settings:
    """Читает настройки из окружения (.env подгружается в main.py)."""
    admin_raw = _env("ADMIN_IDS")
    try:
        admin_ids = tuple(int(x) for x in re.split(r"[,\s]+", admin_raw) if x)
    except ValueError as e:
        raise ConfigError(f"ADMIN_IDS — числа через запятую, сейчас: {admin_raw!r}") from e

    algo = _env("RK_HASH_ALGO", "md5").lower()
    if algo not in HASH_ALGOS:
        raise ConfigError(f"RK_HASH_ALGO должен быть одним из {HASH_ALGOS}, сейчас: {algo!r}")

    consent = _env("CONSENT_MODE", "notice").lower()
    if consent not in ("notice", "click"):
        raise ConfigError("CONSENT_MODE: notice или click")

    def _path(name: str, default: Path) -> Path:
        raw = _env(name)
        if not raw:
            return default
        p = Path(raw)
        return p if p.is_absolute() else PROJECT_ROOT / p

    return Settings(
        bot_token=_env("BOT_TOKEN"),
        bot_username=_env("BOT_USERNAME").lstrip("@"),
        admin_ids=admin_ids,
        public_base_url=_env("PUBLIC_BASE_URL", "http://127.0.0.1:8080").rstrip("/"),
        http_host=_env("HTTP_HOST", "127.0.0.1"),
        http_port=_env_int("HTTP_PORT", 8080),
        db_path=_path("DB_PATH", PROJECT_ROOT / "data" / "bot.sqlite3"),
        products_file=_path("PRODUCTS_FILE", PROJECT_ROOT / "products.yaml"),
        public_dir=_path("PUBLIC_DIR", PROJECT_ROOT / "public"),
        rk_merchant_login=_env("RK_MERCHANT_LOGIN"),
        rk_password1=_env("RK_PASSWORD1"),
        rk_password2=_env("RK_PASSWORD2"),
        rk_test_password1=_env("RK_TEST_PASSWORD1"),
        rk_test_password2=_env("RK_TEST_PASSWORD2"),
        rk_is_test=_env_bool("RK_IS_TEST", True),
        rk_hash_algo=algo,
        rk_send_receipt=_env_bool("RK_SEND_RECEIPT", False),
        rk_receipt_tax=_env("RK_RECEIPT_TAX", "none"),
        rk_receipt_sno=_env("RK_RECEIPT_SNO"),
        rk_culture=_env("RK_CULTURE", "ru"),
        rk_inv_id_start=_env_int("RK_INV_ID_START", 100000),
        link_secret=_env("LINK_SECRET"),
        offer_url=_env("OFFER_URL"),
        privacy_url=_env("PRIVACY_URL"),
        support_contact=_env("SUPPORT_CONTACT"),
        timezone=_env("TIMEZONE", "Europe/Moscow"),
        quiet_hours=_parse_quiet_hours(_env("QUIET_HOURS", "21-10")),
        consent_mode=consent,
        scheduler_interval_sec=_env_int("SCHEDULER_INTERVAL_SEC", 20),
    )


# ---------------------------------------------------------------- каталог


@dataclass
class FileSpec:
    path: Path
    filename: str
    caption: str = ""

    @property
    def exists(self) -> bool:
        return self.path.is_file()


@dataclass
class Followup:
    """Дожим до покупки. Ровно один из способов задать момент:
    - delay_minutes: N        — через N минут после лид-магнита;
    - day: N + at: "ЧЧ:ММ"    — на N-й календарный день после лид-магнита в это время;
    - on_date: ГГГГ-ММ-ДД + at — в конкретную дату (только тем, кто взял лид-магнит
      не позже чем за min_days_after_lead дней до неё, чтобы не наслаиваться на цепочку).
    Тихие часы (QUIET_HOURS) соблюдаются всегда."""
    text: str
    delay_minutes: int | None = None
    day: int | None = None
    at: tuple[int, int] | None = None
    on_date: date | None = None
    min_days_after_lead: int = 5

    @property
    def order_key(self) -> tuple[int, int]:
        if self.on_date:
            return 1, self.on_date.toordinal()
        if self.day is not None and self.at:
            return 0, self.day * 1440 + self.at[0] * 60 + self.at[1]
        return 0, self.delay_minutes or 0


@dataclass
class Bundle:
    with_key: str
    price: Decimal
    button: str = ""
    rk_description: str = ""


@dataclass
class Upsell:
    product_key: str
    price: Decimal
    valid_hours: float
    text: str
    button: str = ""
    reminder_hours_before_end: float | None = None
    reminder_text: str = ""


@dataclass
class CareStep:
    """Напоминание покупателю: через after_days дней после покупки или в дату on_date.
    force=True — отправить, даже если с прошлого напоминания не прошёл min_gap
    (тихие часы соблюдаются всегда)."""
    text: str
    after_days: int | None = None
    on_date: date | None = None
    force: bool = False


@dataclass
class Release:
    """Сообщение покупателям о выходе новых материалов (админ-команда /notify_release)."""
    text: str
    send_file: bool = True
    force: bool = True


def normalize_word(text: str) -> str:
    """«Анти-слив!» -> «АНТИСЛИВ»: верхний регистр, Ё=Е, только буквы и цифры."""
    return re.sub(r"[^0-9A-ZА-Я]", "", text.upper().replace("Ё", "Е"))


def _parse_time(value: Any, where: str) -> tuple[int, int]:
    if isinstance(value, int):  # YAML 1.1 читает 12:00 без кавычек как 720 (минуты)
        h, m = divmod(value, 60)
    else:
        mt = re.fullmatch(r"(\d{1,2}):(\d{2})", str(value).strip())
        if not mt:
            raise ConfigError(f"{where}: время в формате ЧЧ:ММ, сейчас: {value!r}")
        h, m = int(mt.group(1)), int(mt.group(2))
    if not (0 <= h <= 23 and 0 <= m <= 59):
        raise ConfigError(f"{where}: неверное время {value!r}")
    return h, m


def _parse_date(value: Any, where: str) -> date:
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value))
    except ValueError as e:
        raise ConfigError(f"{where}: дата в формате ГГГГ-ММ-ДД, сейчас: {value!r}") from e


@dataclass
class Product:
    key: str
    title: str
    short: str
    price: Decimal
    rk_description: str
    lead_magnet: FileSpec | None
    paid: FileSpec
    texts: dict[str, str]
    paid_extra: list[FileSpec] = field(default_factory=list)  # доп. файлы после основного (форматы, бонусы)
    care_start: date | None = None  # день 1 отсчёта after_days, если куплено раньше этой даты
    followups: list[Followup] = field(default_factory=list)
    bundle: Bundle | None = None
    upsell: Upsell | None = None
    active: bool = True
    in_menu: bool = True
    sale_until: date | None = None
    care: list[CareStep] = field(default_factory=list)
    release: Release | None = None
    code_word: str = ""

    def is_on_sale(self, today: date) -> bool:
        if not self.active:
            return False
        if self.sale_until and today > self.sale_until:
            return False
        return True

    def text(self, name: str, **fmt: Any) -> str:
        raw = self.texts.get(name, "")
        if not raw:
            return ""
        try:
            return raw.format(**fmt)
        except (KeyError, IndexError, ValueError):
            log.warning("Не удалось подставить переменные в текст %s/%s", self.key, name)
            return raw


@dataclass
class Catalog:
    bot_name: str
    common: dict[str, str]
    products: dict[str, Product]
    support: str = ""
    care_min_gap_hours: float = 72.0
    care_quiet_hours: tuple[int, int] | None = (21, 10)
    care_send_time: tuple[int, int] = (12, 0)
    start_mode: str = "link"                # link | menu (см. START_MODES)
    reply_cooldown_minutes: float = 10.0    # ответ на произвольный текст — не чаще раза в N минут на человека

    def by_code_word(self, text: str | None) -> Product | None:
        norm = normalize_word(text or "")
        if not norm:
            return None
        for p in self.products.values():
            if p.code_word and normalize_word(p.code_word) == norm:
                return p
        return None

    def get(self, key: str | None) -> Product | None:
        if not key:
            return None
        return self.products.get(key)

    def common_text(self, name: str, **fmt: Any) -> str:
        raw = self.common.get(name, "")
        try:
            return raw.format(**fmt)
        except (KeyError, IndexError, ValueError):
            return raw


def _money(value: Any, where: str) -> Decimal:
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError) as e:
        raise ConfigError(f"{where}: цена должна быть числом, сейчас: {value!r}") from e
    if d <= 0:
        raise ConfigError(f"{where}: цена должна быть больше 0")
    if d != d.quantize(Decimal("0.01")):
        raise ConfigError(f"{where}: не больше двух знаков после точки")
    return d


def check_rk_description(text: str, where: str) -> str:
    text = " ".join(text.split())
    if not text:
        raise ConfigError(f"{where}: пустое описание для Robokassa")
    if len(text) > RK_DESCRIPTION_MAX:
        raise ConfigError(
            f"{where}: описание для Robokassa длиннее {RK_DESCRIPTION_MAX} символов ({len(text)})"
        )
    if not RK_DESCRIPTION_RE.match(text):
        raise ConfigError(
            f"{where}: в описании для Robokassa только буквы, цифры, пробел и . , - ( ). "
            f"Сейчас: {text!r}"
        )
    return text


def _file(raw: dict | None, where: str, root: Path) -> FileSpec | None:
    if not raw:
        return None
    if "file" not in raw:
        raise ConfigError(f"{where}: нет поля file")
    p = Path(raw["file"])
    if not p.is_absolute():
        p = root / p
    return FileSpec(path=p, filename=str(raw.get("filename") or p.name), caption=str(raw.get("caption") or ""))


def _parse_followups(items: list, where: str, sale_until: date | None) -> list[Followup]:
    followups: list[Followup] = []
    for i, fu in enumerate(items):
        w = f"{where}.followups[{i}]"
        if not isinstance(fu, dict):
            raise ConfigError(f"{w}: ожидается блок с полями")
        text = str(fu.get("text") or "")
        if not text.strip():
            raise ConfigError(f"{w}: пустой text")
        kinds = [k for k in ("delay_minutes", "day", "on_date") if fu.get(k) is not None]
        if len(kinds) != 1:
            raise ConfigError(f"{w}: нужно ровно одно из delay_minutes, day (+ at) или on_date (+ at)")
        at = _parse_time(fu["at"], f"{w}.at") if fu.get("at") is not None else None
        kind = kinds[0]
        if kind == "delay_minutes":
            delay = int(fu["delay_minutes"])
            if delay <= 0:
                raise ConfigError(f"{w}: delay_minutes должно быть > 0")
            if at:
                raise ConfigError(f"{w}: at не используется вместе с delay_minutes")
            followups.append(Followup(text=text, delay_minutes=delay))
        elif kind == "day":
            day = int(fu["day"])
            if day < 1:
                raise ConfigError(f"{w}: day должно быть >= 1 (1 = завтра)")
            if not at:
                raise ConfigError(f"{w}: для day нужно время at: \"ЧЧ:ММ\"")
            followups.append(Followup(text=text, day=day, at=at))
        else:
            d = _parse_date(fu["on_date"], f"{w}.on_date")
            if not at:
                raise ConfigError(f"{w}: для on_date нужно время at: \"ЧЧ:ММ\"")
            min_days = int(fu.get("min_days_after_lead", 5))
            if min_days < 1:
                raise ConfigError(f"{w}: min_days_after_lead должно быть >= 1")
            if sale_until and d > sale_until:
                raise ConfigError(f"{w}: on_date {d} позже sale_until {sale_until} — продажи уже закрыты")
            followups.append(Followup(text=text, on_date=d, at=at, min_days_after_lead=min_days))
    followups.sort(key=lambda x: x.order_key)
    last_day = max([f.day for f in followups if f.day] +
                   [-(-f.delay_minutes // 1440) for f in followups if f.delay_minutes] + [0])
    for f in followups:
        if f.on_date and f.min_days_after_lead <= last_day:
            log.warning(
                "%s.followups: дата %s может прийти вместе с цепочкой (min_days_after_lead=%s, "
                "последний дожим цепочки — на %s-й день)", where, f.on_date, f.min_days_after_lead, last_day)
    return followups


def load_catalog(path: Path, root: Path = PROJECT_ROOT) -> Catalog:
    with open(path, encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}

    bot = data.get("bot") or {}
    raw_products = data.get("products") or {}
    if not raw_products:
        raise ConfigError("В products.yaml нет ни одного продукта")

    products: dict[str, Product] = {}
    for key, raw in raw_products.items():
        key = str(key)
        where = f"products.{key}"
        if not PRODUCT_KEY_RE.match(key):
            raise ConfigError(f"{where}: ключ продукта — только A-Z a-z 0-9 _ - (до 32 символов), это deep-link")
        for req in ("title", "price", "paid"):
            if req not in raw:
                raise ConfigError(f"{where}: нет обязательного поля {req}")
        paid = _file(raw["paid"], f"{where}.paid", root)
        assert paid is not None
        paid_extra = []
        for j, ex in enumerate(raw["paid"].get("extra") or []):
            spec = _file(ex, f"{where}.paid.extra[{j}]", root)
            if spec:
                paid_extra.append(spec)
        care_start = raw.get("care_start")
        if care_start:
            care_start = _parse_date(care_start, f"{where}.care_start")
        bundle = None
        if raw.get("bundle"):
            b = raw["bundle"]
            bundle = Bundle(
                with_key=str(b.get("with", "")),
                price=_money(b.get("price"), f"{where}.bundle.price"),
                button=str(b.get("button") or ""),
                rk_description=str(b.get("rk_description") or ""),
            )
        upsell = None
        if raw.get("upsell"):
            u = raw["upsell"]
            rem = u.get("reminder_hours_before_end")
            upsell = Upsell(
                product_key=str(u.get("product", "")),
                price=_money(u.get("price"), f"{where}.upsell.price"),
                valid_hours=float(u.get("valid_hours", 24)),
                text=str(u.get("text") or ""),
                button=str(u.get("button") or ""),
                reminder_hours_before_end=float(rem) if rem not in (None, "", False) else None,
                reminder_text=str(u.get("reminder_text") or ""),
            )
        sale_until = raw.get("sale_until")
        if sale_until:
            sale_until = _parse_date(sale_until, f"{where}.sale_until")
        care = []
        for i, c in enumerate(raw.get("after_purchase") or []):
            w = f"{where}.after_purchase[{i}]"
            has_days, has_date = c.get("after_days") is not None, c.get("on_date") is not None
            if has_days == has_date:
                raise ConfigError(f"{w}: нужно ровно одно из after_days или on_date")
            text = str(c.get("text") or "").strip()
            if not text:
                raise ConfigError(f"{w}: пустой text")
            days = None
            if has_days:
                days = int(c["after_days"])
                if days < 1:
                    raise ConfigError(f"{w}: after_days должно быть >= 1")
            care.append(CareStep(
                text=text, after_days=days,
                on_date=_parse_date(c["on_date"], f"{w}.on_date") if has_date else None,
                force=bool(c.get("force", False)),
            ))
        release = None
        if raw.get("release"):
            r = raw["release"]
            if not str(r.get("text") or "").strip():
                raise ConfigError(f"{where}.release: пустой text")
            release = Release(text=str(r["text"]).strip(), send_file=bool(r.get("send_file", True)),
                              force=bool(r.get("force", True)))
        followups = _parse_followups(raw.get("followups") or [], where, sale_until)

        title = str(raw["title"])
        products[key] = Product(
            key=key,
            title=title,
            short=str(raw.get("short") or title),
            price=_money(raw["price"], f"{where}.price"),
            rk_description=check_rk_description(
                str(raw.get("rk_description") or title), f"{where}.rk_description"
            ),
            lead_magnet=_file(raw.get("lead_magnet"), f"{where}.lead_magnet", root),
            paid=paid,
            paid_extra=paid_extra,
            care_start=care_start or None,
            texts={str(k): str(v) for k, v in (raw.get("texts") or {}).items()},
            followups=followups,
            bundle=bundle,
            upsell=upsell,
            active=bool(raw.get("active", True)),
            in_menu=bool(raw.get("in_menu", True)),
            sale_until=sale_until,
            care=care,
            release=release,
            code_word=str(raw.get("code_word") or ""),
        )

    # Связки: проверяем ссылки на другие продукты
    for p in products.values():
        if p.bundle:
            other = products.get(p.bundle.with_key)
            if not other:
                raise ConfigError(f"products.{p.key}.bundle.with: нет продукта {p.bundle.with_key!r}")
            if other.key == p.key:
                raise ConfigError(f"products.{p.key}.bundle.with: нельзя связать продукт сам с собой")
            full = p.price + other.price
            if p.bundle.price >= full:
                log.warning(
                    "products.%s.bundle.price (%s) не меньше суммы цен (%s) — пакет невыгоден",
                    p.key, p.bundle.price, full,
                )
            desc = p.bundle.rk_description or f"Комплект {p.short} и {other.short}"
            p.bundle.rk_description = check_rk_description(desc[:RK_DESCRIPTION_MAX], f"products.{p.key}.bundle.rk_description")
        if p.upsell:
            other = products.get(p.upsell.product_key)
            if not other:
                raise ConfigError(f"products.{p.key}.upsell.product: нет продукта {p.upsell.product_key!r}")
            if other.key == p.key:
                raise ConfigError(f"products.{p.key}.upsell.product: нельзя предлагать тот же продукт")
            if p.upsell.price >= other.price:
                log.warning(
                    "products.%s.upsell.price (%s) не ниже обычной цены %s (%s)",
                    p.key, p.upsell.price, other.key, other.price,
                )
            if p.bundle and p.bundle.with_key == other.key and p.price + p.upsell.price < p.bundle.price:
                log.warning(
                    "products.%s: «продукт + разовое предложение» (%s) дешевле пакета (%s) — пакет теряет смысл",
                    p.key, p.price + p.upsell.price, p.bundle.price,
                )
            if p.upsell.valid_hours <= 0:
                raise ConfigError(f"products.{p.key}.upsell.valid_hours должно быть > 0")

    # Кодовые слова: без повторов
    seen: dict[str, str] = {}
    for p in products.values():
        if not p.code_word:
            continue
        norm = normalize_word(p.code_word)
        if not norm:
            raise ConfigError(f"products.{p.key}.code_word: нужны буквы или цифры")
        if norm in seen:
            raise ConfigError(f"Кодовое слово {p.code_word!r} у {seen[norm]} и {p.key}")
        seen[norm] = p.key

    care_cfg = bot.get("care") or {}
    gap_days = float(care_cfg.get("min_gap_days", 3))
    if gap_days < 0:
        raise ConfigError("bot.care.min_gap_days не может быть отрицательным")
    start_mode = str(bot.get("start_mode") or "link").strip().lower()
    if start_mode not in START_MODES:
        raise ConfigError(f"bot.start_mode: {' или '.join(START_MODES)}, сейчас: {start_mode!r}")
    try:
        cooldown = float(bot.get("reply_cooldown_minutes", 10))
    except (TypeError, ValueError) as e:
        raise ConfigError("bot.reply_cooldown_minutes должно быть числом") from e
    if cooldown < 0:
        raise ConfigError("bot.reply_cooldown_minutes не может быть отрицательным")
    return Catalog(
        bot_name=str(bot.get("name") or "Бот"),
        common={str(k): str(v) for k, v in (bot.get("texts") or {}).items()},
        products=products,
        support=str(bot.get("support") or ""),
        care_min_gap_hours=gap_days * 24,
        care_quiet_hours=_parse_quiet_hours(str(care_cfg.get("quiet_hours", "21-10"))),
        care_send_time=_parse_time(care_cfg.get("send_time", "12:00"), "bot.care.send_time"),
        start_mode=start_mode,
        reply_cooldown_minutes=cooldown,
    )


def missing_files(catalog: Catalog) -> list[str]:
    out = []
    for p in catalog.products.values():
        specs = [("лид-магнит", p.lead_magnet), ("платный файл", p.paid)]
        specs += [("доп. платный файл", x) for x in p.paid_extra]
        for label, spec in specs:
            if spec and not spec.exists:
                out.append(f"{p.key}: {label} — нет файла {spec.path}")
    return out
