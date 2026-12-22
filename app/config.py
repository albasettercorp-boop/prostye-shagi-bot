"""Настройки из .env и каталог продуктов из products.yaml.

Секреты (токен бота, логин и пароли Robokassa) читаются ТОЛЬКО из переменных
окружения. В коде и в products.yaml их нет.
"""
from __future__ import annotations

import html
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

# Кнопки «мой тип» (products.<ключ>.types): ключ типа входит в callback_data «type:<продукт>:<тип>».
# 5 + 32 + 1 + 16 = 54 байта — меньше лимита Telegram 64.
TYPE_KEY_RE = re.compile(r"^[a-z0-9_]{1,16}$")
# Кнопки под дожимом: pay — «Оплатить» (+ «Посмотреть, что внутри», если есть preview_album);
# types — кнопки типов продукта, «Посмотреть, что внутри» (или «Оплатить») и «Не напоминать».
FOLLOWUP_BUTTONS = ("pay", "types")
# Telegram: подпись к фото — 0-1024 знака после разбора разметки; альбом — 2-10 фото
# https://core.telegram.org/bots/api#sendphoto , https://core.telegram.org/bots/api#sendmediagroup
TG_CAPTION_MAX = 1024
TG_TEXT_MAX = 4096
ALBUM_MIN, ALBUM_MAX = 2, 10
# Самотест в боте (products.<ключ>.quiz). callback_data: «q:<продукт>:<шаг>:<ответ>» — 2 + 32 + 1 + 2 + 1 + 1 = 39 байт,
# «qt:<продукт>:<тип>» — 3 + 32 + 1 + 16 = 52 байта, «qs:<продукт>» — 35 байт. Лимит Telegram — 64.
QUIZ_MAX_QUESTIONS = 50
QUIZ_STATES = ("not_started", "in_progress", "done")   # варианты дожима followups[].by_quiz
# Запас под строку «Продажи … открыты до …», которую бот сам добавляет к дожиму за 7 дней до sale_until
SALE_NOTE_RESERVE = 100


FLOWS = ("", "magnet_first", "gift_offer")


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

    payment_provider: str = "robokassa"   # PAYMENT_PROVIDER: robokassa | yookassa
    yk_shop_id: str = ""                  # YK_SHOP_ID: shopId из кабинета ЮKassa
    yk_secret_key: str = ""               # YK_SECRET_KEY: секретный ключ (test_… или live_…)

    link_secret: str = ""
    offer_url: str = ""
    privacy_url: str = ""
    support_contact: str = ""

    timezone: str = "Europe/Moscow"
    quiet_hours: tuple[int, int] | None = (21, 10)
    consent_mode: str = "notice"  # notice | click
    scheduler_interval_sec: int = 20
    daily_report_at: tuple[int, int] | None = (12, 30)  # DAILY_REPORT_AT: «ЧЧ:ММ» — сводка за вчера админам; off — выключить
    tg_force_ipv4: bool = True   # TG_FORCE_IPV4: соединяться с api.telegram.org только по IPv4 (сломанный IPv6 на VPS → таймауты)
    tg_proxy: str = ""           # TG_PROXY: http(s)://… или socks5://user:pass@host:port, если Telegram API с сервера недоступен напрямую
    tg_timeout_sec: int = 60     # TG_TIMEOUT_SEC: таймаут запроса к Telegram API

    @property
    def yk_is_test(self) -> bool:
        return self.yk_secret_key.startswith("test_")

    @property
    def pay_is_test(self) -> bool:
        """Новые заказы — тестовые? Зависит от выбранной кассы."""
        return self.yk_is_test if self.payment_provider == "yookassa" else self.rk_is_test

    @property
    def pay_mode_text(self) -> str:
        if self.payment_provider == "yookassa":
            return "ТЕСТОВЫЙ магазин ЮKassa" if self.yk_is_test else "БОЕВОЙ режим ЮKassa"
        return "ТЕСТОВЫЙ режим Robokassa (IsTest=1)" if self.rk_is_test else "БОЕВОЙ режим Robokassa"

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
        if self.payment_provider == "yookassa":
            if not self.yk_shop_id.isdigit():
                problems.append("YK_SHOP_ID не задан (число из кабинета ЮKassa)")
            if not self.yk_secret_key.startswith(("live_", "test_")):
                problems.append("YK_SECRET_KEY не задан или не похож на ключ ЮKassa (live_… / test_…)")
        else:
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

    provider = _env("PAYMENT_PROVIDER", "robokassa").lower()
    if provider not in ("robokassa", "yookassa"):
        raise ConfigError(f"PAYMENT_PROVIDER: robokassa или yookassa, сейчас: {provider!r}")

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
        tg_force_ipv4=_env_bool("TG_FORCE_IPV4", True),
        tg_proxy=_env("TG_PROXY"),
        tg_timeout_sec=_env_int("TG_TIMEOUT_SEC", 60),
        rk_hash_algo=algo,
        rk_send_receipt=_env_bool("RK_SEND_RECEIPT", False),
        rk_receipt_tax=_env("RK_RECEIPT_TAX", "none"),
        rk_receipt_sno=_env("RK_RECEIPT_SNO"),
        rk_culture=_env("RK_CULTURE", "ru"),
        rk_inv_id_start=_env_int("RK_INV_ID_START", 100000),
        payment_provider=provider,
        yk_shop_id=_env("YK_SHOP_ID"),
        yk_secret_key=_env("YK_SECRET_KEY"),
        link_secret=_env("LINK_SECRET"),
        offer_url=_env("OFFER_URL"),
        privacy_url=_env("PRIVACY_URL"),
        support_contact=_env("SUPPORT_CONTACT"),
        timezone=_env("TIMEZONE", "Europe/Moscow"),
        quiet_hours=_parse_quiet_hours(_env("QUIET_HOURS", "21-10")),
        consent_mode=consent,
        scheduler_interval_sec=_env_int("SCHEDULER_INTERVAL_SEC", 20),
        daily_report_at=_parse_hhmm(_env("DAILY_REPORT_AT", "12:30"), "DAILY_REPORT_AT"),
    )


def _parse_hhmm(raw: str, name: str) -> tuple[int, int] | None:
    raw = (raw or "").strip().lower()
    if raw in ("", "off", "no", "0", "нет"):
        return None
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", raw)
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise ConfigError(f"{name} — время «ЧЧ:ММ» или off, сейчас: {raw!r}")
    return int(m.group(1)), int(m.group(2))


# ---------------------------------------------------------------- каталог


@dataclass
class FileSpec:
    path: Path
    filename: str
    caption: str = ""
    thumb: Path | None = None   # обложка файла в чате (JPEG ≤ 320×320, до 200 КБ) — вместо серого значка PDF
    width: int | None = None    # видео: размер кадра и длительность — без них Telegram на iPhone
    height: int | None = None   # показывал ролик 16:9 квадратом, «сжатым» по ширине (05.12.2026)
    duration: int | None = None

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
    Тихие часы (QUIET_HOURS) соблюдаются всегда.
    photo — дожим уходит фото с подписью text (до 1024 знаков); нет файла — уходит просто текстом.
    buttons — pay (по умолчанию) или types (кнопки «мой тип», см. Product.types).
    by_quiz — если у продукта есть самотест (quiz): текст по состоянию теста — not_started (не ответил ни на один
    вопрос), in_progress (бросил на вопросе {n} из {total}), done (прошёл). text и buttons тогда — запасной
    вариант, если quiz из продукта уберут."""
    text: str
    delay_minutes: int | None = None
    day: int | None = None
    at: tuple[int, int] | None = None
    on_date: date | None = None
    min_days_after_lead: int = 5
    photo: FileSpec | None = None
    buttons: str = "pay"
    by_quiz: dict[str, str] | None = None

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
    pitch: str = ""     # абзац на экране оплаты над кнопками: зачем второй продукт (только когда кнопка комплекта видна)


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
class ProductType:
    """Кнопка «мой тип» под дожимом: нажатие (или то же слово, написанное в чат) — текст texts.type_<key>.
    card — картинка-результат самотеста («Твой тип срыва — …»), приходит после диагноза."""
    key: str
    button: str
    card: FileSpec | None = None

    @property
    def word(self) -> str:
        return normalize_word(self.button)


@dataclass
class QuizAnswer:
    """Вариант ответа: кнопка под вопросом и слова, которые человек может написать вместо нажатия."""
    value: int
    button: str
    words: list[str]    # уже нормализованы (normalize_word)


@dataclass
class QuizBlock:
    """Блок самотеста (А, Б, В, Г) → тип продукта. portrait — строка «ты из тех, кто…» для выбора при ничьей."""
    letter: str
    type_key: str
    portrait: str


@dataclass
class QuizQuestion:
    block: str
    text: str


@dataclass
class QuizStackItem:
    """Строка списка «что ещё внутри» в продающем сообщении после теста. Не показывается, если skip_if уже
    встречается в абзаце типа (texts.type_<тип>_offer) — чтобы одно и то же не повторялось в одном сообщении."""
    text: str
    skip_if: str = ""


@dataclass
class Quiz:
    """Самотест кнопками внутри бота (products.<ключ>.quiz).
    Подсчёт: сумма баллов блока; везде ≤ low_max → low_type; один максимум → его тип;
    ничья 2–4 типов → человек выбирает кнопкой (у двух типов — подсказка «сделай оба действия»)."""
    intro: str
    answers: list[QuizAnswer]
    blocks: list[QuizBlock]
    questions: list[QuizQuestion]
    texts: dict[str, str] = field(default_factory=dict)
    hint: str = ""                       # курсивом под первым вопросом
    low_max: int | None = None
    low_type: str | None = None
    stack_head: str = ""
    stack_bullet: str = "•"     # значок перед пунктом offer_stack (например «✅»)
    stack: list[QuizStackItem] = field(default_factory=list)
    intro_photo: FileSpec | None = None  # обложка над приветствием теста (фото, приветствие — подписью)

    @property
    def total(self) -> int:
        return len(self.questions)

    def answer_by_value(self, value: int) -> QuizAnswer | None:
        return next((a for a in self.answers if a.value == value), None)

    def answer_by_word(self, text: str | None) -> QuizAnswer | None:
        norm = normalize_word(text or "")
        if not norm:
            return None
        return next((a for a in self.answers if norm in a.words), None)

    def block(self, letter: str) -> QuizBlock | None:
        return next((b for b in self.blocks if b.letter == letter), None)

    def block_of_type(self, type_key: str) -> QuizBlock | None:
        return next((b for b in self.blocks if b.type_key == type_key), None)

    def scores(self, answers: str) -> dict[str, int]:
        """Сумма баллов по блокам (буква блока → сумма). answers — строка цифр в порядке вопросов."""
        out = {b.letter: 0 for b in self.blocks}
        for q, ch in zip(self.questions, answers):
            out[q.block] += int(ch)
        return out

    def outcome(self, scores: dict[str, int]) -> tuple[str | None, list[str], bool]:
        """(тип или None при ничьей, типы вровень, «везде ≤ low_max»). Правила — как в PDF самотеста:
        сначала «везде 2 балла и меньше» → low_type, потом один лидер, потом ничья."""
        top = max(scores.values()) if scores else 0
        if self.low_type and self.low_max is not None and top <= self.low_max:
            return self.low_type, [], True
        leaders = [b.type_key for b in self.blocks if scores[b.letter] == top]
        if len(leaders) == 1:
            return leaders[0], [], False
        return None, leaders, False


@dataclass
class PreviewAlbum:
    """Альбом превью (2-10 фото) перед экраном оплаты: показывается один раз на человека.
    Подпись — у первого фото."""
    photos: list[FileSpec]
    caption: str = ""


@dataclass
class Release:
    """Сообщение покупателям о выходе новых материалов (админ-команда /notify_release)."""
    text: str
    send_file: bool = True
    force: bool = True


def normalize_word(text: str) -> str:
    """«Анти-слив!» -> «АНТИСЛИВ»: верхний регистр, Ё=Е, только буквы и цифры
    (кавычки, пробелы, дефисы и знаки препинания не мешают)."""
    return re.sub(r"[^0-9A-ZА-Я]", "", text.upper().replace("Ё", "Е"))


def visible_len(text: str) -> int:
    """Длина текста так, как её считает Telegram: без HTML-тегов, с раскрытыми &amp; и т. п., в UTF-16."""
    plain = html.unescape(re.sub(r"<[^<>]*>", "", text or ""))
    return len(plain.encode("utf-16-le")) // 2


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


@dataclass(frozen=True)
class PreQuestionButton:
    label: str      # текст кнопки
    answer: str     # ответ бота под кнопку, перед оффером


@dataclass(frozen=True)
class PreQuestion:
    """Вопрос перед оффером (gift_offer, ставка №1 Коуча 21.12.2026): через delay_sec после подарка — text
    с кнопками; нажатие → answer этой кнопки и сразу оффер. Не нажала за timeout_sec — оффер как обычно."""
    text: str
    buttons: list[PreQuestionButton]
    delay_sec: int = 600
    timeout_sec: int = 3600
    timeout_text: str = ""          # не нажала за timeout_sec — это сообщение, затем оффер
    # Отложенный PDF (22.12.2026): gift_prompt задан — в подарке вместо PDF текст gift_text с промптом
    # {prompt} в блоке «нажми — скопируется»; PDF lead_magnet (подпись lead_caption) — после нажатия или таймаута.
    gift_text: str = ""
    gift_prompt: str = ""
    video_caption: str = ""         # подпись урока в этой цепочке (у PDF подписи урока больше нет)
    prompt_page: str = ""           # непусто → вместо полотна промпта короткий текст с кнопкой мини-страницы /p/<ключ>
    prompt_page_title: str = ""     # заголовок страницы /p/<ключ>
    prompt_fold: str = ""           # непусто → промпт свёрнутой цитатой + кнопка с этим текстом (бот шлёт блок для копии)
    prompt_copy_toast: str = ""     # всплывашка после нажатия этой кнопки
    lead_caption: str = ""
    case: dict[str, str] = field(default_factory=dict)   # цифры кейса для {podp} {views} {zayavki} (даёт Коуч)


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
    # Видео-урок перед лид-магнитом: на /start приходит ролик с кнопкой texts.btn_get («Досмотрел»),
    # по нажатию — лид-магнит (как после «Получить файл»). Нет файла видео — обычный текст с той же кнопкой.
    video: FileSpec | None = None
    paid_extra: list[FileSpec] = field(default_factory=list)  # доп. файлы после основного (форматы, бонусы)
    types: list[ProductType] = field(default_factory=list)    # кнопки «мой тип» (texts.type_<key>)
    preview_album: PreviewAlbum | None = None                 # альбом превью перед экраном оплаты
    # flow: magnet_first (бесплатник v2, 17.12.2026): /start → сразу лид-магнит (texts.magnet_caption) →
    # через lesson_delay_sec — урок с кнопками texts.btn_get («Посмотрела») и «купить» → по «Посмотрела» —
    # bonus_files и оффер (альбом preview_album один раз + texts.magnet_offer + кнопка покупки).
    flow: str = ""
    lesson_delay_sec: float = 4
    bonus_files: list[FileSpec] = field(default_factory=list)
    # flow: gift_offer (короткая цепочка, 20.12.2026): /start → подарок без кнопок (lead_magnet с
    # texts.magnet_caption, bonus_files, урок video) → через offer_delay_sec оффер: альбом preview_album
    # (один раз) + скрины кейса case_photos + texts.magnet_offer с одной кнопкой «Оплатить» сразу в оплату.
    offer_delay_sec: int = 60
    case_photos: list[FileSpec] = field(default_factory=list)
    lesson: bool = True             # gift_offer: слать урок video первым, подпись PDF — texts.lesson_caption
    pre_question: PreQuestion | None = None   # gift_offer: вопрос с кнопками перед оффером (см. PreQuestion)
    # Сообщения купившего (текст, фото…) — админу с командой /reply, без автоответа. Включать по «да» Владимира.
    forward_buyer_messages: bool = False
    # Проверка файла первым N купившим (20.12.2026): им «спасибо» texts.thanks_review вместо thanks, а пока
    # настоящих оплат меньше N, {first_n} в текстах — пусто; после N-й оплаты строка с {first_n} убирается.
    review_first_n: int = 0
    quiz: Quiz | None = None                                  # самотест кнопками в боте вместо выдачи PDF на /start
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
    code_word_src: str = ""                                   # метка сегмента для code_word (src:<метка>)
    extra_code_words: dict[str, str] = field(default_factory=dict)  # ещё слова → метка сегмента ("" — без метки)

    def all_code_words(self) -> list[tuple[str, str]]:
        """Все кодовые слова продукта с метками сегмента: сначала основное, потом дополнительные."""
        words = [(self.code_word, self.code_word_src)] if self.code_word else []
        return words + list(self.extra_code_words.items())

    def is_on_sale(self, today: date) -> bool:
        if not self.active:
            return False
        if self.sale_until and today > self.sale_until:
            return False
        return True

    def type_by_key(self, key: str) -> ProductType | None:
        return next((t for t in self.types if t.key == key), None)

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
    stats_exclude: frozenset[int] = frozenset()   # tg_id тестовых аккаунтов: не считать в шагах /stats
    # Профиль бота (ставит сам бот при запуске, если изменилось): аватарка .jpg, описание до «Запустить»
    # (до 512 знаков) и короткое описание в профиле (до 120 знаков). Общие для всех продуктов — бот один.
    avatar: Path | None = None
    description: str = ""
    short_description: str = ""

    def by_code_word(self, text: str | None) -> Product | None:
        return self.by_code_word_src(text)[0]

    def by_code_word_src(self, text: str | None) -> tuple[Product | None, str]:
        """Слово, написанное в бот → (продукт, метка сегмента). СХЕМА → (mama, "g"); нет такого слова → (None, "")."""
        norm = normalize_word(text or "")
        if not norm:
            return None, ""
        for p in self.products.values():
            for word, src in p.all_code_words():
                if normalize_word(word) == norm:
                    return p, src
        return None, ""

    def by_type_word(self, text: str | None) -> list[tuple[Product, ProductType]]:
        """Человек сам написал название типа («туман», «Стёкло», "«Тишина»") — все продукты с таким типом."""
        norm = normalize_word(text or "")
        if not norm:
            return []
        return [(p, t) for p in self.products.values() for t in p.types if t.word == norm]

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


def _pre_question(raw: Any, where: str) -> PreQuestion | None:
    if not raw:
        return None
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}: ожидается словарь (text, buttons, delay_sec, timeout_sec)")
    text = str(raw.get("text") or "").strip()
    if not text:
        raise ConfigError(f"{where}.text: текст вопроса обязателен")
    btns = raw.get("buttons") or []
    if not isinstance(btns, list) or not 1 <= len(btns) <= 4:
        raise ConfigError(f"{where}.buttons: от 1 до 4 кнопок")
    buttons = []
    for i, b in enumerate(btns):
        if not isinstance(b, dict) or not str(b.get("label") or "").strip() or not str(b.get("answer") or "").strip():
            raise ConfigError(f"{where}.buttons[{i}]: нужны label и answer")
        label = str(b["label"]).strip()
        if len(label) > 64:
            raise ConfigError(f"{where}.buttons[{i}].label: до 64 знаков")
        buttons.append(PreQuestionButton(label=label, answer=str(b["answer"]).rstrip()))
    try:
        delay, timeout = int(raw.get("delay_sec", 600)), int(raw.get("timeout_sec", 3600))
    except (TypeError, ValueError) as e:
        raise ConfigError(f"{where}: delay_sec и timeout_sec — целые секунды") from e
    if not 0 <= delay <= 86400 or not 60 <= timeout <= 86400:
        raise ConfigError(f"{where}: delay_sec 0–86400, timeout_sec 60–86400")
    case = raw.get("case") or {}
    if not isinstance(case, dict):
        raise ConfigError(f"{where}.case: словарь цифр кейса (podp, views, zayavki)")
    if "podp" in case and not str(case["podp"]).strip().isdigit():
        raise ConfigError(f"{where}.case.podp: целое число подписчиков")
    gift_prompt = str(raw.get("gift_prompt") or "").strip()
    gift_text = str(raw.get("gift_text") or "").rstrip()
    if gift_prompt and "{prompt}" not in gift_text:
        raise ConfigError(f"{where}.gift_text: с gift_prompt нужен текст с {{prompt}}")
    if max(len(gift_text), len(gift_prompt)) > 3900:
        raise ConfigError(f"{where}: gift_text или gift_prompt длиннее одного сообщения Telegram (3900 знаков)")
    return PreQuestion(text=text, buttons=buttons, delay_sec=delay, timeout_sec=timeout,
                       gift_text=gift_text, gift_prompt=gift_prompt,
                       video_caption=str(raw.get("video_caption") or "").rstrip(),
                       prompt_page=str(raw.get("prompt_page") or "").rstrip(),
                       prompt_page_title=str(raw.get("prompt_page_title") or "").strip(),
                       prompt_fold=str(raw.get("prompt_fold") or "").strip(),
                       prompt_copy_toast=str(raw.get("prompt_copy_toast") or "").strip()[:200],
                       lead_caption=str(raw.get("lead_caption") or "").rstrip(),
                       timeout_text=str(raw.get("timeout_text") or "").rstrip(),
                       case={str(k): str(v) for k, v in case.items()})


def _file(raw: dict | None, where: str, root: Path) -> FileSpec | None:
    if not raw:
        return None
    if "file" not in raw:
        raise ConfigError(f"{where}: нет поля file")
    p = Path(raw["file"])
    if not p.is_absolute():
        p = root / p
    thumb = None
    if raw.get("thumb"):
        thumb = Path(str(raw["thumb"]))
        if not thumb.is_absolute():
            thumb = root / thumb
        if thumb.suffix.lower() not in (".jpg", ".jpeg"):
            raise ConfigError(f"{where}.thumb: обложка файла — только .jpg (так требует Telegram), сейчас: {raw['thumb']!r}")
    dims = {}
    for k in ("width", "height", "duration"):
        if raw.get(k) is not None:
            try:
                dims[k] = int(raw[k])
            except (TypeError, ValueError) as e:
                raise ConfigError(f"{where}.{k}: целое число") from e
            if dims[k] <= 0:
                raise ConfigError(f"{where}.{k}: больше нуля")
    return FileSpec(path=p, filename=str(raw.get("filename") or p.name), caption=str(raw.get("caption") or ""),
                    thumb=thumb, **dims)


def _photo(raw: Any, where: str, root: Path) -> FileSpec:
    p = Path(str(raw))
    if not p.is_absolute():
        p = root / p
    if p.suffix.lower() not in (".png", ".jpg", ".jpeg"):
        raise ConfigError(f"{where}: фото — .png или .jpg, сейчас: {raw!r}")
    return FileSpec(path=p, filename=p.name)


def _parse_followups(items: list, where: str, sale_until: date | None, root: Path = PROJECT_ROOT) -> list[Followup]:
    followups: list[Followup] = []
    for i, fu in enumerate(items):
        w = f"{where}.followups[{i}]"
        if not isinstance(fu, dict):
            raise ConfigError(f"{w}: ожидается блок с полями")
        text = str(fu.get("text") or "")
        by_quiz = None
        if fu.get("by_quiz") is not None:
            raw_bq = fu["by_quiz"]
            if not isinstance(raw_bq, dict) or set(map(str, raw_bq)) != set(QUIZ_STATES):
                raise ConfigError(f"{w}.by_quiz: нужны ровно {', '.join(QUIZ_STATES)}")
            by_quiz = {str(k): str(v or "").strip() for k, v in raw_bq.items()}
            empty = [k for k, v in by_quiz.items() if not v]
            if empty:
                raise ConfigError(f"{w}.by_quiz: пустой текст {', '.join(empty)}")
        if not text.strip() and not by_quiz:
            raise ConfigError(f"{w}: пустой text")
        photo = _photo(fu["photo"], f"{w}.photo", root) if fu.get("photo") else None
        buttons = str(fu.get("buttons") or "pay").strip().lower()
        if buttons not in FOLLOWUP_BUTTONS:
            raise ConfigError(f"{w}.buttons: {' или '.join(FOLLOWUP_BUTTONS)}, сейчас: {buttons!r}")
        extra = dict(photo=photo, buttons=buttons, by_quiz=by_quiz)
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
            followups.append(Followup(text=text, delay_minutes=delay, **extra))
        elif kind == "day":
            day = int(fu["day"])
            if day < 1:
                raise ConfigError(f"{w}: day должно быть >= 1 (1 = завтра)")
            if not at:
                raise ConfigError(f"{w}: для day нужно время at: \"ЧЧ:ММ\"")
            followups.append(Followup(text=text, day=day, at=at, **extra))
        else:
            d = _parse_date(fu["on_date"], f"{w}.on_date")
            if not at:
                raise ConfigError(f"{w}: для on_date нужно время at: \"ЧЧ:ММ\"")
            min_days = int(fu.get("min_days_after_lead", 5))
            if min_days < 1:
                raise ConfigError(f"{w}: min_days_after_lead должно быть >= 1")
            if sale_until and d > sale_until:
                raise ConfigError(f"{w}: on_date {d} позже sale_until {sale_until} — продажи уже закрыты")
            followups.append(Followup(text=text, on_date=d, at=at, min_days_after_lead=min_days, **extra))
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
                pitch=str(b.get("pitch") or "").strip(),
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
        followups = _parse_followups(raw.get("followups") or [], where, sale_until, root)
        texts = {str(k): str(v) for k, v in (raw.get("texts") or {}).items()}
        types = _parse_types(raw.get("types"), where, texts, root)
        preview_album = _parse_album(raw.get("preview_album"), where, root)
        quiz = _parse_quiz(raw.get("quiz"), where, types, texts, root)
        for i, fu in enumerate(followups):
            if fu.buttons == "types" and not types:
                raise ConfigError(f"{where}.followups: дожим с buttons: types, а у продукта нет types")
            if fu.by_quiz and not quiz and not fu.text.strip():
                raise ConfigError(f"{where}.followups[{i}]: by_quiz без quiz у продукта — нужен обычный text")

        video = _file(raw.get("video"), f"{where}.video", root)
        if video:
            if video.path.suffix.lower() != ".mp4":
                raise ConfigError(f"{where}.video: видео — только .mp4, сейчас: {video.path.name!r}")
            if not texts.get("btn_get") and str(raw.get("flow") or "").strip() != "gift_offer":
                raise ConfigError(f"{where}.video: нужна texts.btn_get — кнопка под роликом («Досмотрел»)")
            if visible_len(video.caption) > 1024:
                raise ConfigError(f"{where}.video.caption: подпись длиннее 1024 знаков")
            if (video.width is None) != (video.height is None):
                raise ConfigError(f"{where}.video: width и height задаются вместе")

        flow = str(raw.get("flow") or "").strip()
        if flow not in FLOWS:
            raise ConfigError(f"{where}.flow: {' или '.join(x for x in FLOWS if x)}, сейчас: {flow!r}")
        bonus_files = []
        for j, ex in enumerate(raw.get("bonus_files") or []):
            spec = _file(ex, f"{where}.bonus_files[{j}]", root)
            if spec:
                bonus_files.append(spec)
        if flow == "magnet_first":
            if not video or not raw.get("lead_magnet"):
                raise ConfigError(f"{where}.flow: magnet_first — нужны video и lead_magnet")
            if quiz:
                raise ConfigError(f"{where}.flow: magnet_first не сочетается с quiz")
            for name in ("magnet_caption", "magnet_offer"):
                if not texts.get(name, "").strip():
                    raise ConfigError(f"{where}.flow: magnet_first — нужна texts.{name}")
        elif flow == "gift_offer":
            if not raw.get("lead_magnet"):
                raise ConfigError(f"{where}.flow: gift_offer — нужен lead_magnet")
            if quiz:
                raise ConfigError(f"{where}.flow: gift_offer не сочетается с quiz")
            for name in ("magnet_caption", "magnet_offer"):
                if not texts.get(name, "").strip():
                    raise ConfigError(f"{where}.flow: gift_offer — нужна texts.{name}")
        elif bonus_files:
            raise ConfigError(f"{where}.bonus_files: только вместе с flow: magnet_first или gift_offer")
        case_photos = [_photo(x, f"{where}.case_photos[{j}]", root)
                       for j, x in enumerate(raw.get("case_photos") or [])]
        if case_photos and flow != "gift_offer":
            raise ConfigError(f"{where}.case_photos: только вместе с flow: gift_offer")
        if len(case_photos) > 10:
            raise ConfigError(f"{where}.case_photos: не больше 10 фото")
        try:
            review_n = int(raw.get("review_first_n", 0))
        except (TypeError, ValueError) as e:
            raise ConfigError(f"{where}.review_first_n: целое число") from e
        if review_n < 0 or (review_n and not texts.get("thanks_review", "").strip()):
            raise ConfigError(f"{where}.review_first_n: число ≥ 0, и нужна texts.thanks_review")
        lesson_on = raw.get("lesson", True)
        forward_buyer = raw.get("forward_buyer_messages", False)
        for name, val in (("lesson", lesson_on), ("forward_buyer_messages", forward_buyer)):
            if not isinstance(val, bool):
                raise ConfigError(f"{where}.{name}: true или false")
        try:
            offer_delay = int(raw.get("offer_delay_sec", 60))
        except (TypeError, ValueError) as e:
            raise ConfigError(f"{where}.offer_delay_sec: целое число секунд") from e
        if not 0 <= offer_delay <= 3600:
            raise ConfigError(f"{where}.offer_delay_sec: от 0 до 3600 секунд")
        pre_question = _pre_question(raw.get("pre_question"), f"{where}.pre_question")
        if pre_question and flow != "gift_offer":
            raise ConfigError(f"{where}.pre_question: только для flow: gift_offer")
        try:
            lesson_delay = float(raw.get("lesson_delay_sec", 4))
        except (TypeError, ValueError) as e:
            raise ConfigError(f"{where}.lesson_delay_sec: число секунд") from e
        if not 0 <= lesson_delay <= 30:
            raise ConfigError(f"{where}.lesson_delay_sec: от 0 до 30 секунд")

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
            video=video,
            paid=paid,
            paid_extra=paid_extra,
            care_start=care_start or None,
            texts=texts,
            followups=followups,
            types=types,
            preview_album=preview_album,
            flow=flow,
            lesson_delay_sec=lesson_delay,
            bonus_files=bonus_files,
            offer_delay_sec=offer_delay,
            case_photos=case_photos,
            lesson=lesson_on,
            pre_question=pre_question,
            forward_buyer_messages=forward_buyer,
            review_first_n=review_n,
            quiz=quiz,
            bundle=bundle,
            upsell=upsell,
            active=bool(raw.get("active", True)),
            in_menu=bool(raw.get("in_menu", True)),
            sale_until=sale_until,
            care=care,
            release=release,
            code_word=str(raw.get("code_word") or ""),
            code_word_src=str(raw.get("code_word_src") or "").strip().lower(),
            extra_code_words={str(k): str(v or "").strip().lower()
                              for k, v in (raw.get("extra_code_words") or {}).items()},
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
        if p.extra_code_words and not p.code_word:
            raise ConfigError(f"products.{p.key}.extra_code_words: сначала задай основное code_word")
        for word, src in p.all_code_words():
            norm = normalize_word(word)
            if not norm:
                raise ConfigError(f"products.{p.key}: кодовое слово {word!r} — нужны буквы или цифры")
            if norm in seen:
                raise ConfigError(f"Кодовое слово {word!r} у {seen[norm]} и {p.key}")
            if src and not re.fullmatch(r"[a-z0-9_-]{1,40}", src):
                raise ConfigError(f"products.{p.key}: метка {src!r} у слова {word!r} — только a-z, 0-9, _ и -")
            seen[norm] = p.key
    # Название типа, написанное в чат, не должно совпадать с кодовым словом (кодовое слово важнее)
    for p in products.values():
        for t in p.types:
            if t.word in seen:
                raise ConfigError(f"products.{p.key}.types: «{t.button}» совпадает с кодовым словом {seen[t.word]}")
    # Ответ на вопрос самотеста словом («да», «нет», «иногда») не должен совпадать с кодовым словом или типом
    type_words = {t.word: p.key for p in products.values() for t in p.types}
    for p in products.values():
        for a in (p.quiz.answers if p.quiz else []):
            for wd in a.words:
                if wd in seen:
                    raise ConfigError(f"products.{p.key}.quiz.answers: «{wd}» совпадает с кодовым словом {seen[wd]}")
                if wd in type_words:
                    raise ConfigError(f"products.{p.key}.quiz.answers: «{wd}» совпадает с типом у {type_words[wd]}")

    # Подпись к фото дожима: Telegram не примет больше 1024 знаков
    for p in products.values():
        sample = dict(title=p.title, short=p.short, price=f"{p.price:f}".rstrip("0").rstrip(".") + " ₽",
                      sale_until="28.02", care_when="на 3-й, 7-й и 14-й день после покупки и 19 января",
                      bot_name="", offer_url="", privacy_url="", support="", ny_evenings="30 вечеров")
        for i, fu in enumerate(p.followups):
            if not fu.photo:
                continue
            for raw_text in [fu.text] + list((fu.by_quiz or {}).values()):
                try:
                    txt = raw_text.format(**sample, n=99, total=99)
                except (KeyError, IndexError, ValueError):
                    txt = raw_text
                n = visible_len(txt.strip()) + (SALE_NOTE_RESERVE if p.sale_until else 0)
                if n > TG_CAPTION_MAX:
                    raise ConfigError(f"products.{p.key}.followups[{i}]: подпись к фото длиннее {TG_CAPTION_MAX} "
                                      f"знаков (~{n} с запасом под строку о конце продаж)")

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
    avatar = None
    if bot.get("avatar"):
        avatar = Path(str(bot["avatar"]))
        if not avatar.is_absolute():
            avatar = root / avatar
        if avatar.suffix.lower() not in (".jpg", ".jpeg"):
            raise ConfigError(f"bot.avatar: только .jpg (так требует Telegram), сейчас: {bot['avatar']!r}")
    description = str(bot.get("description") or "").strip()
    short_description = str(bot.get("short_description") or "").strip()
    if len(description) > 512:
        raise ConfigError(f"bot.description: до 512 знаков, сейчас {len(description)}")
    if len(short_description) > 120:
        raise ConfigError(f"bot.short_description: до 120 знаков, сейчас {len(short_description)}")
    try:
        stats_exclude = frozenset(int(x) for x in (bot.get("stats_exclude") or []))
    except (TypeError, ValueError) as e:
        raise ConfigError("bot.stats_exclude: список tg_id (чисел)") from e
    return Catalog(
        stats_exclude=stats_exclude,
        avatar=avatar, description=description, short_description=short_description,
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


def _parse_types(raw: Any, where: str, texts: dict[str, str], root: Path = PROJECT_ROOT) -> list[ProductType]:
    if not raw:
        return []
    if not isinstance(raw, list):
        raise ConfigError(f"{where}.types: список вида - {{key: razgon, button: \"Разгон\"}}")
    out: list[ProductType] = []
    words: set[str] = set()
    for i, item in enumerate(raw):
        w = f"{where}.types[{i}]"
        if not isinstance(item, dict):
            raise ConfigError(f"{w}: ожидается блок key + button")
        key = str(item.get("key") or "").strip()
        button = str(item.get("button") or "").strip()
        if not TYPE_KEY_RE.match(key):
            raise ConfigError(f"{w}.key: только a-z 0-9 _ (до 16 символов), сейчас: {key!r}")
        if not button or not normalize_word(button):
            raise ConfigError(f"{w}.button: нужна надпись кнопки (это же слово человек может написать в чат)")
        if any(t.key == key for t in out):
            raise ConfigError(f"{w}.key: тип {key!r} уже есть")
        card = _photo(item["card"], f"{w}.card", root) if item.get("card") else None
        t = ProductType(key=key, button=button, card=card)
        if t.word in words:
            raise ConfigError(f"{w}.button: «{button}» уже есть у другого типа")
        words.add(t.word)
        whole = texts.get(f"type_{key}", "").strip()
        diag, offer = texts.get(f"type_{key}_diag", "").strip(), texts.get(f"type_{key}_offer", "").strip()
        if not whole and not (diag and offer):
            raise ConfigError(f"{where}.texts.type_{key}: нет текста для типа «{button}» "
                              f"(нужен type_{key} или пара type_{key}_diag + type_{key}_offer)")
        if whole and (diag or offer):
            raise ConfigError(f"{where}.texts: для типа «{button}» задан и type_{key}, и type_{key}_diag/_offer — "
                              f"оставь что-то одно")
        out.append(t)
    return out


def _parse_quiz(raw: Any, where: str, types: list[ProductType], texts: dict[str, str],
                root: Path | None = None) -> Quiz | None:
    """products.<ключ>.quiz — самотест кнопками. Проверяем всё, что может сломать прохождение."""
    if not raw:
        return None
    w = f"{where}.quiz"
    if not isinstance(raw, dict):
        raise ConfigError(f"{w}: блок с полями intro, answers, blocks, questions")
    intro = str(raw.get("intro") or "").strip()
    if not intro:
        raise ConfigError(f"{w}.intro: нужен текст приветствия")
    intro_photo = _photo(raw["intro_photo"], f"{w}.intro_photo", root or Path(".")) if raw.get("intro_photo") else None
    type_keys = {t.key for t in types}

    answers: list[QuizAnswer] = []
    for i, a in enumerate(raw.get("answers") or []):
        if not isinstance(a, dict):
            raise ConfigError(f"{w}.answers[{i}]: блок value + button + words")
        try:
            value = int(a.get("value"))
        except (TypeError, ValueError) as e:
            raise ConfigError(f"{w}.answers[{i}].value: целое число баллов") from e
        if not 0 <= value <= 9:
            raise ConfigError(f"{w}.answers[{i}].value: от 0 до 9 (одна цифра в базе)")
        button = str(a.get("button") or "").strip()
        if not button:
            raise ConfigError(f"{w}.answers[{i}].button: нужна надпись кнопки")
        wds = [normalize_word(str(x)) for x in (a.get("words") or [button])]
        if not all(wds):
            raise ConfigError(f"{w}.answers[{i}].words: в каждом слове нужны буквы или цифры")
        answers.append(QuizAnswer(value=value, button=button, words=wds))
    if not 2 <= len(answers) <= 5:
        raise ConfigError(f"{w}.answers: от 2 до 5 вариантов ответа (кнопки в одну строку)")
    if len({a.value for a in answers}) != len(answers):
        raise ConfigError(f"{w}.answers: баллы (value) не должны повторяться")
    all_words = [wd for a in answers for wd in a.words]
    if len(set(all_words)) != len(all_words):
        raise ConfigError(f"{w}.answers.words: одно слово у двух ответов")

    blocks: list[QuizBlock] = []
    for i, b in enumerate(raw.get("blocks") or []):
        if not isinstance(b, dict):
            raise ConfigError(f"{w}.blocks[{i}]: блок letter + type + portrait")
        letter = str(b.get("letter") or "").strip()
        tkey = str(b.get("type") or "").strip()
        portrait = str(b.get("portrait") or "").strip()
        if not letter or any(x.letter == letter for x in blocks):
            raise ConfigError(f"{w}.blocks[{i}].letter: нужна буква блока, без повторов")
        if tkey not in type_keys:
            raise ConfigError(f"{w}.blocks[{i}].type: {tkey!r} нет в types продукта")
        if any(x.type_key == tkey for x in blocks):
            raise ConfigError(f"{w}.blocks[{i}].type: тип {tkey!r} уже у другого блока")
        if not portrait:
            raise ConfigError(f"{w}.blocks[{i}].portrait: нужна строка-портрет (её видно при ничьей)")
        if not (texts.get(f"type_{tkey}_diag", "").strip() and texts.get(f"type_{tkey}_offer", "").strip()):
            raise ConfigError(f"{where}.texts: для теста у типа {tkey!r} нужны type_{tkey}_diag (диагноз) "
                              f"и type_{tkey}_offer (что в продукте для этого типа)")
        blocks.append(QuizBlock(letter=letter, type_key=tkey, portrait=portrait))
    if len(blocks) < 2:
        raise ConfigError(f"{w}.blocks: нужно хотя бы 2 блока")

    questions: list[QuizQuestion] = []
    letters = {b.letter for b in blocks}
    for i, q in enumerate(raw.get("questions") or []):
        if not isinstance(q, dict):
            raise ConfigError(f"{w}.questions[{i}]: блок block + text")
        block, text = str(q.get("block") or "").strip(), str(q.get("text") or "").strip()
        if block not in letters:
            raise ConfigError(f"{w}.questions[{i}].block: {block!r} нет в blocks")
        if not text:
            raise ConfigError(f"{w}.questions[{i}].text: пустой вопрос")
        questions.append(QuizQuestion(block=block, text=text))
    if not 1 <= len(questions) <= QUIZ_MAX_QUESTIONS:
        raise ConfigError(f"{w}.questions: от 1 до {QUIZ_MAX_QUESTIONS} вопросов, сейчас {len(questions)}")
    empty = sorted(letters - {q.block for q in questions})
    if empty:
        raise ConfigError(f"{w}.questions: в блоке {', '.join(empty)} нет ни одного вопроса")

    low_type = str(raw.get("low_type") or "").strip() or None
    low_max = raw.get("low_max")
    if (low_type is None) != (low_max is None):
        raise ConfigError(f"{w}: low_max и low_type задаются вместе")
    if low_type and low_type not in {b.type_key for b in blocks}:
        raise ConfigError(f"{w}.low_type: {low_type!r} нет в blocks")
    if low_max is not None:
        try:
            low_max = int(low_max)
        except (TypeError, ValueError) as e:
            raise ConfigError(f"{w}.low_max: целое число") from e

    qtexts = {str(k): str(v) for k, v in (raw.get("texts") or {}).items()}
    if visible_len(qtexts.get("pdf_caption", "")) > TG_CAPTION_MAX:
        raise ConfigError(f"{w}.texts.pdf_caption: длиннее {TG_CAPTION_MAX} знаков")
    stack_raw = raw.get("offer_stack") or {}
    if not isinstance(stack_raw, dict):
        raise ConfigError(f"{w}.offer_stack: блок head + items")
    stack = []
    for i, it in enumerate(stack_raw.get("items") or []):
        if isinstance(it, str):
            it = {"text": it}
        if not isinstance(it, dict) or not str(it.get("text") or "").strip():
            raise ConfigError(f"{w}.offer_stack.items[{i}]: нужен text")
        stack.append(QuizStackItem(text=str(it["text"]).strip(), skip_if=str(it.get("skip_if") or "").strip()))
    return Quiz(intro=intro, answers=answers, blocks=blocks, questions=questions, texts=qtexts,
                hint=str(raw.get("hint") or "").strip(), low_max=low_max, low_type=low_type,
                stack_head=str(stack_raw.get("head") or "").strip(), stack=stack,
                stack_bullet=str(stack_raw.get("bullet") or "•").strip() or "•", intro_photo=intro_photo)


def _parse_album(raw: Any, where: str, root: Path) -> PreviewAlbum | None:
    if not raw:
        return None
    w = f"{where}.preview_album"
    if not isinstance(raw, dict):
        raise ConfigError(f"{w}: блок с полями photos и caption")
    photos = [_photo(x, f"{w}.photos[{i}]", root) for i, x in enumerate(raw.get("photos") or [])]
    if not ALBUM_MIN <= len(photos) <= ALBUM_MAX:
        raise ConfigError(f"{w}.photos: в альбоме Telegram от {ALBUM_MIN} до {ALBUM_MAX} фото, сейчас {len(photos)}")
    caption = str(raw.get("caption") or "").strip()
    if visible_len(caption) > TG_CAPTION_MAX:
        raise ConfigError(f"{w}.caption: длиннее {TG_CAPTION_MAX} знаков ({visible_len(caption)})")
    return PreviewAlbum(photos=photos, caption=caption)


def missing_files(catalog: Catalog) -> list[str]:
    out = []
    for p in catalog.products.values():
        specs = [("лид-магнит", p.lead_magnet), ("платный файл", p.paid), ("видео-урок", p.video)]
        specs += [("доп. платный файл", x) for x in p.paid_extra]
        specs += [("бесплатный файл после урока", x) for x in p.bonus_files]
        specs += [("скрин кейса в оффере", x) for x in p.case_photos]
        if p.preview_album:
            specs += [("фото альбома превью", x) for x in p.preview_album.photos]
        specs += [("фото дожима", f.photo) for f in p.followups if f.photo]
        specs += [(f"карточка типа {t.key}", t.card) for t in p.types if t.card]
        for label, spec in list(specs):
            if spec and spec.thumb:
                specs.append((f"обложка ({label})", FileSpec(path=spec.thumb, filename=spec.thumb.name)))
        for label, spec in specs:
            if spec and not spec.exists:
                out.append(f"{p.key}: {label} — нет файла {spec.path}")
    return out
