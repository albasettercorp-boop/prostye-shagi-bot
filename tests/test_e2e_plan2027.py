"""Сквозной сценарий «Анти-слив планер 2027» на НАСТОЯЩЕМ products.yaml и настоящих файлах из
/home/claude/projects/planner_2027/dist (копия во временной папке, не в files/ проекта).

Слой Telegram — настоящий: роутер aiogram (build_router), TelegramMessenger, Bot с parse_mode=HTML.
Запросы к Telegram уходят в поддельную сессию (без сети) — она записывает, что ровно получил человек.
Robokassa — локальный aiohttp-сервер бота (TestServer); подписи считаются здесь независимо от app/robokassa.py.

Большой тест test_e2e_plan2027_feed: самотест «Почему я сливаюсь» кнопками в боте (вопросы в одном сообщении,
диагноз → PDF → продажа, ничья, «везде ≤ 2», ответ словом, дожим по состоянию теста, брошенный тест), воронка продаж
(альбом, «Вопросы», фото-дожим, {care_when}), оплата, выдача, три продукта в одном боте и таблица проверок.
Сохранить ленту владельца (от /start до оплаты) и полную ленту с таблицей:
    E2E_LENTA=/tmp/e2e_lenta.md E2E_FEED=/tmp/e2e_feed.md .venv/bin/python -m pytest -q tests/test_e2e_plan2027.py
Ниже — отдельные регрессионные тесты на найденные и исправленные баги.
"""
from __future__ import annotations

import asyncio
import hashlib
import html
import os
import re
import shutil
import string
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest
from aiogram import Bot, Dispatcher
from aiogram.client.default import Default, DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.session.base import BaseSession
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramServerError
from aiogram.methods import (AnswerCallbackQuery, EditMessageReplyMarkup, EditMessageText, SendDocument,
                             SendMediaGroup, SendMessage, SendPhoto)
from aiogram.types import CallbackQuery, Chat, Document, FSInputFile, Message, PhotoSize, Update, User
from aiohttp.test_utils import TestClient, TestServer

from app.bot_handlers import build_router
from app.config import FileSpec, Settings, load_catalog
from app.db import DB
from app.funnel import Funnel, rub
from app.sender import TelegramMessenger
from app.web import build_app
from conftest import MSK, ROOT, Clock
from tg_check import TG_MAX_CALLBACK, TG_MAX_CAPTION, TG_MAX_TEXT, tg_html_errors, utf16_len, visible

DIST = Path("/home/claude/projects/planner_2027/dist")
# файл в dist → имя, под которым его ждёт products.yaml (files/plan2027/<имя>)
COPY = {
    "lead_planer_2027.pdf": "lead_planer_2027.pdf",
    "paid_planer_2027_a4.pdf": "paid_planer_2027_a4.pdf",
    "paid_planer_2027_phone.pdf": "paid_planer_2027_phone.pdf",
    "wallpaper_2027.png": "paid_wallpaper_2027.png",
}
pytestmark = pytest.mark.skipif(not all((DIST / s).is_file() for s in COPY),
                                reason="нет готовых файлов в planner_2027/dist")

ADMIN = 999
MERCHANT = "prostye_shagi"
LIVE_P1, LIVE_P2, TEST_P1, TEST_P2 = "live_p1", "live_p2", "test_p1", "test_p2"
BASE = "https://pay.example.ru"
SITE = "https://semyavkadre.ru"   # так ссылки показаны в ленте (домен владельца)
TG_MAX_FILE = 50 * 1024 * 1024
TITLE = "Анти-слив планер 2027"
PRICE = "990\u00a0₽"  # rub() ставит неразрывный пробел перед ₽
PAID_ORDER = [  # (имя файла у покупателя, подпись) — в этом порядке
    ("Анти-слив планер 2027 — A4, печать и планшет.pdf", "Для печати на A4 и для планшета (GoodNotes, Notability)."),
    ("Анти-слив планер 2027 — для телефона.pdf", "Для телефона."),
    ("Анти-слив 2027 — обои на телефон.png", "Бонус: обои на телефон с опасными датами 2027."),
]
LEAD_NAME = "Анти-слив 2027 — бесплатный самотест.pdf"
PREVIEW = ROOT / "files" / "plan2027" / "preview"       # мокапы для альбома и фото-дожима (не платные файлы)
ALBUM = ["m8_inside.png", "m4_types.png", "m5_relapse.png", "m2_phone_pages.png"]
ALBUM_RU = {"m8_inside.png": "что внутри", "m4_types.png": "план под твой тип",
            "m5_relapse.png": "«Вернись за 1 день»", "m2_phone_pages.png": "версия для телефона"}
TYPES = [("razgon", "Разгон"), ("tuman", "Туман"), ("steklo", "Стекло"), ("tishina", "Тишина")]


def dt(y, mo, d, h=12, mi=0) -> datetime:
    return datetime(y, mo, d, h, mi, tzinfo=MSK)


def hm(ts: float) -> str:
    return datetime.fromtimestamp(ts, MSK).strftime("%d.%m %H:%M")


def md5(s: str) -> str:
    return hashlib.md5(s.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- копия файлов


@pytest.fixture(scope="module")
def plan_root(tmp_path_factory):
    """Временная папка-«корень проекта»: files/plan2027/<имена из products.yaml> — копии из dist."""
    root = tmp_path_factory.mktemp("plan2027_root")
    dst = root / "files" / "plan2027"
    dst.mkdir(parents=True)
    for src, name in COPY.items():
        shutil.copy2(DIST / src, dst / name)
    shutil.copytree(PREVIEW, dst / "preview")
    return root


# ---------------------------------------------------------------- поддельный Telegram


def rows_of(markup) -> list[list[tuple[str, str | None, str | None]]]:
    if not markup:
        return []
    return [[(b.text, b.url, b.callback_data) for b in row] for row in markup.inline_keyboard]


class TgSession(BaseSession):
    """Сессия aiogram без сети: записывает отправленное, умеет «заблокирован», медленную загрузку и 5xx."""

    def __init__(self, clock: Clock) -> None:
        super().__init__()
        self.clock = clock
        self.log: list[dict] = []
        self.blocked: set[int] = set()
        self.doc_delay = 0.0
        self.doc_error = None          # callable(method) -> исключение Telegram на sendDocument
        self.files: dict[str, tuple[str, Path]] = {}
        self.toasts: list[tuple[int, str | None]] = []   # всплывающие подсказки на нажатие (answerCallbackQuery)
        self.unkb: list[int] = []                        # у каких сообщений бот убрал кнопки

    def find(self, chat_id, message_id) -> dict | None:
        return next((r for r in self.log if r.get("mid") == message_id and r["to"] == chat_id
                     and r["type"] != "edit"), None)

    async def make_request(self, bot, method, timeout=None):
        if isinstance(method, AnswerCallbackQuery):
            self.toasts.append((self.clock(), method.text))
            return True
        chat_id = getattr(method, "chat_id", None)
        if chat_id in self.blocked:
            raise TelegramForbiddenError(method=method, message="Forbidden: bot was blocked by the user")
        pm = getattr(method, "parse_mode", None)
        if isinstance(pm, Default):
            pm = bot.default[pm.name]
        rec = {"ts": self.clock(), "to": chat_id, "parse_mode": str(pm) if pm else None,
               "kb": rows_of(getattr(method, "reply_markup", None))}
        chat = Chat(id=chat_id, type="private")
        if isinstance(method, EditMessageText):
            # правка сообщения: запись меняется на месте (так человек и видит), а в журнал — отдельная строка «edit»
            old = self.find(chat_id, method.message_id)
            if old is None or old["type"] != "text":
                raise TelegramBadRequest(method=method, message="Bad Request: message to edit not found")
            # исходная запись хранит, как сообщение выглядело при отправке; текущее состояние — cur_text / cur_kb
            old.update(cur_text=method.text, cur_kb=rec["kb"])
            rec.update(type="edit", mid=method.message_id, text=method.text)
            self.log.append(rec)
            return Message(message_id=method.message_id, date=datetime.now(), chat=chat, text=method.text)
        if isinstance(method, EditMessageReplyMarkup):
            old = self.find(chat_id, method.message_id)
            if old is None:
                raise TelegramBadRequest(method=method, message="Bad Request: message to edit not found")
            old["cur_kb"] = rec["kb"]
            self.unkb.append(method.message_id)
            return True
        rec["mid"] = len(self.log) + 1
        if isinstance(method, SendMessage):
            rec.update(type="text", text=method.text)
            self.log.append(rec)
            return Message(message_id=len(self.log), date=datetime.now(), chat=chat, text=method.text)
        if isinstance(method, SendPhoto):
            fid, name, path, cached = self._media(method.photo)
            rec.update(type="photo", file=name, path=path, size=path.stat().st_size, caption=method.caption,
                       text=method.caption or "", cached=cached)
            self.log.append(rec)
            return Message(message_id=len(self.log), date=datetime.now(), chat=chat, photo=[self._size(fid)])
        if isinstance(method, SendMediaGroup):
            items = [self._media(m.media) for m in method.media]
            pms = []
            for m in method.media:
                p = m.parse_mode
                if isinstance(p, Default):
                    p = bot.default[p.name]
                pms.append(str(p) if p else None)
            caps = [m.caption for m in method.media]
            rec.update(type="album", files=[x[1] for x in items], paths=[x[2] for x in items],
                       sizes=[x[2].stat().st_size for x in items], caption=caps[0], captions=caps,
                       text=caps[0] or "", cached=[x[3] for x in items], parse_modes=pms,
                       parse_mode="HTML" if all(x == "HTML" for x in pms) else None)
            self.log.append(rec)
            return [Message(message_id=len(self.log), date=datetime.now(), chat=chat, photo=[self._size(x[0])])
                    for x in items]
        if isinstance(method, SendDocument):
            if self.doc_delay:
                await asyncio.sleep(self.doc_delay)
            if self.doc_error:
                raise self.doc_error(method)
            doc = method.document
            if isinstance(doc, FSInputFile):
                fid = f"FILE{len(self.files) + 1}"
                self.files[fid] = (doc.filename, Path(doc.path))
                name, path, cached = doc.filename, Path(doc.path), False
            else:
                fid = doc
                name, path = self.files[doc]
                cached = True
            rec.update(type="file", file=name, path=path, size=path.stat().st_size,
                       caption=method.caption, cached=cached)
            self.log.append(rec)
            return Message(message_id=len(self.log), date=datetime.now(), chat=chat,
                           document=Document(file_id=fid, file_unique_id=fid, file_name=name))
        return True

    def _media(self, media) -> tuple[str, str, Path, bool]:
        """(file_id, имя, путь, из кэша ли) — для фото и альбома."""
        if isinstance(media, FSInputFile):
            fid = f"FILE{len(self.files) + 1}"
            self.files[fid] = (media.filename, Path(media.path))
            return fid, media.filename, Path(media.path), False
        name, path = self.files[media]
        return media, name, path, True

    @staticmethod
    def _size(fid: str) -> PhotoSize:
        return PhotoSize(file_id=fid, file_unique_id=fid, width=1080, height=1350)

    async def stream_content(self, *a, **kw):  # pragma: no cover
        yield b""

    async def close(self) -> None:
        pass


NAMES = {}


class World:
    """Бот целиком: настоящий каталог и тексты, aiogram-роутер, HTTP-сервер, база в памяти, свои часы."""

    def __init__(self, root: Path, start: datetime, *, is_test: bool = False) -> None:
        self.catalog = load_catalog(ROOT / "products.yaml", root)
        self.catalog.products["mama"].active = True   # курс выключен в боевом конфиге до готовности (30.11)
        self.clock = Clock(start.timestamp())
        self.settings = Settings(
            bot_token="123456:TEST", bot_username="prostye_shagi_bot", admin_ids=(ADMIN,),
            public_base_url=BASE, rk_merchant_login=MERCHANT,
            rk_password1=LIVE_P1, rk_password2=LIVE_P2, rk_test_password1=TEST_P1, rk_test_password2=TEST_P2,
            rk_is_test=is_test, rk_hash_algo="md5", link_secret="0123456789abcdef0123456789abcdef",
            offer_url=f"{BASE}/offer.html", privacy_url=f"{BASE}/privacy.html", support_contact="",
            timezone="Europe/Moscow", quiet_hours=(21, 10), consent_mode="click", rk_inv_id_start=100000,
        )
        self.db = DB(":memory:", 100000)
        self.session = TgSession(self.clock)
        self.bot = Bot("123456:TEST-TOKEN", session=self.session,
                       default=DefaultBotProperties(parse_mode=ParseMode.HTML))
        self.messenger = TelegramMessenger(self.bot, self.db)
        self.funnel = Funnel(self.settings, self.catalog, self.db, self.messenger, clock=self.clock)
        self.dp = Dispatcher()
        self.dp.include_router(build_router(self.funnel))
        self.client: TestClient | None = None
        self._uid = 0
        self.mark = 0
        self.scheduler_errors: list[str] = []

    async def __aenter__(self) -> "World":
        self.client = TestClient(TestServer(build_app(self.funnel)))
        await self.client.start_server()
        return self

    async def __aexit__(self, *exc) -> None:
        await self.funnel.drain()
        await self.client.close()
        self.db.close()

    # --- что пришло нового
    def new(self) -> list[dict]:
        out = self.session.log[self.mark:]
        self.mark = len(self.session.log)
        return out

    def to(self, uid: int) -> list[dict]:
        return [r for r in self.session.log if r["to"] == uid]

    # --- действия человека
    def _user(self, uid: int) -> User:
        return User(id=uid, is_bot=False, first_name=NAMES.get(uid, "Аня"), username=f"user{uid}")

    async def send(self, uid: int, text: str) -> None:
        self._uid += 1
        upd = Update(update_id=self._uid, message=Message(
            message_id=self._uid, date=datetime.now(), chat=Chat(id=uid, type="private"),
            from_user=self._user(uid), text=text))
        await self.dp.feed_update(self.bot, upd)
        await self.funnel.drain()

    def msg_with(self, uid: int, data: str) -> int:
        """message_id последнего сообщения человеку, под которым сейчас есть кнопка data (её и нажимают)."""
        for r in reversed(self.session.log):
            if r["to"] == uid and r["type"] != "edit" and data in callbacks({"kb": r.get("cur_kb", r["kb"])}):
                return r["mid"]
        return 1

    async def click(self, uid: int, data: str, mid: int | None = None) -> None:
        self._uid += 1
        upd = Update(update_id=self._uid, callback_query=CallbackQuery(
            id=f"cb{self._uid}", from_user=self._user(uid), chat_instance="ci", data=data,
            message=Message(message_id=mid or self.msg_with(uid, data), date=datetime.now(),
                            chat=Chat(id=uid, type="private"), text="x")))
        await self.dp.feed_update(self.bot, upd)
        await self.funnel.drain()

    async def open(self, url: str) -> tuple[int, str, str]:
        """Человек открыл ссылку кнопки. (статус, Location или заголовок страницы, текст страницы)."""
        assert url.startswith(BASE + "/pay/"), url
        r = await self.client.get(urlparse(url).path, allow_redirects=False)
        if r.status == 302:
            return 302, r.headers["Location"], ""
        body = await r.text()
        h1 = html.unescape(re.search(r"<h1>(.*?)</h1>", body, re.S).group(1))
        p = html.unescape(re.search(r"<p>(.*?)</p>", body, re.S).group(1))
        return r.status, h1, p

    # --- Robokassa
    def result_params(self, order_id: int, *, password2: str | None = None, out_sum: str | None = None,
                      sign_out_sum: str | None = None) -> dict:
        o = self.db.get_order(order_id)
        p = {"OutSum": out_sum or f"{o.amount:.6f}", "InvId": str(o.id), "Fee": "38.61", "EMail": "anya@example.ru",
             "PaymentMethod": "BankCard", "IncCurrLabel": "BankCardPSR",
             "Shp_kind": o.kind, "Shp_product": o.product_key, "Shp_tg": str(o.tg_id)}
        if o.is_test:
            p["IsTest"] = "1"
        pw = password2 or (TEST_P2 if o.is_test else LIVE_P2)
        # Подпись так, как её считает Robokassa: OutSum:InvId:Пароль#2:Shp_kind=…:Shp_product=…:Shp_tg=…
        base = (f"{sign_out_sum or p['OutSum']}:{p['InvId']}:{pw}:Shp_kind={p['Shp_kind']}:"
                f"Shp_product={p['Shp_product']}:Shp_tg={p['Shp_tg']}")
        p["SignatureValue"] = md5(base).upper()
        return p

    async def post_result(self, params: dict) -> tuple[int, str]:
        r = await self.client.post("/robokassa/result", data=params)
        text = await r.text()
        await self.funnel.drain()
        return r.status, text

    async def success_page(self, order_id: int) -> tuple[str, str]:
        o = self.db.get_order(order_id)
        p = {"OutSum": f"{o.amount:.6f}", "InvId": str(o.id), "Culture": "ru",
             "Shp_kind": o.kind, "Shp_product": o.product_key, "Shp_tg": str(o.tg_id)}
        pw = TEST_P1 if o.is_test else LIVE_P1
        p["SignatureValue"] = md5(f"{p['OutSum']}:{p['InvId']}:{pw}:Shp_kind={o.kind}:"
                                  f"Shp_product={o.product_key}:Shp_tg={o.tg_id}")
        r = await self.client.get("/robokassa/success", params=p)
        body = await r.text()
        return (html.unescape(re.search(r"<h1>(.*?)</h1>", body, re.S).group(1)),
                html.unescape(re.search(r"<p>(.*?)</p>", body, re.S).group(1)))

    # --- планировщик: тик каждые step минут + точные моменты задач (как бот с интервалом 20 с)
    async def run_until(self, until: datetime | float, step_min: int = 10) -> None:
        until_ts = until.timestamp() if isinstance(until, datetime) else until
        while self.clock.ts < until_ts:
            nxt = self.clock.ts + step_min * 60
            r = self.db.one("SELECT MIN(due_at) m FROM scheduled WHERE status='pending'")
            if r and r["m"] is not None and self.clock.ts < r["m"] < nxt:
                nxt = r["m"]
            self.clock.ts = min(nxt, until_ts)
            try:  # как в main.py: ошибка прохода планировщика пишется в журнал, следующий проход — по расписанию
                await self.funnel.process_due()
            except Exception as e:  # noqa: BLE001
                self.scheduler_errors.append(repr(e))
            await self.funnel.drain()

    # --- самотест кнопками: ответы по одному (кнопка под текущим сообщением теста)
    async def quiz(self, uid: int, vals: list[int], start: int = 0) -> None:
        for step, v in enumerate(vals[start:], start):
            await self.click(uid, f"q:plan2027:{step}:{v}")

    async def to_sale(self, uid: int, vals: list[int] | None = None) -> dict:
        """Ссылка → «Начать тест» → 12 ответов → диагноз, PDF, продажа. Возвращает сообщение-продажу."""
        await self.send(uid, "/start plan2027")
        await self.click(uid, "qs:plan2027")
        await self.quiz(uid, vals or VALS_TUMAN)
        return self.to(uid)[-1]

    # --- покупка целиком (ссылка → тест → «Оплатить» под продажей → ResultURL)
    async def buy(self, uid: int) -> int:
        url = pay_url(await self.to_sale(uid))
        status, loc, _ = await self.open(url)
        assert status == 302, loc
        inv = int(parse_qs(urlparse(loc).query)["InvId"][0])
        assert await self.post_result(self.result_params(inv)) == (200, f"OK{inv}")
        return inv

    def jobs(self, uid: int, kind: str) -> list[tuple[int, str, str]]:
        return [(r["step"], hm(r["due_at"]), r["status"]) for r in self.db.q(
            "SELECT * FROM scheduled WHERE tg_id=? AND kind=? ORDER BY due_at, id", (uid, kind))]


BLOCK_Q = {"А": [0, 4, 8], "Б": [1, 5, 9], "В": [2, 6, 10], "Г": [3, 7, 11]}   # номера вопросов блоков, с 0


def answers_for(a: int, b: int, v: int, g: int) -> list[int]:
    """12 ответов 0/1/2 с суммами блоков А («Разгон»), Б («Туман»), В («Стекло»), Г («Тишина»)."""
    vals = [0] * 12
    for letter, total in zip("АБВГ", (a, b, v, g)):
        for idx in BLOCK_Q[letter]:
            vals[idx] = min(2, total)
            total -= vals[idx]
    return vals


VALS_TUMAN = answers_for(3, 5, 2, 1)


def pay_url(rec: dict) -> str:
    urls = [u for row in rec["kb"] for _, u, _ in row if u]
    assert urls, rec
    return urls[0]


def callbacks(rec: dict) -> list[str]:
    return [c for row in rec["kb"] for _, _, c in row if c]


def btn_texts(rec: dict) -> list[str]:
    return [t for row in rec["kb"] for t, _, _ in row]


# Проверка HTML и лимитов Telegram — в tests/tg_check.py


# ---------------------------------------------------------------- лента переписки (Markdown)


def to_md(text: str) -> str:
    t = re.sub(r'<a href="([^"]*)">(.*?)</a>', r"[\2](\1)", text or "", flags=re.S)
    t = re.sub(r"</?(b|strong)>", "**", t)
    t = re.sub(r"</?(i|em)>", "*", t)
    return html.unescape(t)


def quote(lines: list[str]) -> list[str]:
    return [("> " + ln) if ln.strip() else ">" for ln in lines]


class Feed:
    """Лента по разделам: сценарии идут в своём порядке времени, а в отчёт разделы выводятся по номеру.
    mirror — вторая лента (для владельца: от /start до оплаты): раздел, открытый с lenta="…", пишется и туда."""

    def __init__(self, links: bool = True) -> None:
        self.sections: dict[str, list[str]] = {}
        self.lines: list[str] = []
        self.checks: list[tuple[str, str, bool, str]] = []
        self.hide: list[tuple[str, str]] = []   # (что заменить, на что) — временные пути
        self.links = links                      # ссылки на картинки превью
        self.mirror: Feed | None = None
        self.on = False                         # пишем ли сейчас и в mirror

    def h(self, title: str, lenta: str | None = None) -> None:
        """Раздел ленты. Повторный вызов с тем же номером продолжает раздел (без второго заголовка)."""
        num = title.split(".", 1)[0]
        key = f"{int(''.join(ch for ch in num if ch.isdigit())):02d}{''.join(ch for ch in num if not ch.isdigit())}"
        fresh = key not in self.sections
        self.lines = self.sections.setdefault(key, [])
        if fresh:
            self.lines += ["", f"### {title}", ""]
        if self.mirror is not None:
            self.on = bool(lenta)
            if lenta:
                self.mirror.h(lenta)

    def ordered(self) -> list[str]:
        out: list[str] = []
        for key in sorted(self.sections):
            out += self.sections[key]
        for a, b in self.hide:
            out = [ln.replace(a, b) for ln in out]
        return out

    def note(self, text: str, lenta: bool = True) -> None:
        self.lines += [f"*{text}*", ""]
        if self.on and lenta:
            self.mirror.note(text)

    def raw(self, *lines: str, lenta: bool = True) -> None:
        self.lines += list(lines)
        if self.on and lenta:
            self.mirror.raw(*lines)

    def act(self, ts: float, who: str, text: str, lenta: bool = True) -> None:
        self.lines += [f"**{hm(ts)} · {who}:** {text}", ""]
        if self.on and lenta:
            self.mirror.act(ts, who, text)

    def _pic(self, name: str) -> str:
        return f"[{name}](../files/plan2027/preview/{name})" if self.links else f"`{name}`"

    def bot(self, recs: list[dict], uid_names: dict[int, str] | None = None, lenta: bool = True) -> None:
        if self.on and lenta:
            self.mirror.bot(recs, uid_names)
        for r in recs:
            who = "Бот → админу (уведомление)" if r["to"] == ADMIN else "Бот"
            if uid_names and r["to"] in uid_names and r["to"] != ADMIN:
                who = f"Бот → {uid_names[r['to']]}"
            if r["type"] == "edit":
                who += " (меняет то же сообщение)"
            body: list[str] = []
            if r["type"] in ("text", "edit"):
                body += to_md(r["text"]).strip().split("\n")   # Telegram обрезает пробелы по краям
            elif r["type"] == "photo":
                body.append(f"**Фото:** {self._pic(r['file'])} — "
                            f"{ALBUM_RU.get(r['file'], 'картинка')} · {r['size'] / 1024:.0f} КБ")
                body.append("")
                body += to_md(r["caption"] or "").strip().split("\n")
            elif r["type"] == "album":
                body.append(f"**Альбом из {len(r['files'])} фото** (листается свайпом):")
                body += [f"{i}. {self._pic(n)} — {ALBUM_RU.get(n, 'картинка')}"
                         for i, n in enumerate(r["files"], 1)]
                body.append("")
                body.append(f"Подпись под альбомом: {to_md(r['caption'] or '')}")
            else:
                kind = "PNG" if r["file"].lower().endswith(".png") else "PDF"
                body.append(f"**Файл:** `{r['file']}` · {kind} · {r['size'] / 1024:.0f} КБ")
                if r.get("caption"):
                    body.append(f"Подпись: {to_md(r['caption'])}")
            for row in r["kb"]:
                body.append("")
                body.append("   ".join(f"`[ {t} ]`" + (" → ссылка на оплату" if u else "") for t, u, _ in row))
            self.lines += [f"**{hm(r['ts'])} · {who}:**"] + quote(body) + [""]

    def check(self, area: str, name: str, ok: bool, detail: str = "") -> bool:
        self.checks.append((area, name, bool(ok), detail))
        return bool(ok)


# ---------------------------------------------------------------- большой сквозной сценарий

A, B, C, C2, D, E, F, G, H, H2 = 1001, 1002, 1003, 1013, 1004, 1005, 1006, 1007, 1008, 1018
TR, TS, TT = 1101, 1102, 1103             # ничья двух, трёх и четырёх типов
TL, TX, AB, NS = 1104, 1105, 1106, 1107   # «везде ≤ 2», ответы словом, бросил тест, не начал тест
INTRO = ("Самотест «Почему я сливаюсь»: 12 вопросов, 2 минуты, отвечаешь кнопками. В конце — твой тип срыва и что "
         "сделать уже сегодня 👇")
ANS = {0: "Нет", 1: "Иногда", 2: "Да"}
PDF_CAPTION = "Сохрани себе: все 4 типа и страница «Сделай сейчас — 2 минуты»"
STALE = "Этот вопрос уже позади — ответ записан ✓"


def no_link(rec: dict) -> bool:
    return rec["type"] == "text" and rec["text"].startswith("Привет! Бесплатные файлы приходят по ссылке")


def kb_shape(rec: dict) -> list[list[tuple[str, bool, str | None]]]:
    """Кнопки без адресов оплаты (в ссылке зашит id человека): (надпись, это ссылка, callback)."""
    return [[(t, bool(u), c) for t, u, c in row] for row in rec.get("kb", [])]


def shown(rec: dict) -> str:
    """Что человек видит в сообщении: текст, подпись к фото/альбому или подпись к файлу."""
    return rec.get("text") or rec.get("caption") or ""


async def test_e2e_plan2027_feed(plan_root, monkeypatch):
    feed = Feed()
    lenta = Feed(links=False)          # лента для владельца: от /start до оплаты, без ссылок на картинки
    feed.mirror = lenta
    for f_ in (feed, lenta):
        f_.hide += [(str(plan_root), "<папка бота>"), (BASE, SITE)]
    ck = feed.check
    all_recs: list[dict] = []
    other_recs: list[dict] = []        # другие продукты бота (курс): только лимиты и разметка
    pages: list[str] = []   # тексты веб-страниц, которые видит человек
    plan_files = {name: plan_root / "files" / "plan2027" / name for name in COPY.values()}
    pay_kb = [[(f"Оплатить — {PRICE}", True, None)]]
    look_row = [("Посмотреть, что внутри", False, "look:plan2027")]
    stop_row = [("Не напоминать", False, "stop:plan2027")]

    # ================================================================ 1. вход по ссылке → «Начать тест»
    async with World(plan_root, dt(2026, 11, 29, 14, 0)) as w1:
        plan = w1.catalog.get("plan2027")
        ck("Конфиг", "Пути файлов планера указывают на временную копию, все 4 файла на месте",
           all(s.exists and str(s.path).startswith(str(plan_root)) for s in [plan.lead_magnet, plan.paid, *plan.paid_extra]),
           ", ".join(s.path.name for s in [plan.lead_magnet, plan.paid, *plan.paid_extra]))
        ck("Конфиг", "Платных файлов три: A4, телефон, обои — в этом порядке",
           [plan.paid.filename] + [x.filename for x in plan.paid_extra] == [n for n, _ in PAID_ORDER])
        ck("Конфиг", "Допродажа планера — только гайд после оплаты (комплекта на экране оплаты нет)",
           plan.bundle is None and plan.upsell is not None and plan.upsell.product_key == "mama")
        ck("Конфиг", "Продажи до 28.02.2027, отсчёт напоминаний от 11.01.2027",
           str(plan.sale_until) == "2027-02-28" and str(plan.care_start) == "2027-01-11")
        ck("Конфиг", "Тихие часы 21–10 и не чаще раза в 3 дня (bot.care)",
           w1.catalog.care_quiet_hours == (21, 10) and w1.catalog.care_min_gap_hours == 72)
        ck("Конфиг", "Вход только по ссылке (start_mode: link)", w1.catalog.start_mode == "link")
        q = plan.quiz
        ck("Конфиг", "Самотест в боте: 12 вопросов, Нет/Иногда/Да = 0/1/2, блоки А–Г = Разгон/Туман/Стекло/Тишина, "
           "«везде ≤ 2» → Туман; у каждого типа диагноз (_diag) и оффер (_offer)",
           q is not None and q.total == 12 and [(a.button, a.value) for a in q.answers] == [("Нет", 0), ("Иногда", 1), ("Да", 2)]
           and [(b.letter, b.type_key) for b in q.blocks] == [("А", "razgon"), ("Б", "tuman"), ("В", "steklo"), ("Г", "tishina")]
           and (q.low_max, q.low_type) == (2, "tuman")
           and all(plan.texts.get(f"type_{k}_diag") and plan.texts.get(f"type_{k}_offer") for k, _ in TYPES))
        ck("Конфиг", "Альбом из 4 мокапов (m8, m4, m5, m2) на месте, дожим 1 — по состоянию теста (by_quiz), "
           "дожим 2 — фото m5_relapse.png, есть FAQ",
           [x.path.name for x in plan.preview_album.photos] == ALBUM and all(x.exists for x in plan.preview_album.photos)
           and plan.followups[0].by_quiz is not None and plan.followups[1].photo.path.name == "m5_relapse.png"
           and bool(plan.texts.get("faq")))

        NAMES[A] = "Аня"
        feed.h("1. Вход по ссылке → приветствие с одной кнопкой «Начать тест» (29.11.2026)",
               lenta="1. Вход по ссылке → «Начать тест»")
        feed.act(w1.clock(), "Человек", "нажимает ссылку `t.me/prostye_shagi_bot?start=plan2027` и «Старт» "
                 "(боту приходит `/start plan2027`)")
        await w1.send(A, "/start plan2027")
        got = w1.new()
        feed.bot(got)
        welcome = got[0] if got else {}
        ck("Вход", "По ссылке — одно сообщение: «Самотест «Почему я сливаюсь»: 12 вопросов, 2 минуты…», строка "
           "«Нажимая «Начать тест», ты соглашаешься…» и одна кнопка [Начать тест]; PDF не приходит",
           len(got) == 1 and welcome["type"] == "text" and welcome["text"].startswith(INTRO)
           and f'Нажимая «Начать тест», ты соглашаешься с <a href="{BASE}/privacy.html">' in welcome["text"]
           and btn_texts(welcome) == ["Начать тест"] and callbacks(welcome) == ["qs:plan2027"])
        ck("Вход", "До нажатия «Начать тест» дожимы не ставятся", w1.jobs(A, "followup") == [])

        # ================================================================ 2. самотест кнопками
        feed.h("2. Самотест кнопками: 12 вопросов в одном сообщении → диагноз → PDF → продажа",
               lenta="2. Самотест: 12 вопросов в одном сообщении")
        feed.act(w1.clock(), "Аня", "нажимает «Начать тест» (нажатие = согласие)")
        await w1.click(A, "qs:plan2027")
        got = w1.new()
        feed.bot(got)
        q1 = got[0] if got else {}
        qmid = q1.get("mid")
        ck("Самотест", "«Начать тест» → вопрос 1 новым сообщением: «Вопрос 1 из 12», текст из PDF, подсказка "
           "«Отвечай про прошлые попытки…», кнопки [Нет] [Иногда] [Да] в одну строку, «Назад» нет",
           len(got) == 1 and q1["text"] == ("<b>Вопрос 1 из 12</b>\n\n" + q.questions[0].text
                                           + "\n\n<i>Отвечай про прошлые попытки, а не про то, как хотелось бы.</i>")
           and kb_shape(q1) == [[("Нет", False, "q:plan2027:0:0"), ("Иногда", False, "q:plan2027:0:1"),
                                 ("Да", False, "q:plan2027:0:2")]])
        jobs = [(s, t) for s, t, _ in w1.jobs(A, "followup")]
        feed.note("Бот поставил 5 дожимов: " + "; ".join(f"№{s + 1} — {t}" for s, t in jobs), lenta=False)
        ck("Дожимы", "Расписание с момента «Начать тест»: 30 мин / 24 ч / 3-й день 19:30 / 11.01 19:30 / 26.02 19:30",
           jobs == [(0, "29.11 14:30"), (1, "30.11 14:00"), (2, "02.12 19:30"), (3, "11.01 19:30"), (4, "26.02 19:30")],
           str(jobs))
        edits = []
        for step, v in enumerate(VALS_TUMAN[:11]):
            w1.clock.advance(minutes=0.1)
            feed.act(w1.clock(), "Аня", f"нажимает «{ANS[v]}»")
            await w1.click(A, f"q:plan2027:{step}:{v}")
            got = w1.new()
            feed.bot(got)
            edits.append(got)
        ck("Самотест", "Каждый ответ меняет то же сообщение на следующий вопрос (editMessageText): 11 правок, ни одного "
           "нового сообщения; вопросы — дословно из products.yaml (= PDF), шаг — в кнопках",
           all(len(g) == 1 and g[0]["type"] == "edit" and g[0]["mid"] == qmid for g in edits)
           and [g[0]["text"] for g in edits] == [f"<b>Вопрос {i + 2} из 12</b>\n\n{q.questions[i + 1].text}" for i in range(11)]
           and all(callbacks(g[0])[0] == f"q:plan2027:{i + 1}:0" for i, g in enumerate(edits)))
        feed.h("2. Самотест кнопками: 12 вопросов в одном сообщении → диагноз → PDF → продажа",
               lenta="3. Результат: диагноз → PDF самотеста → продажа под тип")
        w1.clock.advance(minutes=0.1)
        feed.act(w1.clock(), "Аня", f"отвечает на 12-й вопрос — «{ANS[VALS_TUMAN[11]]}»")
        await w1.click(A, f"q:plan2027:11:{VALS_TUMAN[11]}")
        got = w1.new()
        feed.bot(got)
        diag, pdf, sale = (got + [{}, {}, {}])[:3]
        ck("Результат", "После 12-го ответа — строго три сообщения: диагноз (в том же сообщении), PDF, продажа",
           [r.get("type") for r in got] == ["edit", "file", "text"] and diag.get("mid") == qmid)
        ck("Результат", "1) Диагноз: «Твой тип — «Туман»», «Разгон 3 · Туман 5 · Стекло 2 · Тишина 1», узнавание и "
           "«✍️ Сделай сегодня» (type_tuman_diag); без оффера, цены и кнопок",
           diag.get("text") == ("<b>Твой тип — «Туман»</b>\nРазгон 3 · Туман 5 · Стекло 2 · Тишина 1\n\n"
                                + w1.funnel.ptext(plan, "type_tuman_diag").strip())
           and "✍️ Сделай сегодня" in diag["text"] and "990" not in diag["text"] and diag["kb"] == [])
        ck("Результат", "2) PDF самотеста (тот же лид-магнит) с подписью «Сохрани себе: все 4 типа и страница «Сделай "
           "сейчас — 2 минуты»», без кнопки",
           pdf.get("file") == LEAD_NAME and pdf.get("path") == plan_files["lead_planer_2027.pdf"]
           and pdf.get("caption") == PDF_CAPTION and pdf.get("kb") == [])
        st = visible(sale.get("text", ""))
        ck("Результат", "3) Продажа: «В планере для тебя…» (type_tuman_offer), «Ещё внутри» без повторов (план 14 дней "
           "уже назван), 🔔 «13, 17, 19 и 24 января», «990 ₽, одна оплата»; кнопки [Посмотреть, что внутри] и "
           "[Оплатить — 990 ₽] (ссылка)",
           sale.get("text", "").startswith(w1.funnel.ptext(plan, "type_tuman_offer").strip() + "\n\nЕщё внутри:")
           and st.count("план первых 14 дней") + st.count("План первых 14 дней") == 1
           and "«Вернись за 1 день» — 5 шагов на сутки после срыва" in st and "План Б на 10 ситуаций" in st
           and "🔔 Бот сам напишет тебе в дни риска: 13, 17, 19 и 24 января" in st
           and st.endswith(f"«{TITLE}» — {PRICE}, одна оплата 👇")
           and kb_shape(sale) == [look_row] + pay_kb and pay_url(sale).startswith(f"{BASE}/pay/s.plan2027.{A}.0."))
        row = w1.db.get_quiz(A, "plan2027")
        ck("Результат", "В базе: ответы по порядку, шаг 12, тип «Туман», время начала и конца",
           row and row["answers"] == "".join(map(str, VALS_TUMAN)) and row["step"] == 12 and row["result"] == "tuman"
           and row["started_at"] and row["finished_at"], f"answers={row['answers']}, result={row['result']}" if row else "")
        ck("Результат", "Сообщения теста — не дожимы: в расписании те же 5 дожимов",
           [s for _, _, s in w1.jobs(A, "followup")] == ["pending"] * 5)
        w1.clock.advance(minutes=1)
        feed.act(w1.clock(), "Аня", "нажимает старую кнопку ответа (сообщение уже стало диагнозом)", lenta=False)
        n_before = len(w1.session.log)
        await w1.click(A, "q:plan2027:11:2", mid=qmid)
        toast = w1.session.toasts[-1][1]
        feed.note(f"Ничего не приходит, всплывает подсказка: «{toast}»", lenta=False)
        ck("Самотест", "Старая кнопка после конца теста — ничего не меняется, подсказка «Этот вопрос уже позади…»",
           len(w1.session.log) == n_before and toast == STALE and w1.db.get_quiz(A, "plan2027")["result"] == "tuman")

        # ================================================================ 2б. ничья двух
        NAMES[TR] = "Лена"
        feed.h("2б. Ничья: два типа вровень → выбор кнопкой → диагноз, PDF, продажа", lenta="6. Ничья: два типа вровень")
        await w1.send(TR, "/start plan2027")
        await w1.click(TR, "qs:plan2027")
        vals = answers_for(4, 4, 1, 0)
        await w1.quiz(TR, vals[:11])
        w1.new()
        feed.note("Лена отвечает так, что у «Разгона» и «Тумана» поровну — по 4. Её 12-й ответ:")
        feed.act(w1.clock(), "Лена", f"нажимает «{ANS[vals[11]]}» на 12-м вопросе")
        await w1.click(TR, f"q:plan2027:11:{vals[11]}")
        got = w1.new()
        feed.bot(got)
        tie = got[0] if got else {}
        ck("Ничья", "Два вровень → в том же сообщении «Вровень два типа…», баллы, «Какой больше похож на твой прошлый "
           "январь?», портреты «ты из тех, кто…» из PDF и кнопки только [Разгон] [Туман]; PDF и продажи пока нет",
           len(got) == 1 and tie["type"] == "edit"
           and tie["text"].startswith("<b>Вровень два типа: «Разгон» и «Туман» — по 4 из 6.</b>\n"
                                      "Разгон 4 · Туман 4 · Стекло 1 · Тишина 0\n\n"
                                      "Какой больше похож на твой прошлый январь? 👇")
           and "<b>«Разгон»</b> — ты из тех, кто 1 января берётся за всё сразу — и к 7-му дню сдувается." in tie["text"]
           and "<b>«Туман»</b> — ты из тех, кто знает, чего хочет, но не знает, что сделать сегодня в 19:00." in tie["text"]
           and kb_shape(tie) == [[("Разгон", False, "qt:plan2027:razgon")], [("Туман", False, "qt:plan2027:tuman")]])
        feed.act(w1.clock(), "Лена", "нажимает «Разгон»")
        await w1.click(TR, "qt:plan2027:razgon")
        got = w1.new()
        feed.bot(got)
        ck("Ничья", "Выбор → диагноз «Разгон» в том же сообщении с подсказкой из PDF «У тебя два типа: «Разгон» и "
           "«Туман» — сделай оба действия», затем PDF и продажа под «Разгон»",
           [r["type"] for r in got] == ["edit", "file", "text"]
           and got[0]["text"].startswith("<b>Твой тип — «Разгон»</b>\nРазгон 4 · Туман 4 · Стекло 1 · Тишина 0\n"
                                         "У тебя два типа: «Разгон» и «Туман» — сделай оба действия. Действие типа "
                                         "«Туман» — в файле ниже.\n\n<b>«Разгон»")
           and got[2]["text"].startswith("В планере для тебя — <b>лестница старта</b>"))
        n_before = len(w1.session.log)
        await w1.click(TR, "qt:plan2027:tuman", mid=tie.get("mid"))
        ck("Ничья", "Второе нажатие кнопки ничьей — ничего не приходит, подсказка «Этот вопрос уже позади…»",
           len(w1.session.log) == n_before and w1.session.toasts[-1][1] == STALE
           and w1.db.get_quiz(TR, "plan2027")["result"] == "razgon")

        # ================================================================ 2в. ничья трёх и четырёх, «везде ≤ 2»
        feed.h("2в. Ничья трёх и четырёх типов, «везде 2 балла и меньше»",
               lenta="7. Ничья трёх-четырёх типов и «везде 2 балла и меньше»")
        for uid, scores, label, pick in ((TS, (3, 0, 3, 3), "Три", "steklo"), (TT, (5, 5, 5, 5), "Четыре", "tishina")):
            await w1.send(uid, "/start plan2027")
            await w1.click(uid, "qs:plan2027")
            await w1.quiz(uid, answers_for(*scores))
            got = w1.new()
            tie = [r for r in got if r["to"] == uid][-1]
            tied = [k for (k, _), s in zip(TYPES, scores) if s == max(scores)]
            feed.note(f"{label} типа вровень — вместо диагноза бот спрашивает:")
            feed.bot([tie])
            ck("Ничья", f"{label} вровень — кнопки только этих типов, у каждого портрет из PDF",
               tie["type"] == "edit" and callbacks(tie) == [f"qt:plan2027:{k}" for k in tied]
               and tie["text"].count("ты из тех, кто") == len(tied) and "сделай оба действия" not in tie["text"])
            await w1.click(uid, f"qt:plan2027:{pick}")
            got = w1.new()
            ck("Ничья", f"{label} вровень: выбор → диагноз, PDF, продажа; подсказки «сделай оба действия» нет",
               [r["type"] for r in got] == ["edit", "file", "text"]
               and got[0]["text"].startswith(f"<b>Твой тип — «{dict(TYPES)[pick]}»</b>")
               and "сделай оба действия" not in got[0]["text"])
        await w1.send(TL, "/start plan2027")
        await w1.click(TL, "qs:plan2027")
        await w1.quiz(TL, answers_for(2, 2, 1, 0))
        got = [r for r in w1.new() if r["to"] == TL]
        feed.note("Везде 2 балла и меньше (Разгон 2 · Туман 2 · Стекло 1 · Тишина 0) — как в PDF, тип «Туман». "
                  "Диагноз выглядит так (дальше те же PDF и продажа):")
        feed.bot(got[-3:-2])
        ck("«Везде ≤ 2»", "Везде 2 балла и меньше → «Туман» с пояснением из PDF «явного слабого места нет: начни с "
           "типа «Туман» и иди по его совету», без выбора типа",
           [r["type"] for r in got[-3:]] == ["edit", "file", "text"]
           and got[-3]["text"].startswith("<b>Твой тип — «Туман»</b>\nРазгон 2 · Туман 2 · Стекло 1 · Тишина 0\n"
                                          "Везде 2 балла и меньше — явного слабого места нет: начни с типа «Туман» и "
                                          "иди по его совету.") and "Вровень" not in got[-3]["text"])

        # ================================================================ 2г. ответ словом
        NAMES[TX] = "Маша"
        feed.h("2г. Ответ словом: «да», «нет», «иногда» во время теста", lenta="10. Ответ словом во время теста")
        await w1.send(TX, "/start plan2027")
        await w1.click(TX, "qs:plan2027")
        first_q = w1.new()[-1]
        feed.act(w1.clock(), "Маша", "вместо кнопки пишет `да`")
        await w1.send(TX, "да")
        got = w1.new()
        feed.bot(got)
        ck("Ответ словом", "«да» в чат — ответ на текущий вопрос: вопрос 2 приходит новым сообщением под ответом, у "
           "старого сообщения кнопки убраны",
           len(got) == 1 and got[0]["type"] == "text" and got[0]["text"].startswith("<b>Вопрос 2 из 12</b>")
           and first_q["mid"] in w1.session.unkb and w1.db.get_quiz(TX, "plan2027")["answers"] == "2")
        words = ["Нет", "иногда", "ДА!", "нет", "Иногда", "да", "нет", "нет", "да", "иногда", "нет"]
        for wd in words:
            await w1.send(TX, wd)
        got = [r for r in w1.new() if r["to"] == TX]
        feed.note("Дальше Маша так и отвечает словами (" + ", ".join(f"«{x}»" for x in words)
                  + ") — на 12-м ответе приходят диагноз, PDF и продажа.")
        ck("Ответ словом", "Регистр и знаки не мешают; после 12-го слова — диагноз (новым сообщением), PDF, продажа",
           w1.db.get_quiz(TX, "plan2027")["answers"] == "201201200210"
           and [r["type"] for r in got[-3:]] == ["text", "file", "text"]
           and got[-3]["text"].startswith("<b>Твой тип — «"))

        # ================================================================ 3. дожим через 30 минут по состоянию теста
        for uid in (AB, NS):
            await w1.send(uid, "/start plan2027")
            await w1.click(uid, "qs:plan2027")
        await w1.quiz(AB, VALS_TUMAN[:4])
        ab_q = [r for r in w1.session.log if r["to"] == AB and r["type"] == "text" and r["text"].startswith("<b>Вопрос")][0]
        w1.new()
        feed.h("3. Через 30 минут: дожим по состоянию теста — бросил, не начал, прошёл",
               lenta="8. Брошенный тест: дожим через 30 минут → «Продолжить»")
        feed.note("Человек ответил на 4 вопроса и закрыл чат.")
        await w1.run_until(dt(2026, 11, 29, 14, 40))
        got = w1.new()
        ab = [r for r in got if r["to"] == AB]
        feed.bot(ab)
        ck("Дожим 1", "Бросил на 5-м вопросе → «Ты остановился на вопросе 5 из 12 — осталось чуть-чуть 👇» и кнопки "
           "[Продолжить] / [Не напоминать]",
           len(ab) == 1 and ab[0]["text"] == ("Ты остановился на вопросе 5 из 12 — осталось чуть-чуть 👇\n"
                                             "Ответы сохранены: продолжишь с того же места.")
           and kb_shape(ab[0]) == [[("Продолжить", False, "qs:plan2027")], stop_row])
        w1.clock.advance(minutes=3)
        feed.act(w1.clock(), "Человек", "нажимает «Продолжить»")
        await w1.click(AB, "qs:plan2027")
        got2 = w1.new()
        feed.bot(got2)
        ck("Дожим 1", "«Продолжить» → тот же 5-й вопрос новым сообщением внизу чата, у старого кнопки убраны, "
           "ответы 1–4 сохранены",
           len(got2) == 1 and got2[0]["type"] == "text" and got2[0]["text"].startswith("<b>Вопрос 5 из 12</b>")
           and ab_q["mid"] in w1.session.unkb and w1.db.get_quiz(AB, "plan2027")["answers"] == "".join(map(str, VALS_TUMAN[:4])))
        await w1.quiz(AB, VALS_TUMAN, start=4)
        got3 = [r for r in w1.new() if r["to"] == AB]
        feed.note("Дальше — вопросы 6–12 в этом же сообщении и тот же результат: диагноз, PDF, продажа.")
        ck("Дожим 1", "Тест после «Продолжить» доходит до конца: диагноз, PDF, продажа",
           [r["type"] for r in got3[-3:]] == ["edit", "file", "text"] and w1.db.get_quiz(AB, "plan2027")["result"] == "tuman")
        feed.h("3. Через 30 минут: дожим по состоянию теста — бросил, не начал, прошёл",
               lenta="9. Дожим через 30 минут: «не начал» и «прошёл»")
        d1 = [r for r in got if r["to"] == A]
        feed.note("Аня прошла тест — через 30 минут:")
        feed.bot(d1)
        ck("Дожим 1", "Прошёл → «Свой тип ты уже знаешь…» (S1, 3.2, запасной вариант без кода) с 🔔 «в дни риска: 13, 17, "
           "19 и 24 января» и кнопки [Посмотреть, что внутри] / [Оплатить — 990 ₽] / [Не напоминать], без кнопок типов",
           len(d1) == 1 and d1[0]["text"].startswith("Свой тип ты уже знаешь — это место, где план обычно ломается.")
           and "🔔 И бот сам напишет тебе пару строк в дни риска: 13, 17, 19 и 24 января." in d1[0]["text"]
           and kb_shape(d1[0]) == [look_row] + pay_kb + [stop_row])
        ns = [r for r in got if r["to"] == NS]
        feed.note("Нажал «Начать тест», но не ответил ни на один вопрос, — через 30 минут:")
        feed.bot(ns)
        ck("Дожим 1", "Не начал (ни одного ответа) → «Тест займёт 2 минуты…» и кнопки [Начать тест] / [Не напоминать]",
           len(ns) == 1 and ns[0]["text"].startswith("Тест займёт 2 минуты: 12 вопросов, отвечаешь кнопками.")
           and kb_shape(ns[0]) == [[("Начать тест", False, "qs:plan2027")], stop_row])
        done_users = [u for u in (TR, TS, TT, TL, TX) if [r for r in got if r["to"] == u]]
        ck("Дожим 1", "Все, кто прошёл тест, получили вариант «прошёл»",
           all([r for r in got if r["to"] == u][0]["text"].startswith("Свой тип ты уже знаешь") for u in done_users)
           and len(done_users) == 5)

        feed.h("3б. Тип, написанный в чат словом")
        variants = {}
        for i, (word, key) in enumerate([("«стёкло»", "steklo"), ("ТУМАН", "tuman"), ('"Тишина"', "tishina"),
                                         ("разгон!", "razgon"), ("Стекло", "steklo")]):
            uid = 1201 + i
            if i == 0:
                feed.act(w1.clock(), "Человек", f"сам пишет `{word}` вместо нажатия кнопки")
            await w1.send(uid, word)
            got = [r for r in w1.new() if r["to"] == uid]
            if i == 0:
                feed.bot(got)
            same = (len(got) == 1 and got[0]["text"] == w1.funnel.type_text(plan, key)
                    and kb_shape(got[0]) == pay_kb + [look_row])
            variants[word] = f"«{dict(TYPES)[key]}»" if same else "другое"
        for i, word in enumerate(["туманно", "у меня туман"]):
            await w1.send(1301 + i, word)
            got = [r for r in w1.new() if r["to"] == 1301 + i]
            variants[word] = "«файлы по ссылке»" if len(got) == 1 and no_link(got[0]) else "другое"
        feed.note("Другие написания: " + "; ".join(f"`{k}` → {v}" for k, v in variants.items()))
        ck("Типы (K1)", "Название типа текстом (регистр, ё/е, кавычки не важны) — диагноз и оффер типа одним "
           "сообщением (те же слова, что type_*_diag + type_*_offer) с [Оплатить] и [Посмотреть, что внутри]",
           all(variants[k] != "другое" and variants[k] != "«файлы по ссылке»"
               for k in ("«стёкло»", "ТУМАН", '"Тишина"', "разгон!", "Стекло")), str(variants))
        ck("Типы (K1)", "Другие слова («туманно», «у меня туман») — обычный ответ «файлы по ссылке»",
           variants["туманно"] == variants["у меня туман"] == "«файлы по ссылке»")

        # ================================================================ 4. альбом → экран оплаты
        feed.h("4. «Посмотреть, что внутри» → альбом из 4 фото → экран оплаты",
               lenta="4. «Посмотреть, что внутри» → альбом → экран оплаты")
        w1.clock.advance(minutes=1)
        feed.act(w1.clock(), "Аня", "нажимает «Посмотреть, что внутри» под продажей")
        await w1.click(A, "look:plan2027", mid=sale.get("mid"))
        got = w1.new()
        feed.bot(got)
        album = got[0] if got else {}
        screen = got[-1] if got else {}
        ck("Альбом (K2)", "Сначала альбом: 4 фото m8 → m4 → m5 → m2, подпись только у первого (текст 3.1), HTML",
           len(got) == 2 and album["type"] == "album" and album["files"] == ALBUM
           and album["captions"][0] == plan.preview_album.caption and album["captions"][1:] == [None] * 3
           and album["caption"].startswith("Так выглядит планер изнутри 👆") and album["parse_mode"] == "HTML",
           " → ".join(album.get("files", [])))
        ck("Экран оплаты (K3)", "Потом экран оплаты (текст 3.1) с кнопками «Оплатить — 990 ₽» (ссылка) и "
           "«Вопросы»", screen.get("type") == "text"
           and screen["text"].startswith("<b>Анти-слив планер 2027</b> — план не на идеальные дни")
           and kb_shape(screen) == pay_kb + [[("Вопросы", False, "faq:plan2027")]]
           and pay_url(screen).startswith(f"{BASE}/pay/s.plan2027.{A}.0."))
        st = visible(screen.get("text", ""))
        ck("Экран оплаты (K3)", "На экране: «Оплата картой через Robokassa», без СБП; {care_when} 29.11 — «13, 17, 19 "
           "и 24 января»; возврат 30 дней после старта и «Пропусков не было? …»; ссылка на оферту",
           "Оплата картой через Robokassa" in st and "СБП" not in st
           and "🔔 Бот сам напишет тебе в дни риска: 13, 17, 19 и 24 января." in st
           and "30 дней после старта (старт — 11 января или день покупки, если позже)" in st
           and "Пропусков не было? Тогда хватит заполненного плана 14 дней." in st
           and f'<a href="{BASE}/offer.html">оферту</a>' in screen.get("text", ""))
        w1.clock.advance(minutes=1)
        feed.act(w1.clock(), "Аня", "ещё раз нажимает «Посмотреть, что внутри» — под дожимом через 30 минут")
        await w1.click(A, "look:plan2027", mid=d1[0]["mid"] if d1 else None)
        got = w1.new()
        feed.note(f"Бот сразу присылает тот же экран оплаты — альбом второй раз не приходит "
                  f"(сообщений: {len(got)}, альбомов: {sum(1 for r in got if r['type'] == 'album')}).")
        ck("Альбом (K2)", "Альбом — один раз на человека: повторное «Посмотреть, что внутри» → сразу экран оплаты",
           [r["type"] for r in got] == ["text"] and got[0]["text"] == screen.get("text"))
        await w1.click(TR, "look:plan2027")
        got = w1.new()
        ck("Альбом (K2)", "Альбом второму человеку уходит из кэша file_id (фото не загружаются заново)",
           [r["type"] for r in got] == ["album", "text"] and got[0]["cached"] == [True] * 4)

        # ================================================================ 5. FAQ
        feed.h("5. «Вопросы» → FAQ", lenta="4б. «Вопросы» → FAQ")
        w1.clock.advance(minutes=1)
        feed.act(w1.clock(), "Аня", "нажимает «Вопросы» на экране оплаты")
        await w1.click(A, "faq:plan2027")
        got = w1.new()
        feed.bot(got)
        ft = visible(got[0]["text"]) if got else ""
        ck("FAQ (K3)", "FAQ (текст 3.4) с одной кнопкой «Оплатить — 990 ₽»",
           len(got) == 1 and got[0]["text"].startswith("<b>Частые вопросы перед покупкой</b>") and kb_shape(got[0]) == pay_kb)
        ck("FAQ (K3)", "В FAQ: условия возврата, prostyeshagi@yandex.com, 30 дней после старта, 10 дней на возврат, "
           "«без всяких условий», «Картой на защищённой странице оплаты», без СБП и «гарантируем результат»",
           all(x in ft for x in ("prostyeshagi@yandex.com", "30 дней после старта", f"Вернём {PRICE} в течение 10 дней",
                                 "Пропусков не было? Тогда хватит заполненного плана 14 дней", "без всяких условий",
                                 "Картой на защищённой странице оплаты")) and "СБП" not in ft and "гарантируем" not in ft.lower())

        # ================================================================ 6. дожимы 2–5
        feed.h("6. Дожимы 2–5 человеку, который не купил (30.11.2026 → 26.02.2027)",
               lenta="11. Если не купил: дожимы 2–5 (30.11.2026 → 26.02.2027)")
        await w1.run_until(dt(2027, 2, 27, 12))
        got = w1.new()
        fu = [r for r in got if r["to"] == A]
        feed.bot(fu)
        ck("Дожимы", "Пришли дожимы 2–5 в нужное время: 30.11 14:00, 02.12 19:30, 11.01 19:30, 26.02 19:30",
           [hm(r["ts"]) for r in fu] == ["30.11 14:00", "02.12 19:30", "11.01 19:30", "26.02 19:30"],
           ", ".join(hm(r["ts"]) for r in fu))
        n_fu = w1.db.one("SELECT COUNT(*) c FROM events WHERE tg_id=? AND event LIKE 'followup_%'", (A,))["c"]
        per_user = [r["c"] for r in w1.db.q("SELECT COUNT(*) c FROM events WHERE event LIKE 'followup_%' GROUP BY tg_id")]
        ck("Дожимы", "Дожимов всего 5 (тип, альбом и FAQ — ответы на кнопки, не дожимы); ни у кого больше 5",
           n_fu == 5 and max(per_user) <= 5, f"у Ани: {n_fu}, максимум у одного человека: {max(per_user)}")
        ck("Фото-дожим (K4)", "Дожим через 24 часа — фото m5_relapse.png с подписью (текст 3.2, дожим 2) ≤ 1024 знаков",
           bool(fu) and fu[0]["type"] == "photo" and fu[0]["file"] == "m5_relapse.png"
           and fu[0]["caption"].startswith("Самое опасное в целях — не старт, а день после пропуска.")
           and utf16_len(visible(fu[0]["caption"])) <= TG_MAX_CAPTION and fu[0]["parse_mode"] == "HTML",
           f"подпись: {utf16_len(visible(fu[0]['caption'])) if fu else 0} знаков")
        ck("Дожимы (K5)", "Под дожимами 2–5: «Оплатить — 990 ₽» (ссылка), «Посмотреть, что внутри», «Не напоминать»",
           len(fu) == 4 and all(kb_shape(r) == pay_kb + [look_row, stop_row] for r in fu))
        ck("Дожимы", "11.01 (после старта) {care_when} сам стал «на 3-й, 7-й и 14-й день после покупки и 19 января»",
           len(fu) > 2 and "🔔 А в дни риска бот напишет тебе сам: на 3-й, 7-й и 14-й день после покупки и 19 января."
           in fu[2]["text"])
        ck("Дожимы", "В последнем дожиме дата конца продаж подставлена: «в воскресенье, 28.02»",
           bool(fu) and "в воскресенье, 28.02, в 23:59" in fu[-1]["text"])
        ck("Дожимы", "Ни одного дожима в тихие часы 21:00–10:00",
           all(10 <= datetime.fromtimestamp(r["ts"], MSK).hour < 21 for r in [*d1, *fu]))

        # ================================================================ 11. после 28.02 — тот, кто не купил
        feed.h("11. После 28.02: 28.02 в 23:50 ещё можно купить, 01.03 — уже нет")
        await w1.run_until(dt(2027, 2, 28, 23, 50))
        old_url = pay_url(fu[-1])
        st, loc, _ = await w1.open(old_url)
        feed.act(w1.clock(), "Аня", f"открывает кнопку «Оплатить» из дожима → {st} → "
                 f"{'страница оплаты Robokassa' if st == 302 else loc}")
        ck("Конец продаж", "28.02 в 23:50 ссылка оплаты ещё работает", st == 302)
        await w1.run_until(dt(2027, 3, 1, 0, 10))
        st, h1, p = await w1.open(old_url)
        pages.append(f"{h1}. {p}")
        feed.act(w1.clock(), "Аня", f"ту же кнопку 01.03 в 00:10 → страница бота: «{h1}» — {p}")
        ck("Конец продаж", "01.03 в 00:10 та же ссылка — страница «Продажи закрыты», заказ не создаётся",
           st == 200 and h1 == "Продажи закрыты"
           and w1.db.one("SELECT COUNT(*) c FROM orders WHERE created_at>=?", (dt(2027, 3, 1, 0, 0).timestamp(),))["c"] == 0)
        await w1.run_until(dt(2027, 3, 1, 10, 0))
        feed.act(w1.clock(), "Аня", "нажимает старую кнопку «Посмотреть, что внутри» под продажей")
        await w1.click(A, "look:plan2027", mid=sale.get("mid"))
        got = w1.new()
        feed.bot(got)
        closed = "Продажи «Анти-слив планера 2027» закрылись 28 февраля."
        ck("Конец продаж", "Старая кнопка «Посмотреть, что внутри» → «Продажи … закрылись 28 февраля», без альбома и "
           "оплаты", len(got) == 1 and got[0]["text"] == closed and got[0]["kb"] == [])
        got = []
        for uid, data in ((A, "qs:plan2027"), (NS, "q:plan2027:0:1"), (A, "type:plan2027:tuman"), (A, "faq:plan2027")):
            await w1.click(uid, data)
            got += w1.new()
        ck("Конец продаж", "Старые кнопки «Начать тест», ответа на вопрос, типа и «Вопросы» → то же "
           "«закрылись», без теста, альбома и оплаты",
           [r["text"] for r in got] == [closed] * 4 and all(r["kb"] == [] for r in got)
           and w1.db.get_quiz(NS, "plan2027")["step"] == 0)
        await w1.send(TS, "туман")
        got = w1.new()
        ck("Конец продаж", "Название типа текстом после 28.02 — обычный ответ «файлы по ссылке», не продажа",
           len(got) == 1 and no_link(got[0]))
        NAMES[F] = "Ира"
        feed.act(w1.clock(), "Новый человек", "переходит по ссылке `?start=plan2027` 01.03")
        await w1.send(F, "/start plan2027")
        got = w1.new()
        feed.bot(got)
        ck("Конец продаж", "Новый человек после 28.02 — одно сообщение «Продажи закрылись», без файла и дожимов",
           len(got) == 1 and got[0]["type"] == "text" and got[0]["text"] == closed
           and w1.jobs(F, "followup") == [])
        w1.clock.advance(minutes=1)
        feed.act(w1.clock(), "Новый человек", "пишет `АНТИСЛИВ`")
        await w1.send(F, "АНТИСЛИВ")
        got = w1.new()
        feed.bot(got)
        ck("Конец продаж", "Кодовое слово после 28.02 — то же «Продажи закрылись»",
           len(got) == 1 and got[0]["text"] == closed)
        all_recs += w1.session.log

    # ---------------------------------------------------------------- 6б. тихие часы, «Не напоминать», поздние лиды
    feed.h("6б. Тихие часы, «Не напоминать» под дожимом, поздние лиды")
    async with World(plan_root, dt(2026, 11, 29, 20, 45)) as wq:
        await wq.send(2101, "/start plan2027")
        await wq.click(2101, "qs:plan2027")
        jobs = [(s, t) for s, t, _ in wq.jobs(2101, "followup")]
        feed.note("«Начать тест» нажат 29.11 в 20:45 → дожимы: " + "; ".join(f"№{s + 1} — {t}" for s, t in jobs[:3])
                  + " (30 минут попали бы на 21:15 — перенесено на 10:00)")
        ck("Тихие часы", "Дожим «через 30 мин» в 21:15 переносится на 10:00 следующего дня",
           jobs[:3] == [(0, "30.11 10:00"), (1, "30.11 20:45"), (2, "02.12 19:30")], str(jobs))
        wq.new()
        await wq.run_until(dt(2026, 11, 30, 10, 0))
        got = wq.new()
        feed.bot(got)
        feed.act(wq.clock(), "Человек", "нажимает «Не напоминать» под дожимом")
        await wq.click(2101, "stop:plan2027")
        got2 = wq.new()
        feed.bot(got2)
        await wq.run_until(dt(2027, 2, 27, 12))
        after = [r for r in wq.new() if r["to"] == 2101]
        ck("«Не напоминать»", "После «Не напоминать» под дожимом — подтверждение и больше ни одного дожима "
           "(включая 11.01 и 26.02)", len(got2) == 1 and after == []
           and {st for _, _, st in wq.jobs(2101, "followup")} >= {"cancelled"})
        ck("«Не напоминать»", "Подтверждение не отправляет на /start: «Бесплатный файл остаётся выше в этом чате»",
           bool(got2) and got2[0]["text"] == "Хорошо, больше не напоминаю. Бесплатный файл остаётся выше в этом чате.")
        all_recs += wq.session.log

    async with World(plan_root, dt(2027, 1, 7, 12, 0)) as wj:
        await wj.send(2102, "/start plan2027")
        await wj.click(2102, "qs:plan2027")
        jobs = [t for _, t, _ in wj.jobs(2102, "followup")]
        feed.note("«Начать тест» нажат 07.01 → дожимы: " + ", ".join(jobs) + " (11.01 не ставится — меньше 5 дней после "
                  "старта теста; 26.02 — ставится)")
        ck("Дожимы", "Лид 07.01: дожима 11.01 нет (min_days_after_lead=5), 26.02 есть",
           jobs == ["07.01 12:30", "08.01 12:00", "10.01 19:30", "26.02 19:30"], str(jobs))
        all_recs += wj.session.log
    async with World(plan_root, dt(2027, 2, 22, 12, 0)) as wl:
        await wl.send(2103, "/start plan2027")
        await wl.click(2103, "qs:plan2027")
        jobs = [t for _, t, _ in wl.jobs(2103, "followup")]
        wl.new()
        await wl.run_until(dt(2027, 3, 2))
        got = [r for r in wl.new() if r["to"] == 2103]
        feed.note("«Начать тест» нажат 22.02 → дожимы: " + ", ".join(jobs) + " (26.02 не ставится; в каждый дожим "
                  "сама добавляется строка о дедлайне — и в подпись фото тоже). Дожим через 24 часа выглядит так:")
        feed.bot(got[1:2])
        ck("Дожимы", "Лид 22.02: 3 дожима, без 26.02; в каждом строка «Продажи … открыты до 28.02 включительно»",
           jobs == ["22.02 12:30", "23.02 12:00", "25.02 19:30"] and len(got) == 3
           and all(shown(r).endswith(f"Продажи «{TITLE}» открыты до 28.02 включительно.") for r in got), str(jobs))
        ck("Фото-дожим (K4)", "Подпись фото-дожима вместе со строкой о конце продаж ≤ 1024 знаков",
           len(got) > 1 and got[1]["type"] == "photo" and utf16_len(visible(got[1]["caption"])) <= TG_MAX_CAPTION,
           f"{utf16_len(visible(got[1]['caption'])) if len(got) > 1 else 0} знаков")
        all_recs += wl.session.log

    # ================================================================ 7–9, 11б, 12. покупка 29.11
    NAMES[B] = "Оля"
    async with World(plan_root, dt(2026, 11, 29, 15, 0)) as w2:
        feed.h("7. Оплата: продажа → «Посмотреть, что внутри» → экран оплаты → Robokassa → выдача",
               lenta="5. Оплата → «Спасибо» и три файла")
        sale_b = await w2.to_sale(B)
        w2.clock.advance(minutes=5)
        w2.new()
        feed.note("Оля пришла по ссылке, прошла самотест и получила диагноз, PDF и продажу (как в разделах 1–3).")
        ck("Экран оплаты", "Под продажей — кнопка «Оплатить — 990 ₽» сразу ведёт на оплату (короткий путь)",
           pay_url(sale_b).startswith(f"{BASE}/pay/s.plan2027.{B}.0."))
        feed.act(w2.clock(), "Оля", "нажимает «Посмотреть, что внутри» под продажей")
        await w2.click(B, "look:plan2027")
        got = w2.new()
        feed.note("Бот присылает альбом из 4 фото и экран оплаты — ровно как в разделе 4 (у Оли альбом первый раз).")
        url = pay_url(got[-1]) if got else ""
        ck("Экран оплаты", "«Посмотреть, что внутри» → альбом, затем экран оплаты с «Оплатить — 990 ₽» (ссылка на наш "
           "сервер) и «Вопросы»", [r["type"] for r in got] == ["album", "text"]
           and kb_shape(got[-1]) == pay_kb + [[("Вопросы", False, "faq:plan2027")]]
           and url.startswith(f"{BASE}/pay/s.plan2027.{B}.0."), url)
        ck("Экран оплаты", "На экране оплаты нет курса/пакета, кнопок ровно две",
           len(got[-1]["kb"]) == 2 and "курс" not in got[-1]["text"].lower())

        w2.clock.advance(minutes=1)
        st, loc, _ = await w2.open(url)
        q = {k: v[0] for k, v in parse_qs(urlparse(loc).query).items()}
        feed.act(w2.clock(), "Оля", f"нажимает «Оплатить — 990 ₽» → наш сервер отвечает **{st}** → "
                 f"`{loc.split('?')[0]}` с параметрами:")
        feed.raw(*[f"    {k} = {v}" for k, v in q.items()], "")
        exp_sig = md5(f"{MERCHANT}:990.00:{q.get('InvId')}:{LIVE_P1}:Shp_kind=single:Shp_product=plan2027:Shp_tg={B}")
        ck("Оплата", "Ссылка Robokassa: сумма 990.00, InvId с 100000, описание, Shp_*, без IsTest в боевом режиме",
           st == 302 and q.get("OutSum") == "990.00" and q.get("InvId") == "100000" and "IsTest" not in q
           and q.get("Description") == "PDF-планер Анти-слив 2027" and q.get("Shp_product") == "plan2027"
           and q.get("Shp_tg") == str(B) and q.get("MerchantLogin") == MERCHANT)
        ck("Оплата", "Подпись ссылки (Пароль №1, MD5) совпадает с независимым расчётом", q.get("SignatureValue") == exp_sig)
        inv = int(q["InvId"])
        w2.clock.advance(minutes=2)
        params = w2.result_params(inv)
        status, body = await w2.post_result(params)
        feed.act(w2.clock(), "Robokassa → ResultURL", f"POST OutSum={params['OutSum']}, InvId={inv}, "
                 f"Shp_kind/Shp_product/Shp_tg, SignatureValue (Пароль №2) → ответ сервера `{status} {body}`")
        got = w2.new()
        feed.bot(got, {B: "Оле"})
        mine = [r for r in got if r["to"] == B]
        ck("Выдача", "ResultURL → «OK100000», заказ оплачен", (status, body) == (200, "OK100000")
           and w2.db.get_order(inv).status == "paid")
        ck("Выдача", "Человек получил «спасибо» и 3 файла: A4 → телефон → обои, с подписями",
           [r["type"] for r in mine] == ["text", "file", "file", "file"]
           and [(r["file"], r["caption"]) for r in mine[1:]] == PAID_ORDER
           and [r["path"].name for r in mine[1:]] == ["paid_planer_2027_a4.pdf", "paid_planer_2027_phone.pdf",
                                                       "paid_wallpaper_2027.png"])
        ck("Выдача", "«Спасибо» про три файла: «… A4 для печати и планшета, версия для телефона и обои. Потеряешь — /files.»",
           bool(mine) and mine[0]["text"] == "Спасибо! Ниже твой планер: A4 для печати и планшета, версия для "
                                             "телефона и обои. Потеряешь — /files.")
        adm = [r for r in got if r["to"] == ADMIN]
        ck("Выдача", "Админу одно уведомление «Оплата: 990 ₽ … файлы выданы»",
           len(adm) == 1 and adm[0]["text"].startswith(f"Оплата: {PRICE} — продукт: {TITLE}")
           and "файлы выданы" in adm[0]["text"])
        ck("Выдача", "Дожимы после оплаты отменены, напоминания покупателю поставлены",
           {s for _, _, s in w2.jobs(B, "followup")} == {"cancelled"} and len(w2.jobs(B, "care")) == 4)
        h1, p = await w2.success_page(inv)
        pages.append(f"{h1}. {p}")
        feed.act(w2.clock(), "Браузер", f"Robokassa возвращает на SuccessURL → страница бота: «{h1}» — {p}")

        feed.h("8. /files")
        w2.clock.advance(minutes=10)
        feed.act(w2.clock(), "Оля", "пишет `/files`")
        await w2.send(B, "/files")
        got = w2.new()
        feed.bot(got)
        ck("/files", "/files → снова 3 файла в том же порядке и с теми же подписями (из кэша file_id)",
           [(r["file"], r["caption"]) for r in got] == PAID_ORDER and all(r["cached"] for r in got))

        feed.h("12. Повторная покупка — «уже есть»")
        w2.clock.advance(minutes=10)
        feed.act(w2.clock(), "Оля", "снова переходит по ссылке `?start=plan2027`")
        await w2.send(B, "/start plan2027")
        got = w2.new()
        feed.bot(got)
        ck("Уже есть", "Повторный переход по ссылке купившим — сразу 3 платных файла, без теста и согласия",
           [(r["file"], r["caption"]) for r in got] == PAID_ORDER)
        feed.act(w2.clock(), "Оля", "нажимает старую кнопку «Посмотреть, что внутри» под продажей")
        await w2.click(B, "look:plan2027", mid=sale_b.get("mid"))
        got = w2.new()
        feed.bot(got)
        owned_txt = f"«{TITLE}» у тебя уже есть. Прислать файлы ещё раз: /files"
        ck("Уже есть", "Старая кнопка «Посмотреть, что внутри» → «у тебя уже есть … /files», без альбома и оплаты",
           len(got) == 1 and got[0]["text"] == owned_txt and got[0]["kb"] == [])
        got = []
        for data in ("qs:plan2027", "q:plan2027:3:1", "type:plan2027:steklo", "faq:plan2027"):
            await w2.click(B, data)
            got += w2.new()
        ck("Уже есть", "Старые кнопки «Начать тест», ответа, типа и FAQ у купившей → «у тебя уже есть»",
           [r["text"] for r in got] == [owned_txt] * 4)
        st, h1, p = await w2.open(url)
        pages.append(f"{h1}. {p}")
        feed.act(w2.clock(), "Оля", f"открывает старую ссылку «Оплатить» → страница бота: «{h1}» — {p}")
        ck("Уже есть", "Старая ссылка оплаты → «Уже оплачено», второй заказ не создан",
           h1 == "Уже оплачено" and w2.db.one("SELECT COUNT(*) c FROM orders")["c"] == 1)
        feed.act(w2.clock(), "Оля", "пишет `антислив`")
        await w2.send(B, "антислив")
        got = w2.new()
        feed.bot(got)
        ck("Уже есть", "Кодовое слово от купившего — 3 платных файла", [(r["file"], r["caption"]) for r in got] == PAID_ORDER)
        w2.clock.advance(minutes=11)
        feed.act(w2.clock(), "Оля", "пишет «а где мой планер?»")
        await w2.send(B, "а где мой планер?")
        got = w2.new()
        feed.bot(got)
        ck("Уже есть", "Покупатель, написавший текстом, видит подсказку про /files",
           len(got) == 1 and "Уже есть покупка — напиши /files" in got[0]["text"])

        feed.h("9. Напоминания после покупки — покупка 29.11.2026")
        await w2.run_until(dt(2027, 1, 26))
        got = w2.new()
        care = [r for r in got if r["to"] == B]
        feed.bot(care)
        ck("Напоминания", "Покупка 29.11: 13.01, 17.01, 19.01, 24.01 в 12:00 — те самые «13, 17, 19 и 24 января» с "
           "экрана оплаты; под каждым «Не напоминать»",
           [hm(r["ts"]) for r in care] == ["13.01 12:00", "17.01 12:00", "19.01 12:00", "24.01 12:00"]
           and all(callbacks(r) == ["carestop:plan2027"] and btn_texts(r) == ["Не напоминать"] for r in care),
           ", ".join(hm(r["ts"]) for r in care))

        feed.h("11б. После 28.02 — тот, кто купил")
        await w2.run_until(dt(2027, 3, 5, 12))
        w2.new()
        feed.act(w2.clock(), "Оля", "05.03 переходит по ссылке `?start=plan2027`")
        await w2.send(B, "/start plan2027")
        got = w2.new()
        feed.bot(got)
        ck("Конец продаж", "Купивший после 28.02 по ссылке получает свои 3 файла",
           [(r["file"], r["caption"]) for r in got] == PAID_ORDER)
        await w2.send(B, "/files")
        got = w2.new()
        ck("Конец продаж", "Купивший после 28.02: /files — 3 файла", [(r["file"], r["caption"]) for r in got] == PAID_ORDER)
        all_recs += w2.session.log

    # ---------------------------------------------------------------- 9б. покупки 05.01, 15.01, 20.02 и «Не напоминать»
    feed.h("9б. Напоминания для покупок 29.11, 05.01, 15.01, 20.02")
    table = [("29.11.2026", ["13.01 12:00", "17.01 12:00", "19.01 12:00", "24.01 12:00"])]
    expected = {
        "05.01.2027": ["13.01 12:00", "17.01 12:00", "19.01 12:00", "24.01 12:00"],
        "15.01.2027": ["18.01 12:00", "19.01 12:00", "22.01 12:00", "29.01 12:00"],
        "20.02.2027": ["23.02 12:00", "27.02 12:00", "06.03 12:00"],
    }
    stop_feed: list[dict] = []
    for start, uid in ((dt(2027, 1, 5, 15), C), (dt(2027, 1, 15, 15), D), (dt(2027, 2, 20, 15), E)):
        async with World(plan_root, start) as w:
            await w.buy(uid)
            if uid == C:  # второй покупатель в тот же день нажмёт «Не напоминать» после первого напоминания
                w.clock.advance(minutes=10)
                await w.buy(C2)
            w.new()
            if uid == C:
                await w.run_until(dt(2027, 1, 13, 12, 5))
                await w.click(C2, "carestop:plan2027")
                stop_feed = [r for r in w.session.log if r["to"] == C2][-2:]
            await w.run_until(start.timestamp() + 45 * 86400)
            care = [r for r in w.session.log if r["to"] == uid and "carestop:plan2027" in callbacks(r)]
            times = [r["ts"] for r in care]
            label = start.strftime("%d.%m.%Y")
            table.append((label, [hm(t) for t in times]))
            ck("Напоминания", f"Покупка {label}: " + ", ".join(expected[label]),
               [hm(t) for t in times] == expected[label], ", ".join(hm(t) for t in times))
            gaps_ok = all(b - a >= 72 * 3600 or hm(b) == "19.01 12:00" for a, b in zip(times, times[1:]))
            ck("Напоминания", f"Покупка {label}: между напоминаниями ≥ 3 дней (кроме обязательного 19.01)", gaps_ok)
            ck("Напоминания", f"Покупка {label}: ничего в тихие часы 21–10",
               all(10 <= datetime.fromtimestamp(t, MSK).hour < 21 for t in times))
            if uid == C:
                c2 = [r for r in w.session.log if r["to"] == C2 and "carestop:plan2027" in callbacks(r)]
                ck("«Не напоминать»", "Покупатель нажал «Не напоминать» после 13.01 — подтверждение и больше ни одного",
                   [hm(r["ts"]) for r in c2] == ["13.01 12:00"]
                   and stop_feed[-1]["text"] == f"Хорошо, больше не напоминаю про «{TITLE}». Файлы всегда здесь: /files")
            all_recs += w.session.log
    feed.raw("| Покупка | Напоминания (МСК) |", "|---|---|",
             *[f"| {d} | {', '.join(t)} |" for d, t in table], "")
    feed.note("19.01 — обязательное (force: true): уходит, даже если с прошлого прошло меньше 3 дней. "
              "У покупки 20.02 даты 19.01 нет — она уже прошла.")
    feed.note("Покупатель от 05.01 нажал «Не напоминать» под первым напоминанием:")
    feed.bot(stop_feed)

    # ================================================================ 10. {care_when}
    feed.h("10. Строка 🔔 на экране оплаты меняется сама ({care_when})")
    when_rows = []
    tishina_late: list[dict] = []
    for i, (when, label) in enumerate([(dt(2026, 11, 29, 15), "29.11.2026 (до старта 11.01)"),
                                       (dt(2027, 1, 11, 15), "11.01.2027 (день старта)"),
                                       (dt(2027, 1, 18, 15), "18.01.2027 15:00"),
                                       (dt(2027, 1, 20, 12), "20.01.2027")]):
        async with World(plan_root, when) as wc:
            uid = 5001 + i
            await wc.send(uid, "/start plan2027")
            await wc.click(uid, "qs:plan2027")
            await wc.click(uid, "look:plan2027")
            screen = wc.to(uid)[-1]["text"]
            line = next((ln for ln in screen.split("\n") if ln.startswith("🔔")), "")
            await wc.click(uid, "type:plan2027:tishina")
            tishina = wc.to(uid)[-1]
            when_rows.append((label, line, tishina["text"]))
            if i == 3:
                wc.new()
                tishina_late = [tishina]
            all_recs += wc.session.log
    feed.raw("| Человек открыл экран оплаты | Что написано в строке 🔔 |", "|---|---|",
             *[f"| {lb} | {ln} |" for lb, ln, _ in when_rows], "")
    feed.note("Те же слова — в сообщении «Тишина» и в дожиме 11.01. «И 19 января» пропадает, когда до "
              "напоминания 19.01 остаётся меньше суток (как в расписании напоминаний). Так «Тишина» выглядит 20.01:")
    feed.bot(tishina_late)
    exp_lines = ["🔔 Бот сам напишет тебе в дни риска: 13, 17, 19 и 24 января.",
                 "🔔 Бот сам напишет тебе в дни риска: на 3-й, 7-й и 14-й день после покупки и 19 января.",
                 "🔔 Бот сам напишет тебе в дни риска: на 3-й, 7-й и 14-й день после покупки.",
                 "🔔 Бот сам напишет тебе в дни риска: на 3-й, 7-й и 14-й день после покупки."]
    ck("{care_when}", "До 11.01 — «13, 17, 19 и 24 января», с 11.01 — «на 3-й, 7-й и 14-й день после покупки» "
       "(до 18.01 ещё «и 19 января»), руками менять не нужно",
       [ln for _, ln, _ in when_rows] == exp_lines, " / ".join(ln for _, ln, _ in when_rows))
    ck("{care_when}", "«Тишина» говорит то же, что экран оплаты, в те же даты",
       all(ln.replace("🔔 Бот сам напишет тебе в дни риска: ", "") in t for _, ln, t in when_rows))

    # ================================================================ 13–14. текст без ссылки, кодовое слово
    NAMES[G] = "Света"
    async with World(plan_root, dt(2026, 11, 29, 16, 0)) as w6:
        feed.h("13. /start без параметра и произвольный текст")
        feed.act(w6.clock(), "Человек", "нажимает «Старт» без ссылки (боту приходит `/start`)")
        await w6.send(G, "/start")
        got = w6.new()
        feed.bot(got)
        ck("Без ссылки", "/start без параметра — одно сообщение «файлы по ссылке», без кнопок",
           len(got) == 1 and no_link(got[0]) and got[0]["kb"] == [])
        w6.clock.advance(minutes=1)
        feed.act(w6.clock(), "Человек", "сразу пишет «привет, а где планер?»")
        await w6.send(G, "привет, а где планер?")
        got = w6.new()
        feed.note("Бот молчит: то же сообщение было минуту назад (не чаще раза в 10 минут).")
        ck("Без ссылки", "Текст сразу после — тишина (не чаще раза в 10 минут)", got == [])
        w6.clock.advance(minutes=11)
        feed.act(w6.clock(), "Человек", "через 11 минут пишет «ау»")
        await w6.send(G, "ау")
        got = w6.new()
        feed.bot(got)
        ck("Без ссылки", "Через 10+ минут — снова одно сообщение «файлы по ссылке»", len(got) == 1)
        feed.act(w6.clock(), "Человек", "пишет `/files` (покупок нет)")
        await w6.send(G, "/files")
        got = w6.new()
        feed.bot(got)
        feed.act(w6.clock(), "Человек", "пишет `/help`")
        await w6.send(G, "/help")
        got = w6.new()
        feed.bot(got)
        ck("Без ссылки", "/help — текст с офертой, политикой и поддержкой, без «/start — начать»",
           len(got) == 1 and "prostyeshagi@yandex.com" in got[0]["text"] and f"{BASE}/offer.html" in got[0]["text"]
           and "/start" not in got[0]["text"])
        all_recs += w6.session.log

    NAMES[H] = "Катя"
    async with World(plan_root, dt(2026, 11, 29, 17, 0)) as w7:
        feed.h("14. Кодовое слово АНТИСЛИВ, написанное вручную")
        feed.act(w7.clock(), "Человек", "пишет боту `АНТИСЛИВ`")
        await w7.send(H, "АНТИСЛИВ")
        got = w7.new()
        feed.bot(got)
        ck("Кодовое слово", "«АНТИСЛИВ» вручную — то же, что ссылка: приветствие самотеста и кнопка «Начать тест»",
           len(got) == 1 and got[0]["text"].startswith(INTRO) and callbacks(got[0]) == ["qs:plan2027"])
        await w7.click(H, "qs:plan2027")
        got = w7.new()
        feed.act(w7.clock(), "Человек", "нажимает «Начать тест»")
        feed.bot(got)
        ck("Кодовое слово", "После «Начать тест» — вопрос 1", len(got) == 1 and got[0]["text"].startswith("<b>Вопрос 1 из 12"))
        variants = {}
        for i, word in enumerate(["антислив", "Анти-слив!", "анти слив", "АНТИСЛИВ 2027", "антислив2027"]):
            uid = 3000 + i
            await w7.send(uid, word)
            got = [r for r in w7.new() if r["to"] == uid]
            variants[word] = "самотест" if got and callbacks(got[0]) == ["qs:plan2027"] else "«файлы по ссылке»"
        feed.note("Другие написания: " + "; ".join(f"`{k}` → {v}" for k, v in variants.items()))
        ck("Кодовое слово", "Регистр, дефис, пробел и «!» не мешают («антислив», «Анти-слив!», «анти слив»)",
           all(variants[k] == "самотест" for k in ["антислив", "Анти-слив!", "анти слив"]))
        all_recs += w7.session.log

    # ================================================================ 15. логика: двойные отправки, блокировка, Robokassa
    feed.h("15. Проверки логики (коротко)")
    # двойное нажатие «Начать тест», ответа, последнего ответа и «Посмотреть, что внутри» — через настоящий роутер
    async with World(plan_root, dt(2026, 11, 29, 14)) as w:
        await w.send(4001, "/start plan2027")
        await asyncio.gather(w.click(4001, "qs:plan2027"), w.click(4001, "qs:plan2027"))
        n = len([r for r in w.to(4001) if r["type"] == "text" and r["text"].startswith("<b>Вопрос 1")])
        ck("Двойные отправки", "Двойное нажатие «Начать тест» — один вопрос, вторая подсказка «Тест уже идёт…»",
           n == 1 and "Тест уже идёт — вопрос ниже 👇" in [x for _, x in w.session.toasts], f"вопросов: {n}")
        qm = w.msg_with(4001, "q:plan2027:0:2")
        await asyncio.gather(w.click(4001, "q:plan2027:0:2", mid=qm), w.click(4001, "q:plan2027:0:0", mid=qm))
        row = w.db.get_quiz(4001, "plan2027")
        ck("Двойные отправки", "Двойное нажатие ответа — засчитан один, второй — подсказка «Этот вопрос уже позади…»",
           row["answers"] in ("2", "0") and row["step"] == 1 and w.session.toasts[-1][1] == STALE
           and sum(1 for r in w.to(4001) if r["type"] == "edit") == 1)
        await w.quiz(4001, VALS_TUMAN[:11], start=1)
        qm = w.msg_with(4001, "q:plan2027:11:1")
        await asyncio.gather(w.click(4001, "q:plan2027:11:1", mid=qm), w.click(4001, "q:plan2027:11:1", mid=qm))
        kinds = [r["type"] for r in w.new()][-3:]
        n_files = len([r for r in w.to(4001) if r["type"] == "file"])
        ck("Двойные отправки", "Двойное нажатие последнего ответа — один диагноз, один PDF, одна продажа",
           kinds == ["edit", "file", "text"] and n_files == 1, " → ".join(kinds))
        feed.note(f"Двойное нажатие «Начать тест»: вопросов пришло — {n}; двойной ответ засчитан один раз; "
                  f"двойной последний ответ: PDF пришёл {n_files} раз.")
        await asyncio.gather(w.click(4001, "look:plan2027"), w.click(4001, "look:plan2027"))
        kinds = [r["type"] for r in w.new()]
        ck("Двойные отправки", "Двойное нажатие «Посмотреть, что внутри» — один альбом, и он приходит раньше экрана "
           "оплаты", kinds == ["album", "text", "text"], " → ".join(kinds))
        feed.note(f"Двойное нажатие «Посмотреть, что внутри»: {' → '.join(kinds)}.")
        all_recs += w.session.log
    # /files, пока идёт выдача (медленная загрузка)
    async with World(plan_root, dt(2026, 11, 29, 14)) as w:
        st, loc, _ = await w.open(pay_url(await w.to_sale(4002)))
        inv = int(parse_qs(urlparse(loc).query)["InvId"][0])
        w.session.doc_delay = 0.05
        r = await w.client.post("/robokassa/result", data=w.result_params(inv))
        assert await r.text() == f"OK{inv}"
        await w.send(4002, "/files")              # человек жмёт /files, пока файлы ещё грузятся
        await w.funnel.drain()
        await w.run_until(w.clock.ts + 3600)
        paid = [r for r in w.to(4002) if r["type"] == "file" and r["file"] != LEAD_NAME]
        ck("Двойные отправки", "/files во время выдачи — файлы не приходят дважды", len(paid) == 3,
           f"платных файлов: {len(paid)}")
        feed.note(f"/files, пока идёт выдача: платных файлов пришло — {len(paid)}.")
        all_recs += w.session.log
    # повторный и одновременный ResultURL, неверная подпись, сумма
    async with World(plan_root, dt(2026, 11, 29, 14)) as w:
        st, loc, _ = await w.open(pay_url(await w.to_sale(4003)))
        inv = int(parse_qs(urlparse(loc).query)["InvId"][0])
        bad = w.result_params(inv)
        bad["SignatureValue"] = "0" * 32
        r1 = await w.post_result(bad)
        r2 = await w.post_result(w.result_params(inv, password2=LIVE_P1))
        ck("Robokassa", "Неверная подпись (мусор / Пароль №1 вместо №2) → 400, заказ не оплачен, человеку ничего",
           r1 == (400, "bad sign") and r2 == (400, "bad sign") and w.db.get_order(inv).status == "new"
           and not [x for x in w.to(4003) if x["type"] == "text" and x["text"].startswith("Спасибо")])
        w.new()
        r3 = await w.post_result(w.result_params(inv, out_sum="1.000000"))
        adm = [x for x in w.new() if x["to"] == ADMIN]
        ck("Robokassa", "Сумма 1.00 вместо 990 (подпись верная) → 400, файлов нет, админу «ВНИМАНИЕ»",
           r3 == (400, "amount mismatch") and w.db.get_order(inv).status == "new" and len(adm) == 1
           and "ВНИМАНИЕ" in adm[0]["text"], adm[0]["text"] if adm else "")
        res = await asyncio.gather(w.post_result(w.result_params(inv)), w.post_result(w.result_params(inv)))
        await w.post_result(w.result_params(inv))
        paid = [x for x in w.to(4003) if x["type"] == "file" and x["file"] != LEAD_NAME]
        adm = [x for x in w.to(ADMIN) if x["text"].startswith("Оплата")]
        ck("Robokassa", "Повторный и одновременный ResultURL → каждый раз OK, выдача и уведомление — один раз",
           all(x == (200, f"OK{inv}") for x in res) and len(paid) == 3 and len(adm) == 1)
        all_recs += w.session.log
    # тестовый режим IsTest
    async with World(plan_root, dt(2026, 11, 29, 14), is_test=True) as w:
        st, loc, _ = await w.open(pay_url(await w.to_sale(4004)))
        q = {k: v[0] for k, v in parse_qs(urlparse(loc).query).items()}
        inv = int(q["InvId"])
        sig_ok = q["SignatureValue"] == md5(f"{MERCHANT}:990.00:{inv}:{TEST_P1}:Shp_kind=single:"
                                            f"Shp_product=plan2027:Shp_tg=4004")
        r_live = await w.post_result(w.result_params(inv, password2=LIVE_P2))
        r_test = await w.post_result(w.result_params(inv))
        adm = [x for x in w.to(ADMIN) if x["text"].startswith("Оплата")]
        stats = w.funnel.stats_text()
        ck("IsTest", "Тестовый режим: IsTest=1, подпись тестовым Паролем №1; ResultURL с боевым №2 отклонён, "
           "с тестовым №2 принят; админу «[ТЕСТ]»; в /stats не считается",
           q.get("IsTest") == "1" and sig_ok and r_live == (400, "bad sign") and r_test == (200, f"OK{inv}")
           and len(adm) == 1 and "[ТЕСТ]" in adm[0]["text"] and "(Тестовых оплат IsTest=1 не учтено: 1)" in stats)
        ck("/stats", "В /stats видно самотест (начали, прошли, типы, конверсия «прошёл → оплатил» без тестовых "
           "оплат), нажатия типов, альбом, экран оплаты и FAQ",
           "Самотест в боте: начали 1, прошли 1 (100%), бросили 0" in stats
           and "Типы по итогам теста (людей): Разгон — 0, Туман — 1, Стекло — 0, Тишина — 0" in stats
           and "Конверсия «прошёл тест → оплатил»: 0 из 1 (0.0%)" in stats
           and "Нажали «мой тип» (людей): Разгон — 0, Туман — 0, Стекло — 0, Тишина — 0" in stats
           and "Смотрели альбом: 0; экран оплаты: 0; «Вопросы»: 0 (людей)" in stats)
        all_recs += w.session.log
    async with World(plan_root, dt(2026, 11, 29, 14)) as w:
        st, loc, _ = await w.open(pay_url(await w.to_sale(4005)))
        inv = int(parse_qs(urlparse(loc).query)["InvId"][0])
        r = await w.post_result(w.result_params(inv, password2=TEST_P2))
        ck("IsTest", "Боевой режим: без IsTest; ResultURL, подписанный тестовым Паролем №2, отклонён",
           "IsTest" not in loc and r == (400, "bad sign"))
        all_recs += w.session.log
    # заблокировал бота до выдачи → разблокировал → /start или /files
    for how in ("/start plan2027", "/files"):
        async with World(plan_root, dt(2026, 11, 29, 14)) as w:
            uid = 4006 if how == "/files" else 4007
            st, loc, _ = await w.open(pay_url(await w.to_sale(uid)))
            inv = int(parse_qs(urlparse(loc).query)["InvId"][0])
            w.session.blocked.add(uid)
            r = await w.post_result(w.result_params(inv))
            adm = [x for x in w.to(ADMIN) if "ФАЙЛ НЕ ВЫДАН" in x["text"]]
            await w.run_until(w.clock.ts + 3 * 3600)
            ck("Блокировка", "Заблокировал бота до оплаты: Robokassa получает OK, админу «ФАЙЛ НЕ ВЫДАН», "
               "бот не долбит повторами", r == (200, f"OK{inv}") and len(adm) == 1
               and w.db.get_order(inv).delivery_attempts == 1 and w.db.is_blocked(uid))
            w.session.blocked.discard(uid)
            await w.send(uid, how)
            await w.run_until(w.clock.ts + 3600)
            paid = [x for x in w.to(uid) if x["type"] == "file" and x["file"] != LEAD_NAME]
            care = w.jobs(uid, "care")
            ck("Блокировка", f"Разблокировал и написал {how} — файлы один раз, заказ выдан, напоминания поставлены",
               len(paid) == 3 and w.db.get_order(inv).delivered_at is not None and len(care) == 4
               and not w.db.is_blocked(uid), f"платных файлов: {len(paid)}, напоминаний в плане: {len(care)}")
            all_recs += w.session.log
    # нет платного файла
    async with World(plan_root, dt(2026, 11, 29, 14)) as w:
        plan = w.catalog.get("plan2027")
        real_a4 = plan.paid
        plan.paid = FileSpec(plan_root / "files" / "plan2027" / "нет_такого.pdf", real_a4.filename, real_a4.caption)
        await w.buy(4008)
        got = [x for x in w.new() if x["to"] in (4008, ADMIN)]
        mine = [x for x in got if x["to"] == 4008 and x["type"] == "text" and not x["text"].startswith("Держи")]
        files = [x for x in got if x["to"] == 4008 and x["type"] == "file" and x["file"] != LEAD_NAME]
        adm = [x for x in got if x["to"] == ADMIN]
        feed.note("Нет платного файла A4 — покупатель получает:")
        feed.bot([x for x in mine if "Оплата получена" in x["text"]])
        feed.note("…а админ:")
        feed.bot(adm)
        ck("Нет файла", "Нет основного файла (A4): покупателю только «Оплата получена…», админу "
           "«ПЛАТНОГО ФАЙЛА НЕТ»", files == [] and any("Оплата получена" in x["text"] for x in mine)
           and not any(x["text"].startswith("Спасибо!") for x in mine)
           and len(adm) == 1 and "ПЛАТНОГО ФАЙЛА НЕТ" in adm[0]["text"])
        plan.paid = real_a4
        await w.send(4008, "/files")
        got = w.new()
        ck("Нет файла", "Файл положили — /files присылает все 3", [(x["file"], x["caption"]) for x in got] == PAID_ORDER)
        all_recs += w.session.log
    async with World(plan_root, dt(2026, 11, 29, 14)) as w:
        plan = w.catalog.get("plan2027")
        plan.paid_extra[0] = FileSpec(plan_root / "files" / "plan2027" / "нет_телефона.pdf",
                                      plan.paid_extra[0].filename, plan.paid_extra[0].caption)
        await w.buy(4009)
        files = [x["file"] for x in w.to(4009) if x["type"] == "file" and x["file"] != LEAD_NAME]
        adm = [x for x in w.to(ADMIN) if x["text"].startswith("Оплата")]
        ck("Нет файла", "Нет доп. файла (телефон): покупатель получает A4 и обои, админ узнаёт, какого файла нет",
           files == [PAID_ORDER[0][0], PAID_ORDER[2][0]] and len(adm) == 1 and "нет_телефона.pdf" in adm[0]["text"],
           adm[0]["text"] if adm else "")
        all_recs += w.session.log
    # нет фото дожима и одного фото альбома — дожим уходит текстом, альбом из оставшихся
    async with World(plan_root, dt(2026, 11, 29, 14)) as w:
        plan = w.catalog.get("plan2027")
        fu1 = plan.followups[1]
        fu1.photo = FileSpec(plan_root / "files" / "plan2027" / "preview" / "нет_фото.png", "нет_фото.png")
        plan.preview_album.photos = [*plan.preview_album.photos[:3],
                                     FileSpec(plan_root / "files" / "plan2027" / "preview" / "нет.png", "нет.png")]
        await w.send(4011, "/start plan2027")
        await w.click(4011, "qs:plan2027")
        await w.click(4011, "look:plan2027")
        await w.run_until(dt(2026, 11, 30, 14, 5))
        recs = [r for r in w.to(4011) if r["type"] in ("album", "photo") or (r["type"] == "text" and
                                                                             r["text"].startswith("Самое опасное"))]
        ck("Нет файла", "Нет фото дожима — тот же дожим уходит текстом; нет одного фото альбома — альбом из остальных",
           [r["type"] for r in recs] == ["album", "text"] and recs[0]["files"] == ALBUM[:3])
        all_recs += w.session.log
    # Telegram отвечает 5xx на отправку файла
    import app.sender as sender_mod

    async def no_sleep(_s):
        return None
    # паузы между повторами только внутри app.sender (не глобальный asyncio.sleep)
    monkeypatch.setattr(sender_mod, "asyncio", SimpleNamespace(sleep=no_sleep))
    async with World(plan_root, dt(2026, 11, 29, 14)) as w:
        st, loc, _ = await w.open(pay_url(await w.to_sale(4010)))
        inv = int(parse_qs(urlparse(loc).query)["InvId"][0])
        w.session.doc_error = lambda m: TelegramServerError(method=m, message="Internal Server Error")
        await w.post_result(w.result_params(inv))
        await w.run_until(w.clock.ts + 30 * 60, step_min=1)
        thanks = [x for x in w.to(4010) if x["type"] == "text" and x["text"].startswith("Спасибо")]
        adm = [x for x in w.to(ADMIN) if "ФАЙЛ НЕ ВЫДАН" in x["text"]]
        ck("Сбои Telegram", "Telegram 5xx на отправке файла: нет потока «Спасибо» каждые 20 с, админ предупреждён, "
           "попыток не больше 5", len(thanks) <= 5 and len(adm) == 1 and w.db.get_order(inv).delivery_attempts <= 5,
           f"«Спасибо» за 30 минут: {len(thanks)}, попыток: {w.db.get_order(inv).delivery_attempts}")
        w.session.doc_error = None
        await w.send(4010, "/files")
        paid = [x for x in w.to(4010) if x["type"] == "file" and x["file"] != LEAD_NAME]
        ck("Сбои Telegram", "Telegram ожил — /files выдаёт заказ (3 файла)", len(paid) == 3
           and w.db.get_order(inv).delivered_at is not None)
        all_recs += w.session.log

    # ================================================================ 16. один бот — три продукта
    feed.h("16. Один бот — три продукта: курс по своей ссылке, «скоро будет», кодовые слова, обе ссылки у одного человека")
    for rel in ("files/mama/lead_pervyj_shag_10_minut.pdf", "files/mama/paid_kurs_5_vecherov.pdf"):
        p = plan_root / "files" / rel.split("files/", 1)[1]
        p.parent.mkdir(parents=True, exist_ok=True)
        if not p.exists():
            p.write_bytes(b"%PDF-1.4 stub")   # заглушка курса: проверяем путь, не содержимое
    course_price = rub(1490)
    async with World(plan_root, dt(2026, 11, 29, 18, 0)) as wm:
        M1, M2, M3, M4, M5 = 6001, 6002, 6003, 6004, 6005
        feed.act(wm.clock(), "Человек", "переходит по ссылке курса `?start=mama`")
        await wm.send(M1, "/start mama")
        got = wm.new()
        feed.bot(got)
        ck("Три продукта", "/start mama — путь курса: своё приветствие и «Получить файл», без самотеста и кнопок типов",
           len(got) == 1 and got[0]["text"].startswith("Привет! Держи обещанный файл «Первый шаг за 10 минут».")
           and callbacks(got[0]) == ["get:mama"] and wm.db.get_quiz(M1, "mama") is None)
        feed.act(wm.clock(), "Человек", "нажимает «Получить файл»")
        await wm.click(M1, "get:mama")
        got = wm.new()
        feed.bot(got)
        jobs = [t for _, t, _ in wm.jobs(M1, "followup")]
        ck("Три продукта", "Курс: лид-магнит «Первый шаг за 10 минут.pdf» с «Полная версия — 1 490 ₽», 3 дожима курса "
           "(30 мин, 24 ч, 3-й день 13:00)",
           len(got) == 1 and got[0]["file"] == "Первый шаг за 10 минут.pdf"
           and btn_texts(got[0]) == [f"Полная версия — {course_price}"] and callbacks(got[0]) == ["buy:mama"]
           and jobs == ["29.11 18:30", "30.11 18:00", "02.12 13:00"], str(jobs))
        await wm.run_until(dt(2026, 11, 29, 18, 31))
        got = [r for r in wm.new() if r["to"] == M1]
        feed.bot(got)
        ck("Три продукта", "Дожим курса через 30 минут — свой текст и [Оплатить — 1 490 ₽] / [Не напоминать], без теста "
           "и типов", len(got) == 1 and got[0]["text"].startswith("Получилось пройти тест из «Первого шага»?")
           and btn_texts(got[0]) == [f"Оплатить — {course_price}", "Не напоминать"]
           and not any(c.startswith(("q", "type:", "look:")) for c in callbacks(got[0])))
        feed.act(wm.clock(), "Человек", "переходит по ссылке `?start=slogi`")
        await wm.send(M2, "/start slogi")
        got = wm.new()
        feed.bot(got)
        ck("Три продукта", "/start slogi — «Скоро будет!», без файла, кнопок и дожимов",
           len(got) == 1 and got[0]["text"] == "Скоро будет! «Слоги без слёз» мы как раз доделываем — загляни сюда "
                                             "чуть позже." and got[0]["kb"] == [] and wm.jobs(M2, "followup") == [])
        await wm.send(M3, "СТАРТ")
        g3 = wm.new()
        await wm.send(M4, "антислив")
        g4 = wm.new()
        feed.note("Кодовые слова вручную: `СТАРТ` → приветствие курса с «Получить файл»; `антислив` → приветствие "
                  "самотеста с «Начать тест».")
        ck("Три продукта", "Кодовые слова вручную: СТАРТ → воронка курса, АНТИСЛИВ → самотест планера",
           len(g3) == 1 and callbacks(g3[0]) == ["get:mama"] and len(g4) == 1 and g4[0]["text"].startswith(INTRO)
           and callbacks(g4[0]) == ["qs:plan2027"])
        # один человек по обеим ссылкам
        vals = answers_for(3, 5, 1, 2)                     # 4-й ответ будет «да» словом
        await wm.send(M5, "/start plan2027")
        await wm.click(M5, "qs:plan2027")
        await wm.quiz(M5, vals[:3])
        await wm.send(M5, "/start mama")
        await wm.click(M5, "get:mama")
        got = wm.new()
        mama_ok = [r for r in got if r["type"] == "file" and r["file"] == "Первый шаг за 10 минут.pdf"]
        await wm.send(M5, "да")
        after_yes = wm.db.get_quiz(M5, "plan2027")
        yes_msgs = [r for r in wm.new() if r["to"] == M5]
        await wm.run_until(wm.clock.ts + 31 * 60)
        fu = [r for r in wm.new() if r["to"] == M5]
        feed.note("Человек начал самотест планера (3 ответа), потом перешёл по ссылке курса и взял его файл, потом написал "
                  "«да». Через 30 минут ему пришли два дожима — каждый своего продукта:")
        feed.bot(fu)
        ck("Три продукта", "Тест планера не мешает курсу: файл курса пришёл, «да» засчитано в тест планера, через "
           "30 минут — дожим планера «вопрос 5 из 12» и дожим курса со своими кнопками",
           len(mama_ok) == 1 and after_yes["answers"] == "".join(map(str, vals[:4]))
           and len(yes_msgs) == 1 and yes_msgs[0]["text"].startswith("<b>Вопрос 5 из 12</b>")
           and sorted(r["text"].split("\n")[0][:25] for r in fu) == sorted(
               ["Ты остановился на вопросе", "Получилось пройти тест из"])
           and wm.db.get_quiz(M5, "mama") is None)
        await wm.quiz(M5, vals, start=4)
        got = [r for r in wm.new() if r["to"] == M5]
        ck("Три продукта", "Тест планера доходит до конца как обычно: диагноз, PDF самотеста, продажа планера",
           [r["type"] for r in got[-3:]] == ["edit", "file", "text"] and got[-2]["file"] == LEAD_NAME
           and wm.db.get_quiz(M5, "plan2027")["result"] == "tuman")
        other_recs += wm.session.log

    # ================================================================ лимиты Telegram на реальных текстах и файлах
    user_recs = [r for r in all_recs if r["to"] != ADMIN]
    lim_recs = all_recs + other_recs
    texts = [r for r in lim_recs if r["type"] in ("text", "edit")]   # и правки сообщения (вопросы теста, диагноз)
    captions = [c or "" for r in lim_recs if r["type"] in ("file", "photo") for c in [r.get("caption")]]
    captions += [c or "" for r in lim_recs if r["type"] == "album" for c in r["captions"]]
    html_err = {}
    for t in [r["text"] for r in texts] + captions:
        for e in tg_html_errors(t):
            html_err.setdefault(e, visible(t)[:60])
    ck("Лимиты Telegram", "Все сообщения ≤ 4096 символов (после разметки, UTF-16)",
       max(utf16_len(visible(r["text"])) for r in texts) <= TG_MAX_TEXT,
       f"самое длинное: {max(utf16_len(visible(r['text'])) for r in texts)}")
    ck("Лимиты Telegram", "Все подписи к файлам, фото и альбомам ≤ 1024 символов",
       max(utf16_len(visible(c)) for c in captions) <= TG_MAX_CAPTION,
       f"самая длинная: {max(utf16_len(visible(c)) for c in captions)}")
    albums = [r for r in all_recs if r["type"] == "album"]
    ck("Лимиты Telegram", "Альбом: от 2 до 10 фото, у альбома нет кнопок",
       albums and all(2 <= len(r["files"]) <= 10 and r["kb"] == [] for r in albums))
    cbs = {c for r in lim_recs for c in callbacks(r)}
    ck("Лимиты Telegram", "callback_data всех кнопок ≤ 64 байт",
       max(len(c.encode()) for c in cbs) <= TG_MAX_CALLBACK, ", ".join(sorted(cbs)))
    urls = {u for r in lim_recs for row in r["kb"] for _, u, _ in row if u}
    ck("Лимиты Telegram", "Кнопки-ссылки — только https", all(u.startswith("https://") for u in urls))
    ck("Лимиты Telegram", "Разметка: только теги Telegram, & < > экранированы, теги закрыты, у ссылок есть href",
       not html_err, "; ".join(f"{e} («{s}»)" for e, s in html_err.items()))
    ck("Лимиты Telegram", "Все сообщения, правки, подписи и фото альбома уходят с parse_mode=HTML",
       all(r["parse_mode"] == "HTML" for r in lim_recs))
    ck("Лимиты Telegram", "Под вопросом теста кнопки в одну строку (3 ответа), у правок нет кнопок-ссылок вместо ответов",
       all(len(r["kb"]) == 1 and len(r["kb"][0]) == 3 for r in lim_recs
           if r["type"] in ("text", "edit") and r["text"].startswith("<b>Вопрос ")))
    sizes = {p.name: p.stat().st_size for p in plan_files.values()}
    prev = {p.name: p for p in (plan_root / "files" / "plan2027" / "preview").glob("*.png")}
    ck("Файлы", "Каждый файл ≤ 50 МБ, каждое фото превью ≤ 10 МБ и PNG",
       max(sizes.values()) <= TG_MAX_FILE and all(p.stat().st_size <= 10 * 1024 * 1024
                                                  and p.read_bytes()[:8].startswith(b"\x89PNG") for p in prev.values()),
       ", ".join(f"{k}: {v / 1024 / 1024:.2f} МБ" for k, v in sizes.items())
       + "; превью: " + ", ".join(f"{k}: {p.stat().st_size / 1024:.0f} КБ" for k, p in sorted(prev.items())))
    names = [LEAD_NAME] + [n for n, _ in PAID_ORDER]
    ck("Файлы", "Имена у покупателя — с кириллицей, без запрещённых символов, ≤ 255 байт, с верным расширением",
       all(re.search("[А-Яа-яЁё]", n) and not re.search(r'[\\/:*?"<>|]', n) and len(n.encode()) <= 255 for n in names)
       and all(n.endswith(".pdf") for n in names[:3]) and names[3].endswith(".png"))
    magic = {p.name: p.read_bytes()[:8] for p in plan_files.values()}
    ck("Файлы", "Содержимое совпадает с расширением (PDF начинается с %PDF, PNG — с сигнатуры PNG)",
       all(v.startswith(b"%PDF") for k, v in magic.items() if k.endswith(".pdf"))
       and magic["paid_wallpaper_2027.png"].startswith(b"\x89PNG"))
    # как aiogram кладёт кириллическое имя и альбом в multipart (запрос не отправляется)
    hdr_ok = []
    plan = load_catalog(ROOT / "products.yaml", plan_root).get("plan2027")  # свежий каталог, без подмен выше
    aio = AiohttpSession()
    bot = Bot("123456:TEST-TOKEN", session=aio, default=DefaultBotProperties(parse_mode=ParseMode.HTML))

    async def form_bytes(method) -> bytes:
        buf = bytearray()

        class _W:
            async def write(self, d):
                buf.extend(d)
        await aio.build_form_data(bot, method)().write(_W())
        return bytes(buf)
    for spec in [plan.lead_magnet, plan.paid, *plan.paid_extra]:
        raw = await form_bytes(SendDocument(chat_id=1, document=FSInputFile(spec.path, filename=spec.filename),
                                            caption=spec.caption))
        # aiogram кладёт файл отдельной частью (document=attach://<id>), имя — в filename="…" как есть, UTF-8
        hdr_ok.append(f'; filename="{spec.filename}"'.encode() in raw and b"%D0" not in raw[:4096])
    from aiogram.types import InputMediaPhoto
    raw = await form_bytes(SendMediaGroup(chat_id=1, media=[
        InputMediaPhoto(media=FSInputFile(x.path, filename=x.filename), caption=plan.preview_album.caption if i == 0 else None)
        for i, x in enumerate(plan.preview_album.photos)]))
    media_json = raw[raw.find(b'name="media"'):].split(b"\r\n\r\n", 1)[1].split(b"\r\n--", 1)[0].decode()
    await aio.close()
    ck("Файлы", "aiogram кладёт кириллическое имя в multipart как есть, в UTF-8 (без %D0%… — Telegram покажет "
       "его правильно)", all(hdr_ok))
    ck("Альбом (K2)", "Настоящий запрос sendMediaGroup: 4 фото attach://, подпись у первого, parse_mode HTML у каждого",
       media_json.count('"type": "photo"') == 4 and media_json.count("attach://") == 4
       and media_json.count('"caption"') == 1 and media_json.count('"parse_mode": "HTML"') == 4)
    # тексты: «ты», ни курса, ни заглушек, ни {переменных}, ни СБП, ни «гарантируем результат»
    seen_texts = [visible(shown(r)) for r in user_recs] + pages
    leftovers = sorted({m for t in seen_texts for m in re.findall(r"\{[^}]*\}", t)})
    ck("Тексты", "Ни в одном сообщении покупателю нет неподставленных {переменных}", not leftovers, str(leftovers))
    bad_words = sorted({w for t in seen_texts for w in re.findall(
        r"\b(курс\w*|пакет\w*|бандл\w*|комплект\w*|ЗАГЛУШКА|ЧЕРНОВИК)\b", t, re.I)})
    ck("Тексты", "Покупателю планера нигде не встречаются курс, пакет, заглушки и черновики", not bad_words, str(bad_words))
    vy = sorted({w for t in seen_texts for w in re.findall(r"(?<![А-Яа-яЁё])(вы|вас|вам|ваш\w*|вами)(?![А-Яа-яЁё])", t, re.I)})
    ck("Тексты", "Везде «ты»: нет «вы/вас/ваш» в сообщениях и на страницах оплаты", not vy, str(vy))
    promise = sorted({m for t in seen_texts for m in re.findall(
        r"гарантируем результат|гарантир\w* доход|заработ\w*|СБП|осталось \d+|только сегодня|успей", t, re.I)})
    ck("Тексты", "Нет «гарантируем результат», обещаний дохода, СБП, таймеров и «осталось N мест»", not promise, str(promise))
    dates = sorted({m for t in seen_texts for m in re.findall(r"чаще всего", t)})
    ck("Тексты", "Нет недоказанного «в дни, когда чаще всего бросают» — в текстах «в дни риска», как в самотесте",
       not dates, str(dates))

    # ---------------------------------------------------------------- запись ленты
    lines = ["## Полная лента проверки (сгенерирована тестом tests/test_e2e_plan2027.py)", ""]
    lines += ["*Так видит бота человек. Файлы — копии из planner_2027/dist во временной папке: "
              + ", ".join(f"{k} ({v / 1024:.0f} КБ)" for k, v in sizes.items())
              + "; фото альбома и дожима — `files/plan2027/preview/` (ссылки ниже открывают картинку). "
              "Кнопки показаны строками, как в Telegram; «→ ссылка на оплату» — кнопка-ссылка на страницу оплаты.*", ""]
    lines += feed.ordered()
    lines += ["", "## Таблица проверок (сгенерирована тем же тестом)", "", "| Раздел | Проверка | Итог | Подробности |",
              "|---|---|---|---|"]
    for area, name, ok, detail in feed.checks:
        for a, b in feed.hide:
            detail = detail.replace(a, b)
        detail = detail.replace("|", "/").replace("\n", " ")
        lines.append(f"| {area} | {name} | {'✅' if ok else '❌'} | {detail} |")
    out = os.environ.get("E2E_FEED")
    if out:
        Path(out).write_text("\n".join(lines) + "\n", encoding="utf-8")
    out = os.environ.get("E2E_LENTA")   # лента для владельца: от /start до оплаты, включая ничью и брошенный тест
    if out:
        Path(out).write_text("\n".join(lenta.ordered()).strip() + "\n", encoding="utf-8")
    failed = [f"{a}: {n} ({d})" for a, n, ok, d in feed.checks if not ok]
    assert not failed, "\n".join(failed)


# ---------------------------------------------------------------- переменные в текстах products.yaml


def test_plan_texts_have_only_known_variables():
    """Каждая {переменная} в текстах, которые видит покупатель планера, должна подставляться кодом."""
    cat = load_catalog(ROOT / "products.yaml", ROOT)
    plan = cat.get("plan2027")
    base = {"bot_name", "offer_url", "privacy_url", "support"}
    allowed_common = {
        "start_no_link": set(), "help": base, "legal_notice": base, "consent_text": base, "btn_consent": set(),
        "btn_more": {"short", "price"}, "btn_single_alone": {"short", "price"}, "btn_stop": set(),
        "followup_sale_note": {"title", "short", "price", "sale_until"}, "care_stopped": {"title"},
        "pay_screen": {"title", "price"}, "already_owned": {"title"}, "sale_closed": {"title"},
        "file_missing": set(), "file_missing_paid": {"title"}, "no_purchases": set(), "reminders_stopped": set(),
        "thanks": set(), "btn_look": set(), "btn_faq": set(),
        "quiz_consent_text": base, "btn_quiz_start": set(), "btn_quiz_continue": set(), "quiz_toast_stale": set(),
        "quiz_toast_here": set(), "quiz_toast_done": {"type"},
    }
    fields = lambda t: {f for _, f, _, _ in string.Formatter().parse(t) if f}  # noqa: E731
    problems = []
    for name, allowed in allowed_common.items():
        extra = fields(cat.common.get(name, "")) - allowed - base
        if extra:
            problems.append(f"bot.texts.{name}: {extra}")
    prod_allowed = base | {"title", "short", "price", "care_when"}
    for name, text in plan.texts.items():
        if fields(text) - prod_allowed:
            problems.append(f"plan2027.texts.{name}: {fields(text) - prod_allowed}")
    for i, fu in enumerate(plan.followups):
        if fields(fu.text) - {"title", "short", "price", "sale_until", "care_when"}:
            problems.append(f"plan2027.followups[{i}]: {fields(fu.text)}")
        for state, text in (fu.by_quiz or {}).items():
            if fields(text) - {"title", "short", "price", "sale_until", "care_when", "n", "total"}:
                problems.append(f"plan2027.followups[{i}].by_quiz.{state}: {fields(text)}")
    quiz_allowed = {"question": {"n", "total"}, "result_head": {"type"}, "low_note": {"type"},
                    "tie_question": {"count", "types", "score", "max", "scores"}, "tie_two_note": {"type", "other"},
                    "pdf_caption": set()}
    for name, text in plan.quiz.texts.items():
        if name not in quiz_allowed or fields(text) - quiz_allowed[name] - prod_allowed:
            problems.append(f"plan2027.quiz.texts.{name}: {fields(text)}")
    for it in plan.quiz.stack:
        if fields(it.text) - prod_allowed:
            problems.append(f"plan2027.quiz.offer_stack: {fields(it.text)}")
    for i, c in enumerate(plan.care):
        if fields(c.text) - {"title", "short"}:
            problems.append(f"plan2027.after_purchase[{i}]: {fields(c.text)}")
    assert not problems, problems
