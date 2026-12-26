from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import Settings, load_catalog  # noqa: E402
from app.db import DB  # noqa: E402
from app.funnel import BLOCKED, ERROR, OK, Funnel  # noqa: E402

MSK = ZoneInfo("Europe/Moscow")

TEST_YAML = """
bot:
  name: "Тест"
  support: "support@test.ru, +7 000"
  care: {min_gap_days: 3, quiet_hours: "21-10", send_time: "12:00"}
  texts:
    menu: "Меню"
    help: "Помощь {offer_url}"
    legal_notice: "Оферта {offer_url}"
    btn_more: "Полная версия — {price}"
    btn_single: "Только {short} — {price}"
    btn_single_alone: "Оплатить — {price}"
    btn_bundle: "{short} + {other} — {price}"
    btn_stop: "Не напоминать"
    btn_upsell: "Забрать за {price}"
    pay_screen: "{title} {price}"
    already_owned: "Уже есть {title}"
    sale_closed: "Закрыто {title}"
    thanks: "Спасибо"
    thanks_bundle: "Спасибо за пакет"
    no_purchases: "Покупок нет"
    reminders_stopped: "Не напоминаю"
    file_missing_paid: "Файл готовим {title}"
    care_stopped: "Больше не напоминаю про {title}"
    start_no_link: "Файлы по ссылке"
    coming_soon: "Скоро {title}"
products:
  mama:
    title: "Курс"
    short: "курс"
    code_word: "СТАРТ"
    price: 1490
    rk_description: "PDF-курс"
    lead_magnet: {file: files/mama_lead.pdf, filename: "Лид курс.pdf"}
    paid: {file: files/mama_paid.pdf, filename: "Курс.pdf"}
    texts: {welcome: "Привет, курс"}
    followups:
      - {delay_minutes: 20, text: "Дожим 1 {title} {price}"}
      - {delay_minutes: 1440, text: "Дожим 2"}
    after_purchase:
      - {after_days: 2, text: "care mama d2"}
      - {after_days: 5, text: "care mama d5"}
    release: {text: "Вышли вечера {title}", send_file: true}
  plan2027:
    title: "Планер"
    short: "планер"
    code_word: "АНТИСЛИВ"
    price: 990
    rk_description: "PDF-планер"
    lead_magnet: {file: files/plan_lead.pdf, filename: "Лид планер.pdf"}
    paid: {file: files/plan_paid.pdf, filename: "Планер.pdf"}
    texts: {welcome: "Привет, планер"}
    followups:
      - {delay_minutes: 20, text: "Дожим планер"}
    after_purchase:
      - {after_days: 3, text: "care plan d3"}
      - {after_days: 7, text: "care plan d7"}
      - {after_days: 14, text: "care plan d14"}
      - {on_date: 2027-01-19, force: true, text: "care plan jan19"}
      - {on_date: 2027-02-02, text: "care plan feb2"}
    bundle: {with: mama, price: 1990}
    upsell:
      product: mama
      price: 1090
      valid_hours: 24
      reminder_hours_before_end: 3
      text: "Курс за {price} вместо {old_price} до {until}"
      reminder_text: "Напоминаю: {price} до {until}"
  slogi:
    title: "Слоги"
    short: "слоги"
    price: 990
    rk_description: "PDF-тренажёр"
    lead_magnet: {file: files/slogi_lead.pdf, filename: "Лид слоги.pdf"}
    paid: {file: files/slogi_paid.pdf, filename: "Слоги.pdf"}
    texts: {welcome: "Привет, слоги"}
    after_purchase:
      - {after_days: 3, text: "care slogi d3"}
      - {after_days: 7, text: "care slogi d7"}
    bundle: {with: mama, price: 1990}
    upsell: {product: mama, price: 1090, valid_hours: 24, text: "Курс за {price}"}
"""


class FakeMessenger:
    """Записывает, что ушло человеку. Правка сообщения (edit_text) меняет запись на месте и считается в edits —
    так видно, что вопрос самотеста меняется в том же сообщении, а не приходит новым."""

    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.blocked: set[int] = set()
        self.edits: list[dict] = []
        self.stripped: list[int] = []
        self.edit_fails: set[int] = set()   # message_id, которые «нельзя изменить» (Telegram ответил ошибкой)
        self.archive: list[dict] = []       # после clear() сообщения остаются в чате — их можно править
        self.deleted: list[int] = []        # какие сообщения бот удалил (delete_message)
        self.delete_fails: set[int] = set() # message_id, которые «нельзя удалить»
        self._mid = 0

    def _find(self, tg_id, message_id):
        return next((m for m in self.sent + self.archive if m.get("id") == message_id and m["to"] == tg_id), None)

    async def send_text(self, tg_id, text, keyboard=None):
        status, _ = await self.send_text_id(tg_id, text, keyboard)
        return status

    async def send_text_id(self, tg_id, text, keyboard=None):
        if tg_id in self.blocked:
            return BLOCKED, None
        self._mid += 1
        self.sent.append({"to": tg_id, "type": "text", "text": text, "kb": keyboard or [], "id": self._mid})
        return OK, self._mid

    async def edit_text(self, tg_id, message_id, text, keyboard=None):
        if tg_id in self.blocked:
            return BLOCKED
        msg = self._find(tg_id, message_id)
        if msg is None or message_id in self.edit_fails:
            return ERROR
        msg.update(text=text, kb=keyboard or [])
        self.edits.append({"to": tg_id, "id": message_id, "text": text, "kb": keyboard or []})
        return OK

    async def remove_keyboard(self, tg_id, message_id):
        msg = self._find(tg_id, message_id)
        if msg is None:
            return ERROR
        msg["kb"] = []
        self.stripped.append(message_id)
        return OK

    async def delete_message(self, tg_id, message_id):
        """Сообщение пропадает из чата (из sent), id — в deleted."""
        msg = self._find(tg_id, message_id)
        if msg is None or message_id in self.delete_fails:
            return ERROR
        for lst in (self.sent, self.archive):
            if msg in lst:
                lst.remove(msg)
        self.deleted.append(message_id)
        return OK

    async def send_file(self, tg_id, spec, caption="", keyboard=None):
        if tg_id in self.blocked:
            return BLOCKED
        self.sent.append({"to": tg_id, "type": "file", "file": spec.filename, "caption": caption, "kb": keyboard or []})
        return OK

    async def send_photo(self, tg_id, spec, caption="", keyboard=None):
        if tg_id in self.blocked:
            return BLOCKED
        self.sent.append({"to": tg_id, "type": "photo", "file": spec.filename, "text": caption, "kb": keyboard or []})
        return OK

    async def send_video(self, tg_id, spec, caption="", keyboard=None):
        if tg_id in self.blocked:
            return BLOCKED
        self.sent.append({"to": tg_id, "type": "video", "file": spec.filename, "text": caption, "kb": keyboard or []})
        return OK

    async def send_album(self, tg_id, specs, caption=""):
        if tg_id in self.blocked:
            return BLOCKED
        self.sent.append({"to": tg_id, "type": "album", "files": [s.filename for s in specs], "text": caption,
                          "kb": []})
        return OK

    def to(self, tg_id):
        return [m for m in self.sent if m["to"] == tg_id]

    def files_to(self, tg_id):
        return [m["file"] for m in self.to(tg_id) if m["type"] == "file"]

    def clear(self):
        self.archive += self.sent
        self.sent.clear()


class Clock:
    def __init__(self, ts: float) -> None:
        self.ts = ts

    def __call__(self) -> float:
        return self.ts

    def advance(self, minutes: float = 0, hours: float = 0) -> None:
        self.ts += minutes * 60 + hours * 3600


ADMIN = 999


@pytest.fixture
def settings() -> Settings:
    return Settings(
        bot_token="x",
        bot_username="prostye_shagi_bot",
        admin_ids=(ADMIN,),
        public_base_url="https://pay.example.ru",
        rk_merchant_login="demo",
        rk_password1="live_p1",
        rk_password2="live_p2",
        rk_test_password1="test_p1",
        rk_test_password2="test_p2",
        rk_is_test=False,
        rk_hash_algo="md5",
        link_secret="0123456789abcdef0123456789abcdef",
        offer_url="https://pay.example.ru/offer.html",
        privacy_url="https://pay.example.ru/privacy.html",
        quiet_hours=None,
        rk_inv_id_start=100000,
    )


@pytest.fixture
def catalog(tmp_path):
    files = tmp_path / "files"
    files.mkdir()
    for name in ("mama_lead", "mama_paid", "plan_lead", "plan_paid", "slogi_lead", "slogi_paid"):
        (files / f"{name}.pdf").write_bytes(b"%PDF-1.4 test")
    yml = tmp_path / "products.yaml"
    yml.write_text(TEST_YAML, encoding="utf-8")
    return load_catalog(yml, tmp_path)


@pytest.fixture
def clock():
    # 29.11.2026 12:00 МСК
    return Clock(datetime(2026, 11, 29, 12, 0, tzinfo=MSK).timestamp())


@pytest.fixture
def db(settings):
    d = DB(":memory:", settings.rk_inv_id_start)
    yield d
    d.close()


@pytest.fixture
def messenger():
    return FakeMessenger()


@pytest.fixture
def funnel(settings, catalog, db, messenger, clock):
    return Funnel(settings, catalog, db, messenger, clock=clock)


@pytest.fixture(autouse=True)
def _unpause_shipped(request, monkeypatch):
    """26.12.2026 plan2027 и slogi в products.yaml на паузе (фокус на гайде). Старые тесты их воронок проверяют
    код, который остаётся (паузу снимают одной строкой), — поэтому в тестах настоящий каталог грузим без паузы.
    Паузу саму проверяют tests/test_paused.py (маркер keep_paused)."""
    if request.node.get_closest_marker("keep_paused"):
        return
    orig = getattr(request.module, "load_catalog", None)
    if orig is None:
        return

    def load(*a, **kw):
        cat = orig(*a, **kw)
        for p in cat.products.values():
            p.paused = False
        return cat
    monkeypatch.setattr(request.module, "load_catalog", load)


def pytest_configure(config):
    config.addinivalue_line("markers", "keep_paused: не снимать паузу продуктов из products.yaml")
