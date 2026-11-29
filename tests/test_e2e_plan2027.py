"""Сквозной сценарий «Анти-слив планер 2027» на НАСТОЯЩЕМ products.yaml и настоящих файлах из
/home/claude/projects/planner_2027/dist (копия во временной папке, не в files/ проекта).

Слой Telegram — настоящий: роутер aiogram (build_router), TelegramMessenger, Bot с parse_mode=HTML.
Запросы к Telegram уходят в поддельную сессию (без сети) — она записывает, что ровно получил человек.
Robokassa — локальный aiohttp-сервер бота (TestServer); подписи считаются здесь независимо от app/robokassa.py.

Большой тест test_e2e_plan2027_feed собирает ленту переписки и таблицу проверок. Чтобы сохранить их в файл:
    E2E_FEED=/tmp/e2e_feed.md .venv/bin/python -m pytest -q tests/test_e2e_plan2027.py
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
from aiogram.exceptions import TelegramForbiddenError, TelegramServerError
from aiogram.methods import AnswerCallbackQuery, SendDocument, SendMessage
from aiogram.types import CallbackQuery, Chat, Document, FSInputFile, Message, Update, User
from aiohttp.test_utils import TestClient, TestServer

from app.bot_handlers import build_router
from app.config import FileSpec, Settings, load_catalog
from app.db import DB
from app.funnel import Funnel
from app.sender import TelegramMessenger
from app.web import build_app
from conftest import MSK, ROOT, Clock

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
TG_MAX_TEXT, TG_MAX_CAPTION, TG_MAX_CALLBACK, TG_MAX_FILE = 4096, 1024, 64, 50 * 1024 * 1024
TITLE = "Анти-слив планер 2027"
PRICE = "990\u00a0₽"  # rub() ставит неразрывный пробел перед ₽
PAID_ORDER = [  # (имя файла у покупателя, подпись) — в этом порядке
    ("Анти-слив планер 2027 — A4, печать и планшет.pdf", "Для печати на A4 и для планшета (GoodNotes, Notability)."),
    ("Анти-слив планер 2027 — для телефона.pdf", "Для телефона."),
    ("Анти-слив 2027 — обои на телефон.png", "Бонус: обои на телефон с опасными датами 2027."),
]
LEAD_NAME = "Анти-слив 2027 — бесплатный самотест.pdf"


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

    async def make_request(self, bot, method, timeout=None):
        if isinstance(method, AnswerCallbackQuery):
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
        if isinstance(method, SendMessage):
            rec.update(type="text", text=method.text)
            self.log.append(rec)
            return Message(message_id=len(self.log), date=datetime.now(), chat=chat, text=method.text)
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

    async def stream_content(self, *a, **kw):  # pragma: no cover
        yield b""

    async def close(self) -> None:
        pass


NAMES = {}


class World:
    """Бот целиком: настоящий каталог и тексты, aiogram-роутер, HTTP-сервер, база в памяти, свои часы."""

    def __init__(self, root: Path, start: datetime, *, is_test: bool = False) -> None:
        self.catalog = load_catalog(ROOT / "products.yaml", root)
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

    async def click(self, uid: int, data: str) -> None:
        self._uid += 1
        upd = Update(update_id=self._uid, callback_query=CallbackQuery(
            id=f"cb{self._uid}", from_user=self._user(uid), chat_instance="ci", data=data,
            message=Message(message_id=1, date=datetime.now(), chat=Chat(id=uid, type="private"), text="x")))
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

    # --- покупка целиком (ссылка → согласие → «Полная версия» → «Оплатить» → ResultURL)
    async def buy(self, uid: int) -> int:
        await self.send(uid, "/start plan2027")
        await self.click(uid, "get:plan2027")
        await self.click(uid, "buy:plan2027")
        url = pay_url(self.to(uid)[-1])
        status, loc, _ = await self.open(url)
        assert status == 302, loc
        inv = int(parse_qs(urlparse(loc).query)["InvId"][0])
        assert await self.post_result(self.result_params(inv)) == (200, f"OK{inv}")
        return inv

    def jobs(self, uid: int, kind: str) -> list[tuple[int, str, str]]:
        return [(r["step"], hm(r["due_at"]), r["status"]) for r in self.db.q(
            "SELECT * FROM scheduled WHERE tg_id=? AND kind=? ORDER BY due_at, id", (uid, kind))]


def pay_url(rec: dict) -> str:
    urls = [u for row in rec["kb"] for _, u, _ in row if u]
    assert urls, rec
    return urls[0]


def callbacks(rec: dict) -> list[str]:
    return [c for row in rec["kb"] for _, _, c in row if c]


def btn_texts(rec: dict) -> list[str]:
    return [t for row in rec["kb"] for t, _, _ in row]


# ---------------------------------------------------------------- проверка HTML и лимитов Telegram

# https://core.telegram.org/bots/api#html-style
TG_TAGS = {"b", "strong", "i", "em", "u", "ins", "s", "strike", "del", "span", "tg-spoiler", "a",
           "tg-emoji", "code", "pre", "blockquote"}


def tg_html_errors(text: str) -> list[str]:
    errs: list[str] = []
    for m in re.finditer(r"&", text):
        if not re.match(r"&(lt|gt|amp|quot|#\d+|#x[0-9a-fA-F]+);", text[m.start():]):
            errs.append(f"неэкранированный & в «…{text[max(0, m.start() - 10):m.start() + 10]}…»")
    stack: list[str] = []
    rest = []
    pos = 0
    for m in re.finditer(r"<[^<>]*>", text):
        rest.append(text[pos:m.start()])
        pos = m.end()
        mm = re.fullmatch(r'<(/?)([a-z-]+)((?:\s+[a-z-]+="[^"]*")*)\s*>', m.group(0))
        if not mm:
            errs.append(f"непонятный тег {m.group(0)!r}")
            continue
        closing, name, attrs = mm.groups()
        if name not in TG_TAGS:
            errs.append(f"тег <{name}> Telegram не поддерживает")
        if closing:
            if not stack or stack[-1] != name:
                errs.append(f"незакрытый/лишний </{name}>")
            else:
                stack.pop()
        else:
            if name == "a":
                href = re.search(r'href="([^"]*)"', attrs or "")
                if not href or not re.match(r"https?://\S+$", href.group(1)):
                    errs.append(f"ссылка без нормального href: {m.group(0)!r}")
            stack.append(name)
    rest.append(text[pos:])
    if stack:
        errs.append(f"незакрытые теги: {stack}")
    plain = "".join(rest)
    if "<" in plain or ">" in plain:
        errs.append("неэкранированный < или > в тексте")
    return errs


def visible(text: str) -> str:
    return html.unescape(re.sub(r"<[^<>]*>", "", text or ""))


def utf16_len(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2


# ---------------------------------------------------------------- лента переписки (Markdown)


def to_md(text: str) -> str:
    t = re.sub(r'<a href="([^"]*)">(.*?)</a>', r"[\2](\1)", text or "", flags=re.S)
    t = re.sub(r"</?(b|strong)>", "**", t)
    t = re.sub(r"</?(i|em)>", "*", t)
    return html.unescape(t)


def quote(lines: list[str]) -> list[str]:
    return [("> " + ln) if ln.strip() else ">" for ln in lines]


class Feed:
    """Лента по разделам: сценарии идут в своём порядке времени, а в отчёт разделы выводятся по номеру."""

    def __init__(self) -> None:
        self.sections: dict[str, list[str]] = {}
        self.lines: list[str] = []
        self.checks: list[tuple[str, str, bool, str]] = []
        self.hide: list[tuple[str, str]] = []   # (что заменить, на что) — временные пути

    def h(self, title: str) -> None:
        num = title.split(".", 1)[0]
        key = f"{int(''.join(ch for ch in num if ch.isdigit())):02d}{''.join(ch for ch in num if not ch.isdigit())}"
        self.lines = self.sections.setdefault(key, [])
        self.lines += ["", f"### {title}", ""]

    def ordered(self) -> list[str]:
        out: list[str] = []
        for key in sorted(self.sections):
            out += self.sections[key]
        for a, b in self.hide:
            out = [ln.replace(a, b) for ln in out]
        return out

    def note(self, text: str) -> None:
        self.lines += [f"*{text}*", ""]

    def raw(self, *lines: str) -> None:
        self.lines += list(lines)

    def act(self, ts: float, who: str, text: str) -> None:
        self.lines += [f"**{hm(ts)} · {who}:** {text}", ""]

    def bot(self, recs: list[dict], uid_names: dict[int, str] | None = None) -> None:
        for r in recs:
            who = "Бот → админу (уведомление)" if r["to"] == ADMIN else "Бот"
            if uid_names and r["to"] in uid_names and r["to"] != ADMIN:
                who = f"Бот → {uid_names[r['to']]}"
            body: list[str] = []
            if r["type"] == "text":
                body += to_md(r["text"]).strip().split("\n")   # Telegram обрезает пробелы по краям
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


async def test_e2e_plan2027_feed(plan_root, monkeypatch):
    feed = Feed()
    feed.hide.append((str(plan_root), "<папка бота>"))
    ck = feed.check
    all_recs: list[dict] = []
    pages: list[str] = []   # тексты веб-страниц, которые видит человек
    plan_files = {name: plan_root / "files" / "plan2027" / name for name in COPY.values()}

    # ================================================================ 1. вход по ссылке → согласие → лид-магнит
    async with World(plan_root, dt(2026, 11, 29, 14, 0)) as w1:
        plan = w1.catalog.get("plan2027")
        ck("Конфиг", "Пути файлов планера указывают на временную копию, все 4 файла на месте",
           all(s.exists and str(s.path).startswith(str(plan_root)) for s in [plan.lead_magnet, plan.paid, *plan.paid_extra]),
           ", ".join(s.path.name for s in [plan.lead_magnet, plan.paid, *plan.paid_extra]))
        ck("Конфиг", "Платных файлов три: A4, телефон, обои — в этом порядке",
           [plan.paid.filename] + [x.filename for x in plan.paid_extra] == [n for n, _ in PAID_ORDER])
        ck("Конфиг", "Допродажи выключены (bundle и upsell не заданы)", plan.bundle is None and plan.upsell is None)
        ck("Конфиг", "Продажи до 28.02.2027, отсчёт напоминаний от 11.01.2027",
           str(plan.sale_until) == "2027-02-28" and str(plan.care_start) == "2027-01-11")
        ck("Конфиг", "Тихие часы 21–10 и не чаще раза в 3 дня (bot.care)",
           w1.catalog.care_quiet_hours == (21, 10) and w1.catalog.care_min_gap_hours == 72)
        ck("Конфиг", "Вход только по ссылке (start_mode: link)", w1.catalog.start_mode == "link")

        feed.h("1. Вход по ссылке → согласие → бесплатный самотест (29.11.2026)")
        feed.act(w1.clock(), "Человек", "нажимает ссылку `t.me/prostye_shagi_bot?start=plan2027` и «Старт» "
                 "(боту приходит `/start plan2027`)")
        await w1.send(A, "/start plan2027")
        got = w1.new()
        feed.bot(got)
        ck("Вход", "По ссылке — одно сообщение с согласием и кнопкой «Получить файл», файла до согласия нет",
           len(got) == 1 and got[0]["type"] == "text" and btn_texts(got[0]) == ["Получить файл"]
           and callbacks(got[0]) == ["get:plan2027"])
        ck("Вход", "До согласия дожимы не ставятся", w1.jobs(A, "followup") == [])

        feed.act(w1.clock(), "Человек", "нажимает «Получить файл»")
        await w1.click(A, "get:plan2027")
        got = w1.new()
        feed.bot(got)
        ck("Лид-магнит", "После согласия — ровно один файл: самотест с подписью и кнопкой «Полная версия — 990 ₽»",
           len(got) == 1 and got[0]["type"] == "file" and got[0]["file"] == LEAD_NAME
           and got[0]["path"] == plan_files["lead_planer_2027.pdf"]
           and btn_texts(got[0]) == [f"Полная версия — {PRICE}"] and callbacks(got[0]) == ["buy:plan2027"],
           f"{got[0]['file']} · {got[0]['size']} байт")
        jobs = [(s, t) for s, t, _ in w1.jobs(A, "followup")]
        feed.note("Бот поставил дожимы: " + "; ".join(f"№{s + 1} — {t}" for s, t in jobs))
        ck("Дожимы", "Расписание: 30 мин / 24 ч / 3-й день 19:30 / 11.01 19:30 / 26.02 19:30",
           jobs == [(0, "29.11 14:30"), (1, "30.11 14:00"), (2, "02.12 19:30"), (3, "11.01 19:30"), (4, "26.02 19:30")],
           str(jobs))

        # ================================================================ 2. дожимы
        feed.h("2. Дожимы человеку, который не купил (29.11.2026 → 26.02.2027)")
        await w1.run_until(dt(2027, 2, 27, 12))
        got = w1.new()
        fu = [r for r in got if r["to"] == A]
        feed.bot(fu)
        ck("Дожимы", "Пришло ровно 5 дожимов в нужное время",
           [hm(r["ts"]) for r in fu] == ["29.11 14:30", "30.11 14:00", "02.12 19:30", "11.01 19:30", "26.02 19:30"],
           ", ".join(hm(r["ts"]) for r in fu))
        ck("Дожимы", "Под каждым дожимом «Оплатить — 990 ₽» (ссылка) и «Не напоминать»",
           all(btn_texts(r) == [f"Оплатить — {PRICE}", "Не напоминать"] and callbacks(r) == ["stop:plan2027"] for r in fu))
        ck("Дожимы", "В последнем дожиме дата конца продаж подставлена: «в воскресенье, 28.02»",
           bool(fu) and "в воскресенье, 28.02, в 23:59" in fu[-1]["text"])
        ck("Дожимы", "Ни одного дожима в тихие часы 21:00–10:00",
           all(10 <= datetime.fromtimestamp(r["ts"], MSK).hour < 21 for r in fu))

        # ================================================================ 8а. после 28.02 — тот, кто не купил
        feed.h("7. После 28.02: 28.02 в 23:50 ещё можно купить, 01.03 — уже нет")
        await w1.run_until(dt(2027, 2, 28, 23, 50))
        old_url = pay_url(fu[-1])
        st, loc, _ = await w1.open(old_url)
        feed.act(w1.clock(), "Человек", f"открывает кнопку «Оплатить» из дожима → {st} → "
                 f"{'страница оплаты Robokassa' if st == 302 else loc}")
        ck("Конец продаж", "28.02 в 23:50 ссылка оплаты ещё работает", st == 302)
        await w1.run_until(dt(2027, 3, 1, 0, 10))
        st, h1, p = await w1.open(old_url)
        pages.append(f"{h1}. {p}")
        feed.act(w1.clock(), "Человек", f"ту же кнопку 01.03 в 00:10 → страница бота: «{h1}» — {p}")
        ck("Конец продаж", "01.03 в 00:10 та же ссылка — страница «Продажи закрыты», заказ не создаётся",
           st == 200 and h1 == "Продажи закрыты"
           and w1.db.one("SELECT COUNT(*) c FROM orders WHERE created_at>=?", (dt(2027, 3, 1, 0, 0).timestamp(),))["c"] == 0)
        await w1.run_until(dt(2027, 3, 1, 10, 0))
        feed.act(w1.clock(), "Человек", "нажимает старую кнопку «Полная версия — 990 ₽» под самотестом")
        await w1.click(A, "buy:plan2027")
        got = w1.new()
        feed.bot(got)
        ck("Конец продаж", "Старая кнопка «Полная версия» → «Продажи … закрыты», без кнопок оплаты",
           len(got) == 1 and got[0]["text"] == f"Продажи «{TITLE}» сейчас закрыты." and got[0]["kb"] == [])
        NAMES[F] = "Ира"
        feed.act(w1.clock(), "Новый человек", "переходит по ссылке `?start=plan2027` 01.03")
        await w1.send(F, "/start plan2027")
        got = w1.new()
        feed.bot(got)
        ck("Конец продаж", "Новый человек после 28.02 — одно сообщение «Продажи закрыты», без файла и дожимов",
           len(got) == 1 and got[0]["type"] == "text" and "закрыты" in got[0]["text"]
           and w1.jobs(F, "followup") == [])
        w1.clock.advance(minutes=1)
        feed.act(w1.clock(), "Новый человек", "пишет `АНТИСЛИВ`")
        await w1.send(F, "АНТИСЛИВ")
        got = w1.new()
        feed.bot(got)
        ck("Конец продаж", "Кодовое слово после 28.02 — то же «Продажи закрыты»",
           len(got) == 1 and "закрыты" in got[0]["text"])
        all_recs += w1.session.log

    # ---------------------------------------------------------------- 2б. тихие часы, «Не напоминать», поздние лиды
    feed.h("2б. Тихие часы, «Не напоминать» под дожимом, поздние лиды")
    async with World(plan_root, dt(2026, 11, 29, 20, 45)) as wq:
        await wq.send(2101, "/start plan2027")
        await wq.click(2101, "get:plan2027")
        jobs = [(s, t) for s, t, _ in wq.jobs(2101, "followup")]
        feed.note(f"Самотест взят 29.11 в 20:45 → дожимы: " + "; ".join(f"№{s + 1} — {t}" for s, t in jobs[:3])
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
        all_recs += wq.session.log

    async with World(plan_root, dt(2027, 1, 7, 12, 0)) as wj:
        await wj.send(2102, "/start plan2027")
        await wj.click(2102, "get:plan2027")
        jobs = [t for _, t, _ in wj.jobs(2102, "followup")]
        feed.note("Самотест взят 07.01 → дожимы: " + ", ".join(jobs) + " (11.01 не ставится — меньше 5 дней после "
                  "самотеста; 26.02 — ставится)")
        ck("Дожимы", "Лид 07.01: дожима 11.01 нет (min_days_after_lead=5), 26.02 есть",
           jobs == ["07.01 12:30", "08.01 12:00", "10.01 19:30", "26.02 19:30"], str(jobs))
    async with World(plan_root, dt(2027, 2, 22, 12, 0)) as wl:
        await wl.send(2103, "/start plan2027")
        await wl.click(2103, "get:plan2027")
        jobs = [t for _, t, _ in wl.jobs(2103, "followup")]
        wl.new()
        await wl.run_until(dt(2027, 3, 2))
        got = [r for r in wl.new() if r["to"] == 2103]
        feed.note("Самотест взят 22.02 → дожимы: " + ", ".join(jobs) + " (26.02 не ставится; в каждый дожим "
                  "сама добавляется строка о дедлайне). Третий дожим выглядит так:")
        feed.bot(got[-1:])
        ck("Дожимы", "Лид 22.02: 3 дожима, без 26.02; в каждом строка «Продажи … открыты до 28.02 включительно»",
           jobs == ["22.02 12:30", "23.02 12:00", "25.02 19:30"] and len(got) == 3
           and all(r["text"].endswith(f"Продажи «{TITLE}» открыты до 28.02 включительно.") for r in got), str(jobs))
        all_recs += wl.session.log

    # ================================================================ 3–7. покупка 29.11
    NAMES[B] = "Оля"
    async with World(plan_root, dt(2026, 11, 29, 15, 0)) as w2:
        feed.h("3. Экран оплаты (29.11.2026)")
        await w2.send(B, "/start plan2027")
        await w2.click(B, "get:plan2027")
        w2.clock.advance(minutes=5)
        w2.new()
        feed.note("Оля пришла по ссылке, согласилась и получила самотест (как в шаге 1).")
        feed.act(w2.clock(), "Человек", "нажимает «Полная версия — 990 ₽» под самотестом")
        await w2.click(B, "buy:plan2027")
        got = w2.new()
        feed.bot(got)
        url = pay_url(got[0]) if got else ""
        ck("Экран оплаты", "Текст с ценой «990 ₽», одна кнопка «Оплатить — 990 ₽» со ссылкой на наш сервер",
           len(got) == 1 and f"Стоимость: {PRICE}" in got[0]["text"] and btn_texts(got[0]) == [f"Оплатить — {PRICE}"]
           and url.startswith(f"{BASE}/pay/s.plan2027.{B}.0."), url)
        ck("Экран оплаты", "На экране оплаты нет курса/пакета/второй кнопки",
           len(got[0]["kb"]) == 1 and "курс" not in got[0]["text"].lower())

        feed.h("4. Оплата: ссылка → Robokassa → ResultURL → выдача")
        w2.clock.advance(minutes=1)
        st, loc, _ = await w2.open(url)
        q = {k: v[0] for k, v in parse_qs(urlparse(loc).query).items()}
        feed.act(w2.clock(), "Браузер", f"кнопка «Оплатить» → наш сервер отвечает **{st}** → "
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
        ck("Выдача", "«Спасибо» — из текста планера, про две версии", bool(mine) and mine[0]["text"].startswith("Спасибо! Ниже твой планер"))
        adm = [r for r in got if r["to"] == ADMIN]
        ck("Выдача", "Админу одно уведомление «Оплата: 990 ₽ … файлы выданы»",
           len(adm) == 1 and adm[0]["text"].startswith(f"Оплата: {PRICE} — продукт: {TITLE}")
           and "файлы выданы" in adm[0]["text"])
        ck("Выдача", "Дожимы после оплаты отменены, напоминания покупателю поставлены",
           {s for _, _, s in w2.jobs(B, "followup")} == {"cancelled"} and len(w2.jobs(B, "care")) == 4)
        h1, p = await w2.success_page(inv)
        pages.append(f"{h1}. {p}")
        feed.act(w2.clock(), "Браузер", f"Robokassa возвращает на SuccessURL → страница бота: «{h1}» — {p}")

        feed.h("5. /files")
        w2.clock.advance(minutes=10)
        feed.act(w2.clock(), "Человек", "пишет `/files`")
        await w2.send(B, "/files")
        got = w2.new()
        feed.bot(got)
        ck("/files", "/files → снова 3 файла в том же порядке и с теми же подписями (из кэша file_id)",
           [(r["file"], r["caption"]) for r in got] == PAID_ORDER and all(r["cached"] for r in got))

        feed.h("8. Повторная покупка — «уже есть»")
        w2.clock.advance(minutes=10)
        feed.act(w2.clock(), "Человек", "снова переходит по ссылке `?start=plan2027`")
        await w2.send(B, "/start plan2027")
        got = w2.new()
        feed.bot(got)
        ck("Уже есть", "Повторный переход по ссылке купившим — сразу 3 платных файла, без согласия и самотеста",
           [(r["file"], r["caption"]) for r in got] == PAID_ORDER)
        feed.act(w2.clock(), "Человек", "нажимает старую кнопку «Полная версия — 990 ₽»")
        await w2.click(B, "buy:plan2027")
        got = w2.new()
        feed.bot(got)
        ck("Уже есть", "Старая кнопка «Полная версия» → «у тебя уже есть … /files», без оплаты",
           len(got) == 1 and got[0]["text"] == f"«{TITLE}» у тебя уже есть. Прислать файлы ещё раз: /files"
           and got[0]["kb"] == [])
        st, h1, p = await w2.open(url)
        pages.append(f"{h1}. {p}")
        feed.act(w2.clock(), "Человек", f"открывает старую ссылку «Оплатить» → страница бота: «{h1}» — {p}")
        ck("Уже есть", "Старая ссылка оплаты → «Уже оплачено», второй заказ не создан",
           h1 == "Уже оплачено" and w2.db.one("SELECT COUNT(*) c FROM orders")["c"] == 1)
        feed.act(w2.clock(), "Человек", "пишет `антислив`")
        await w2.send(B, "антислив")
        got = w2.new()
        feed.bot(got)
        ck("Уже есть", "Кодовое слово от купившего — 3 платных файла", [(r["file"], r["caption"]) for r in got] == PAID_ORDER)
        w2.clock.advance(minutes=11)
        feed.act(w2.clock(), "Человек", "пишет «а где мой планер?»")
        await w2.send(B, "а где мой планер?")
        got = w2.new()
        feed.bot(got)

        feed.h("6. Напоминания после покупки — покупка 29.11.2026")
        await w2.run_until(dt(2027, 1, 26))
        got = w2.new()
        care = [r for r in got if r["to"] == B]
        feed.bot(care)
        ck("Напоминания", "Покупка 29.11: 13.01, 17.01, 19.01, 24.01 в 12:00, под каждым «Не напоминать»",
           [hm(r["ts"]) for r in care] == ["13.01 12:00", "17.01 12:00", "19.01 12:00", "24.01 12:00"]
           and all(callbacks(r) == ["carestop:plan2027"] and btn_texts(r) == ["Не напоминать"] for r in care),
           ", ".join(hm(r["ts"]) for r in care))

        feed.h("7б. После 28.02 — тот, кто купил")
        await w2.run_until(dt(2027, 3, 5, 12))
        w2.new()
        feed.act(w2.clock(), "Человек", "05.03 переходит по ссылке `?start=plan2027`")
        await w2.send(B, "/start plan2027")
        got = w2.new()
        feed.bot(got)
        ck("Конец продаж", "Купивший после 28.02 по ссылке получает свои 3 файла",
           [(r["file"], r["caption"]) for r in got] == PAID_ORDER)
        await w2.send(B, "/files")
        got = w2.new()
        ck("Конец продаж", "Купивший после 28.02: /files — 3 файла", [(r["file"], r["caption"]) for r in got] == PAID_ORDER)
        all_recs += w2.session.log

    # ---------------------------------------------------------------- 7б. покупки 05.01, 15.01, 20.02 и «Не напоминать»
    feed.h("6б. Напоминания для покупок 29.11, 05.01, 15.01, 20.02")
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

    # ================================================================ 10–11. текст без ссылки, кодовое слово
    NAMES[G] = "Света"
    async with World(plan_root, dt(2026, 11, 29, 16, 0)) as w6:
        feed.h("9. /start без параметра и произвольный текст")
        feed.act(w6.clock(), "Человек", "нажимает «Старт» без ссылки (боту приходит `/start`)")
        await w6.send(G, "/start")
        got = w6.new()
        feed.bot(got)
        ck("Без ссылки", "/start без параметра — одно сообщение «файлы по ссылке», без кнопок",
           len(got) == 1 and got[0]["text"].startswith("Привет! Бесплатные файлы приходят по ссылке") and got[0]["kb"] == [])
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
        ck("Без ссылки", "/help — текст с офертой, политикой и поддержкой",
           len(got) == 1 and "prostyeshagi@yandex.com" in got[0]["text"] and f"{BASE}/offer.html" in got[0]["text"])
        all_recs += w6.session.log

    NAMES[H] = "Катя"
    async with World(plan_root, dt(2026, 11, 29, 17, 0)) as w7:
        feed.h("10. Кодовое слово АНТИСЛИВ, написанное вручную")
        feed.act(w7.clock(), "Человек", "пишет боту `АНТИСЛИВ`")
        await w7.send(H, "АНТИСЛИВ")
        got = w7.new()
        feed.bot(got)
        ck("Кодовое слово", "«АНТИСЛИВ» вручную — то же, что ссылка: согласие и кнопка «Получить файл»",
           len(got) == 1 and callbacks(got[0]) == ["get:plan2027"])
        await w7.click(H, "get:plan2027")
        got = w7.new()
        feed.act(w7.clock(), "Человек", "нажимает «Получить файл»")
        feed.bot(got)
        ck("Кодовое слово", "После согласия — самотест", len(got) == 1 and got[0]["file"] == LEAD_NAME)
        variants = {}
        for i, word in enumerate(["антислив", "Анти-слив!", "анти слив", "АНТИСЛИВ 2027", "антислив2027"]):
            uid = 3000 + i
            await w7.send(uid, word)
            got = [r for r in w7.new() if r["to"] == uid]
            variants[word] = "согласие" if got and callbacks(got[0]) == ["get:plan2027"] else "«файлы по ссылке»"
        feed.note("Другие написания: " + "; ".join(f"`{k}` → {v}" for k, v in variants.items()))
        ck("Кодовое слово", "Регистр, дефис, пробел и «!» не мешают («антислив», «Анти-слив!», «анти слив»)",
           all(variants[k] == "согласие" for k in ["антислив", "Анти-слив!", "анти слив"]))
        all_recs += w7.session.log

    # ================================================================ 3. логика: двойные отправки, блокировка, Robokassa
    feed.h("11. Проверки логики (коротко)")
    # двойное нажатие «Получить файл»
    async with World(plan_root, dt(2026, 11, 29, 14)) as w:
        await w.send(4001, "/start plan2027")
        await asyncio.gather(w.click(4001, "get:plan2027"), w.click(4001, "get:plan2027"))
        n = len([r for r in w.to(4001) if r["type"] == "file"])
        ck("Двойные отправки", "Двойное нажатие «Получить файл» — один самотест", n == 1, f"пришло файлов: {n}")
        feed.note(f"Двойное нажатие «Получить файл»: пришло файлов — {n}.")
        all_recs += w.session.log
    # /files, пока идёт выдача (медленная загрузка)
    async with World(plan_root, dt(2026, 11, 29, 14)) as w:
        await w.send(4002, "/start plan2027")
        await w.click(4002, "get:plan2027")
        await w.click(4002, "buy:plan2027")
        st, loc, _ = await w.open(pay_url(w.to(4002)[-1]))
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
        await w.send(4003, "/start plan2027")
        await w.click(4003, "get:plan2027")
        await w.click(4003, "buy:plan2027")
        st, loc, _ = await w.open(pay_url(w.to(4003)[-1]))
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
        await w.send(4004, "/start plan2027")
        await w.click(4004, "get:plan2027")
        await w.click(4004, "buy:plan2027")
        st, loc, _ = await w.open(pay_url(w.to(4004)[-1]))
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
        all_recs += w.session.log
    async with World(plan_root, dt(2026, 11, 29, 14)) as w:
        await w.send(4005, "/start plan2027")
        await w.click(4005, "get:plan2027")
        await w.click(4005, "buy:plan2027")
        st, loc, _ = await w.open(pay_url(w.to(4005)[-1]))
        inv = int(parse_qs(urlparse(loc).query)["InvId"][0])
        r = await w.post_result(w.result_params(inv, password2=TEST_P2))
        ck("IsTest", "Боевой режим: без IsTest; ResultURL, подписанный тестовым Паролем №2, отклонён",
           "IsTest" not in loc and r == (400, "bad sign"))
        all_recs += w.session.log
    # заблокировал бота до выдачи → разблокировал → /start или /files
    for how in ("/start plan2027", "/files"):
        async with World(plan_root, dt(2026, 11, 29, 14)) as w:
            uid = 4006 if how == "/files" else 4007
            await w.send(uid, "/start plan2027")
            await w.click(uid, "get:plan2027")
            await w.click(uid, "buy:plan2027")
            st, loc, _ = await w.open(pay_url(w.to(uid)[-1]))
            inv = int(parse_qs(urlparse(loc).query)["InvId"][0])
            w.session.blocked.add(uid)
            r = await w.post_result(w.result_params(inv))
            adm = [x for x in w.to(ADMIN) if "ФАЙЛ НЕ ВЫДАН" in x["text"]]
            await w.run_until(w.clock.ts + 3 * 3600)
            ck("Блокировка", f"Заблокировал бота до оплаты: Robokassa получает OK, админу «ФАЙЛ НЕ ВЫДАН», "
               f"бот не долбит повторами", r == (200, f"OK{inv}") and len(adm) == 1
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
        ck("Нет файла", "Нет основного файла (A4): покупателю только «Оплата получена… готовим», админу "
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
    # Telegram отвечает 5xx на отправку файла
    import app.sender as sender_mod

    async def no_sleep(_s):
        return None
    # паузы между повторами только внутри app.sender (не глобальный asyncio.sleep)
    monkeypatch.setattr(sender_mod, "asyncio", SimpleNamespace(sleep=no_sleep))
    async with World(plan_root, dt(2026, 11, 29, 14)) as w:
        await w.send(4010, "/start plan2027")
        await w.click(4010, "get:plan2027")
        await w.click(4010, "buy:plan2027")
        st, loc, _ = await w.open(pay_url(w.to(4010)[-1]))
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

    # ================================================================ 2. лимиты Telegram на реальных текстах и файлах
    user_recs = [r for r in all_recs if r["to"] != ADMIN]
    texts = [r for r in all_recs if r["type"] == "text"]
    files = [r for r in all_recs if r["type"] == "file"]
    html_err = {}
    for r in all_recs:
        t = r["text"] if r["type"] == "text" else (r.get("caption") or "")
        for e in tg_html_errors(t):
            html_err.setdefault(e, visible(t)[:60])
    ck("Лимиты Telegram", "Все сообщения ≤ 4096 символов (после разметки, UTF-16)",
       max(utf16_len(visible(r["text"])) for r in texts) <= TG_MAX_TEXT,
       f"самое длинное: {max(utf16_len(visible(r['text'])) for r in texts)}")
    ck("Лимиты Telegram", "Все подписи к файлам ≤ 1024 символов",
       max(utf16_len(visible(r.get("caption") or "")) for r in files) <= TG_MAX_CAPTION,
       f"самая длинная: {max(utf16_len(visible(r.get('caption') or '')) for r in files)}")
    cbs = {c for r in all_recs for c in callbacks(r)}
    ck("Лимиты Telegram", "callback_data всех кнопок ≤ 64 байт",
       max(len(c.encode()) for c in cbs) <= TG_MAX_CALLBACK, ", ".join(sorted(cbs)))
    urls = {u for r in all_recs for row in r["kb"] for _, u, _ in row if u}
    ck("Лимиты Telegram", "Кнопки-ссылки — только https", all(u.startswith("https://") for u in urls))
    ck("Лимиты Telegram", "Разметка: только теги Telegram, & < > экранированы, теги закрыты, у ссылок есть href",
       not html_err, "; ".join(f"{e} («{s}»)" for e, s in html_err.items()))
    ck("Лимиты Telegram", "Все сообщения и подписи уходят с parse_mode=HTML",
       all(r["parse_mode"] == "HTML" for r in all_recs))
    sizes = {p.name: p.stat().st_size for p in plan_files.values()}
    ck("Файлы", "Каждый файл ≤ 50 МБ", max(sizes.values()) <= TG_MAX_FILE,
       ", ".join(f"{k}: {v / 1024 / 1024:.2f} МБ" for k, v in sizes.items()))
    names = [LEAD_NAME] + [n for n, _ in PAID_ORDER]
    ck("Файлы", "Имена у покупателя — с кириллицей, без запрещённых символов, ≤ 255 байт, с верным расширением",
       all(re.search("[А-Яа-яЁё]", n) and not re.search(r'[\\/:*?"<>|]', n) and len(n.encode()) <= 255 for n in names)
       and all(n.endswith(".pdf") for n in names[:3]) and names[3].endswith(".png"))
    magic = {p.name: p.read_bytes()[:8] for p in plan_files.values()}
    ck("Файлы", "Содержимое совпадает с расширением (PDF начинается с %PDF, PNG — с сигнатуры PNG)",
       all(v.startswith(b"%PDF") for k, v in magic.items() if k.endswith(".pdf"))
       and magic["paid_wallpaper_2027.png"].startswith(b"\x89PNG"))
    # как aiogram кладёт кириллическое имя в multipart (запрос не отправляется)
    hdr_ok = []
    plan = load_catalog(ROOT / "products.yaml", plan_root).get("plan2027")  # свежий каталог, без подмен выше
    aio = AiohttpSession()
    bot = Bot("123456:TEST-TOKEN", session=aio, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    for spec in [plan.lead_magnet, plan.paid, *plan.paid_extra]:
        form = aio.build_form_data(bot, SendDocument(chat_id=1, document=FSInputFile(spec.path, filename=spec.filename),
                                                     caption=spec.caption))
        buf = bytearray()

        class _W:
            async def write(self, d):
                buf.extend(d)
        await form().write(_W())
        # aiogram кладёт файл отдельной частью (document=attach://<id>), имя — в filename="…" как есть, UTF-8
        hdr_ok.append(f'; filename="{spec.filename}"'.encode() in bytes(buf) and b"%D0" not in bytes(buf)[:4096])
    await aio.close()
    ck("Файлы", "aiogram кладёт кириллическое имя в multipart как есть, в UTF-8 (без %D0%… — Telegram покажет "
       "его правильно)", all(hdr_ok))
    # тексты: «ты», ни курса, ни заглушек, ни {переменных}
    seen_texts = [visible(r["text"] if r["type"] == "text" else r.get("caption") or "") for r in user_recs] + pages
    leftovers = sorted({m for t in seen_texts for m in re.findall(r"\{[^}]*\}", t)})
    ck("Тексты", "Ни в одном сообщении покупателю нет неподставленных {переменных}", not leftovers, str(leftovers))
    bad_words = sorted({w for t in seen_texts for w in re.findall(
        r"\b(курс\w*|пакет\w*|бандл\w*|комплект\w*|ЗАГЛУШКА|ЧЕРНОВИК)\b", t, re.I)})
    ck("Тексты", "Покупателю планера нигде не встречаются курс, пакет, заглушки и черновики", not bad_words, str(bad_words))
    vy = sorted({w for t in seen_texts for w in re.findall(r"(?<![А-Яа-яЁё])(вы|вас|вам|ваш\w*|вами)(?![А-Яа-яЁё])", t, re.I)})
    ck("Тексты", "Везде «ты»: нет «вы/вас/ваш» в сообщениях и на страницах оплаты", not vy, str(vy))

    # ---------------------------------------------------------------- запись ленты
    lines = ["## Лента переписки (сгенерирована тестом tests/test_e2e_plan2027.py)", ""]
    lines += [f"*Файлы — копии из planner_2027/dist во временной папке: "
              + ", ".join(f"{k} ({v / 1024:.0f} КБ)" for k, v in sizes.items()) + ".*", ""]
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
        "thanks": set(),
    }
    fields = lambda t: {f for _, f, _, _ in string.Formatter().parse(t) if f}  # noqa: E731
    problems = []
    for name, allowed in allowed_common.items():
        extra = fields(cat.common.get(name, "")) - allowed - base
        if extra:
            problems.append(f"bot.texts.{name}: {extra}")
    prod_allowed = base | {"title", "short", "price"}
    for name, text in plan.texts.items():
        if fields(text) - prod_allowed:
            problems.append(f"plan2027.texts.{name}: {fields(text) - prod_allowed}")
    for i, fu in enumerate(plan.followups):
        if fields(fu.text) - {"title", "short", "price", "sale_until"}:
            problems.append(f"plan2027.followups[{i}]: {fields(fu.text)}")
    for i, c in enumerate(plan.care):
        if fields(c.text) - {"title", "short"}:
            problems.append(f"plan2027.after_purchase[{i}]: {fields(c.text)}")
    assert not problems, problems
