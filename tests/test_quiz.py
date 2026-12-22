"""Самотест «Почему я сливаюсь» внутри бота на НАСТОЯЩЕМ products.yaml (CONSENT_MODE=click, как на сервере).

Ход по решению владельца: /start → приветствие с одной кнопкой [Начать тест] → 12 вопросов в одном сообщении
([Нет] [Иногда] [Да], без «Назад») → три сообщения: диагноз, PDF самотеста, продажа под тип.
Проверяем: полный проход, двойной клик, старую кнопку, ничью 2/3/4 типов, «везде ≤ 2», ответы словом,
дожим через 30 минут в трёх состояниях, продукт без quiz, три продукта в одном боте, лимиты Telegram, /stats,
проверки конфига. Вопросы и правила сверяются с исходником PDF (planner_2027/build).
"""
from __future__ import annotations

import ast
import asyncio
import re
import shutil
from datetime import datetime
from pathlib import Path

import pytest

from app.config import ConfigError, load_catalog
from app.funnel import Funnel, rub
from conftest import MSK, ROOT, TEST_YAML, Clock
from tg_check import TG_MAX_CALLBACK, TG_MAX_CAPTION, TG_MAX_TEXT, tg_html_errors, utf16_len, visible

U = 601
KEY = "plan2027"
PRICE = rub(990)
LEAD = "Анти-слив 2027 — бесплатный самотест.pdf"
PDF_CAPTION = "Сохрани себе: все 4 типа и страница «Сделай сейчас — 2 минуты»"
INTRO = ("💬 «Думаете, мы будем этим пользоваться?» — <b>самый залайканный комментарий</b> под роликами про планеры.\n\n"
         "Если это про тебя — хорошо. Этот планер сделан <b>для тех, кто бросает</b> 🙌\n\n"
         "🔍 Сначала узнай, <b>где именно ты сливаешься</b>:\n"
         "✅ <b>12 вопросов</b> — отвечаешь кнопками\n"
         "✅ в конце — <b>твой тип срыва</b>\n"
         "✅ и <b>что сделать уже сегодня</b> 👇")
OFFER_HEAD = "Свой тип ты знаешь. Планер берёт его и доводит тебя до конца — даже если сорвёшься:"
BUY_END = "A4, телефон и обои в одной покупке 👇"
TYPES = ["razgon", "tuman", "steklo", "tishina"]
NAMES = {"razgon": "Разгон", "tuman": "Туман", "steklo": "Стекло", "tishina": "Тишина"}
# Номер вопроса (с 0) по блокам — как в PDF: А = 1, 5, 9; Б = 2, 6, 10; В = 3, 7, 11; Г = 4, 8, 12
BLOCK_Q = {"А": [0, 4, 8], "Б": [1, 5, 9], "В": [2, 6, 10], "Г": [3, 7, 11]}
PLANNER_BUILD = Path("/home/claude/projects/planner_2027/build")
STALE = "Этот вопрос уже позади — ответ записан ✓"


def dt(y, mo, d, h=12, mi=0) -> float:
    return datetime(y, mo, d, h, mi, tzinfo=MSK).timestamp()


def answers_for(a: int, b: int, v: int, g: int) -> list[int]:
    """12 ответов (0/1/2), дающих суммы блоков А, Б, В, Г."""
    vals = [0] * 12
    for letter, total in zip("АБВГ", (a, b, v, g)):
        for idx in BLOCK_Q[letter]:
            x = min(2, total)
            vals[idx] = x
            total -= x
        assert total == 0, "сумма блока — от 0 до 6"
    return vals


@pytest.fixture
def root(tmp_path):
    for rel in ("files/plan2027/lead_planer_2027.pdf", "files/plan2027/paid_planer_2027_a4.pdf",
                "files/plan2027/paid_planer_2027_phone.pdf", "files/plan2027/paid_wallpaper_2027.png",
                "files/mama/podarok_3_prompta.pdf", "files/mama/paid_gid_20_formatov.pdf"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_bytes(b"%PDF-1.4 test")
    shutil.copytree(ROOT / "files" / "plan2027" / "preview", tmp_path / "files" / "plan2027" / "preview")
    return tmp_path


@pytest.fixture
def cat(root):
    c = load_catalog(ROOT / "products.yaml", root)
    c.products["mama"].active = True   # гайд включён с 02.12.2026; оставлено, чтобы тесты не зависели от боевого флага
    c.products["mama"].lesson_delay_sec = 0   # пауза перед уроком — в тестах не ждём
    # Старые тесты — про выдачу подряд (PDF и сразу продажа). Шаг с кнопкой (btn_next) проверяют отдельные тесты.
    c.products["plan2027"].quiz.texts.pop("btn_next", None)
    return c


@pytest.fixture
def click(settings):
    settings.consent_mode = "click"
    return settings


@pytest.fixture
def make(click, db, messenger, cat):
    def _make(ts: float = dt(2026, 11, 29, 14)) -> Funnel:
        return Funnel(click, cat, db, messenger, clock=Clock(ts))
    return _make


@pytest.fixture
def fn(make):
    return make()


def labels(msg) -> list[list[str]]:
    return [[b.text for b in row] for row in msg["kb"]]


def cbs(msg) -> list[str]:
    return [b.callback for row in msg["kb"] for b in row if b.callback]


def mid(db, uid=U) -> int:
    return db.get_quiz(uid, KEY)["msg_id"]


async def begin(fn: Funnel, uid: int = U) -> None:
    await fn.start(uid, f"user{uid}", "Аня", KEY)
    await fn.quiz_start(uid, KEY)


async def answer(fn: Funnel, db, vals: list[int], uid: int = U, start: int = 0) -> None:
    for step, v in enumerate(vals[start:], start):
        await fn.quiz_answer(uid, KEY, step, v, mid(db, uid))


async def tick(fn: Funnel, minutes: float) -> None:
    fn.clock.advance(minutes=minutes)
    await fn.process_due()
    await fn.drain()


def pay(db, uid=U, key=KEY):
    o = db.create_order(tg_id=uid, product_key=key, items=[key], kind="single", amount=990, base_amount=990,
                        is_test=False, now=0)
    db.mark_paid(o.id, 1, "990", None, None)
    db.mark_delivered(o.id, 1)


# ---------------------------------------------------------------- исходник PDF: вопросы, блоки, правила


def _pdf_source() -> dict:
    """TEST, GROUPS (common.py), PORTRAIT, TYPE_RULES (pages_lead.py) — читаем как данные, код не запускаем."""
    out = {}
    for name in ("common.py", "pages_lead.py"):
        tree = ast.parse((PLANNER_BUILD / name).read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
                if node.targets[0].id in ("TEST", "GROUPS", "PORTRAIT", "TYPE_RULES", "TYPE_NAMES"):
                    out[node.targets[0].id] = ast.literal_eval(node.value)
    return out


@pytest.mark.skipif(not (PLANNER_BUILD / "common.py").is_file(), reason="нет исходника PDF planner_2027/build")
def test_quiz_content_is_verbatim_from_pdf(cat):
    """Содержание теста не меняли: те же 12 вопросов и порядок, шкала 0/1/2, 4 блока, портреты, правила."""
    src = _pdf_source()
    q = cat.get(KEY).quiz
    assert [(x.block, x.text) for x in q.questions] == src["TEST"]
    assert [(a.value, a.button) for a in q.answers] == [(0, "Нет"), (1, "Иногда"), (2, "Да")]
    letter_to_type = {b.letter: b.type_key for b in q.blocks}
    # А = «Разгон», Б = «Туман», В = «Стекло», Г = «Тишина» — по GROUPS и TYPE_NAMES в common.py
    assert {g: NAMES[letter_to_type[g]] for g, _, _ in src["GROUPS"]} == {
        g: src["TYPE_NAMES"][g][0].strip("«»") for g in "АБВГ"}
    assert letter_to_type == {"А": "razgon", "Б": "tuman", "В": "steklo", "Г": "tishina"}
    assert {b.letter: b.portrait for b in q.blocks} == src["PORTRAIT"]
    rules = dict(src["TYPE_RULES"])
    assert rules["Везде 2 балла и меньше?"] == "Явного слабого места нет: начни с типа «Туман» и иди по его совету."
    assert q.low_max == 2 and q.low_type == "tuman"
    assert "два типа" in rules["Две суммы вровень"] and "прошлый январь" in rules["Три или четыре вровень"]
    # порядок вопросов: группа А = 1, 5, 9; Б = 2, 6, 10; В = 3, 7, 11; Г = 4, 8, 12
    assert {g: [i for i, x in enumerate(q.questions) if x.block == g] for g in "АБВГ"} == BLOCK_Q


def test_outcome_rules(cat):
    q = cat.get(KEY).quiz
    sc = lambda a, b, v, g: {"А": a, "Б": b, "В": v, "Г": g}  # noqa: E731
    assert q.outcome(sc(3, 5, 2, 1)) == ("tuman", [], False)
    assert q.outcome(sc(6, 0, 0, 0)) == ("razgon", [], False)
    assert q.outcome(sc(2, 2, 2, 2)) == ("tuman", [], True)          # везде ≤ 2 важнее ничьей
    assert q.outcome(sc(0, 0, 0, 0)) == ("tuman", [], True)
    assert q.outcome(sc(2, 1, 0, 2)) == ("tuman", [], True)
    assert q.outcome(sc(3, 2, 2, 2)) == ("razgon", [], False)
    assert q.outcome(sc(4, 4, 1, 0)) == (None, ["razgon", "tuman"], False)
    assert q.outcome(sc(3, 0, 3, 3)) == (None, ["razgon", "steklo", "tishina"], False)
    assert q.outcome(sc(3, 3, 3, 3)) == (None, TYPES, False)
    assert q.scores("".join(map(str, answers_for(3, 5, 2, 1)))) == sc(3, 5, 2, 1)


# ---------------------------------------------------------------- полный проход


async def test_full_pass_three_messages(fn, messenger, db):
    await fn.start(U, "user", "Аня", KEY)
    [welcome] = messenger.to(U)
    assert welcome["text"] == (
        INTRO + "\n\nНажимая «Начать тест», ты соглашаешься с "
        '<a href="https://pay.example.ru/privacy.html">политикой обработки персональных данных</a>.')
    assert labels(welcome) == [["Начать тест"]] and cbs(welcome) == ["qs:plan2027"]   # одна кнопка, без PDF
    assert db.q("SELECT 1 FROM scheduled") == [] and not db.has_event(U, KEY, "consent")   # до согласия — ничего

    await fn.quiz_start(U, KEY, welcome["id"])
    q = messenger.to(U)[-1]
    assert q["id"] != welcome["id"] and welcome["text"].startswith("💬 «Думаете")        # приветствие с согласием остаётся
    assert q["text"] == ("<b>Вопрос 1 из 12</b>\n\nМой список целей на Новый год обычно длиннее 5 пунктов.\n\n"
                         "<i>Отвечай про прошлые попытки, а не про то, как хотелось бы.</i>")
    assert labels(q) == [["Нет", "Иногда", "Да"]]                                        # без «Назад»
    assert cbs(q) == ["q:plan2027:0:0", "q:plan2027:0:1", "q:plan2027:0:2"]
    assert db.has_event(U, KEY, "consent")
    assert len(db.q("SELECT 1 FROM scheduled WHERE tg_id=? AND kind='followup'", (U,))) == 5

    vals = answers_for(3, 5, 2, 1)
    questions = [x.text for x in fn.catalog.get(KEY).quiz.questions]
    for step, v in enumerate(vals[:11]):
        await fn.quiz_answer(U, KEY, step, v, q["id"])
        assert q["text"] == f"<b>Вопрос {step + 2} из 12</b>\n\n{questions[step + 1]}"   # то же сообщение
        assert cbs(q) == [f"q:plan2027:{step + 1}:{x}" for x in (0, 1, 2)]
    assert len(messenger.to(U)) == 2 and len(messenger.edits) == 11                   # чат не засоряется

    await fn.quiz_answer(U, KEY, 11, vals[11], q["id"])
    msgs = messenger.to(U)
    assert [m["type"] for m in msgs] == ["text", "text", "file", "text"]
    diag, pdf, sale = msgs[1:]
    assert diag["id"] == q["id"] and diag["kb"] == []                                  # диагноз — в том же сообщении
    plan = fn.catalog.get(KEY)
    assert diag["text"] == ("<b>Твой тип — «Туман»</b>\nРазгон 3 · Туман 5 · Стекло 2 · Тишина 1\n\n"
                            + fn.ptext(plan, "type_tuman_diag").strip())
    assert "✍️ Сделай сегодня" in diag["text"] and "В планере" not in diag["text"] and "990" not in diag["text"]
    assert pdf["file"] == LEAD and pdf["caption"] == PDF_CAPTION and pdf["kb"] == []
    assert sale["text"].startswith(OFFER_HEAD + "\n\n✅ <b>План под твой тип</b> — 6 готовых «если… то…»")
    assert sale["text"].endswith(BUY_END) and f"<b>{PRICE}, одна оплата.</b>" in sale["text"]
    assert labels(sale) == [["Посмотреть, что внутри"], [f"Оплатить — {PRICE}"]]
    assert cbs(sale) == ["look:plan2027"] and sale["kb"][1][0].url.startswith("https://pay.example.ru/pay/s.plan2027.")
    row = db.get_quiz(U, KEY)
    assert (row["answers"], row["step"], row["result"], row["tie"]) == ("".join(map(str, vals)), 12, "tuman", None)
    assert row["finished_at"] is not None
    assert db.one("SELECT magnet_sent FROM leads WHERE tg_id=?", (U,))["magnet_sent"] == 1
    # сообщения теста — не дожимы: в расписании по-прежнему 5 дожимов, все ждут своего времени
    assert [r["status"] for r in db.q("SELECT status FROM scheduled WHERE tg_id=?", (U,))] == ["pending"] * 5
    assert db.has_event(U, KEY, "quiz_done") and db.has_event(U, KEY, "quiz_type_tuman")


@pytest.mark.parametrize("scores,type_key,stack", [
    ((6, 1, 0, 0), "razgon", ["План первых 14 дней", "3 заполненных примера", "«Вернись за 1 день»", "План Б на 10 ситуаций", "🔔"]),
    ((1, 6, 0, 0), "tuman", ["Одна цель", "План первых 14 дней", "3 заполненных примера", "«Вернись за 1 день»",
                             "План Б на 10 ситуаций", "🔔"]),
    ((0, 1, 6, 0), "steklo", ["Одна цель", "План первых 14 дней", "3 заполненных примера", "«Вернись за 1 день»",
                              "План Б на 10 ситуаций", "🔔"]),
    ((0, 0, 1, 6), "tishina", ["Одна цель", "План первых 14 дней", "3 заполненных примера", "«Вернись за 1 день»",
                               "План Б на 10 ситуаций"]),
])
async def test_sale_message_per_type(fn, messenger, db, scores, type_key, stack):
    """Продажа — абзац «В планере для тебя…» типа и короткий список; то, что абзац уже назвал, не повторяется."""
    await begin(fn)
    await answer(fn, db, answers_for(*scores))
    diag, pdf, sale = messenger.to(U)[-3:]
    plan = fn.catalog.get(KEY)
    assert diag["text"].startswith(f"<b>Твой тип — «{NAMES[type_key]}»</b>\n")
    offer = fn.ptext(plan, f"type_{type_key}_offer").strip()
    assert sale["text"].startswith(offer + "\n\n✅ ")
    items = [visible(x) for x in re.findall(r"^✅ (.*)$", sale["text"][len(offer):], re.M)]
    assert [next(s for s in stack if it.startswith(s)) for it in items] == stack and len(items) == len(stack)
    assert visible(sale["text"]).count("Вернись за 1 день") == 1 and visible(sale["text"]).count("дни риска") == 1
    assert sale["text"].endswith(BUY_END)


def test_type_text_split_keeps_same_words(cat, make):
    """type_*_diag + type_*_offer + type_buy — то же сообщение, что раньше было одним texts.type_*."""
    fn = make()
    plan = cat.get(KEY)
    for k in TYPES:
        whole = fn.type_text(plan, k)
        assert whole == "\n\n".join([fn.ptext(plan, f"type_{k}_diag").strip(), fn.ptext(plan, f"type_{k}_offer").strip(),
                                     fn.ptext(plan, "type_buy").strip()])
        assert "✍️" in fn.ptext(plan, f"type_{k}_diag") and "В планере для тебя" not in fn.ptext(plan, f"type_{k}_diag")
        assert fn.ptext(plan, f"type_{k}_offer").startswith(OFFER_HEAD)
        assert f"type_{k}" not in plan.texts


# ---------------------------------------------------------------- двойной клик и старые кнопки


async def test_double_click_answer_counts_once(fn, messenger, db):
    await begin(fn)
    m = mid(db)
    res = await asyncio.gather(fn.quiz_answer(U, KEY, 0, 2, m), fn.quiz_answer(U, KEY, 0, 0, m))
    row = db.get_quiz(U, KEY)
    assert (row["answers"], row["step"]) == ("2", 1)
    assert sorted(res, key=str) == [None, STALE]
    assert len(messenger.edits) == 1 and messenger.to(U)[-1]["text"].startswith("<b>Вопрос 2 из 12</b>")


async def test_double_click_start_sends_one_question(fn, messenger, db):
    await fn.start(U, "user", "Аня", KEY)
    res = await asyncio.gather(fn.quiz_start(U, KEY), fn.quiz_start(U, KEY))
    qs = [m for m in messenger.to(U) if m["text"].startswith("<b>Вопрос")]
    assert len(qs) == 1 and sorted(res, key=str) == [None, "Тест уже идёт — вопрос ниже 👇"]
    assert len(db.q("SELECT 1 FROM scheduled WHERE tg_id=?", (U,))) == 5
    assert len(db.q("SELECT 1 FROM events WHERE tg_id=? AND event='quiz_start'", (U,))) == 1


async def test_double_click_last_answer_one_result(fn, messenger, db):
    await begin(fn)
    vals = answers_for(3, 5, 2, 1)
    await answer(fn, db, vals[:11])
    m = mid(db)
    await asyncio.gather(fn.quiz_answer(U, KEY, 11, 1, m), fn.quiz_answer(U, KEY, 11, 1, m))
    assert [x["type"] for x in messenger.to(U)] == ["text", "text", "file", "text"]


async def test_old_button_changes_nothing(fn, messenger, db):
    await begin(fn)
    await answer(fn, db, [2, 1])
    before = (dict(db.get_quiz(U, KEY)), len(messenger.sent), len(messenger.edits))
    assert await fn.quiz_answer(U, KEY, 0, 0, mid(db)) == STALE          # старая кнопка вопроса 1
    assert await fn.quiz_answer(U, KEY, 7, 2, mid(db)) == STALE          # подделанный шаг из будущего
    assert await fn.quiz_answer(U, KEY, 2, 7, mid(db)) is None           # нет такого ответа
    assert await fn.quiz_answer(U, KEY + "x", 2, 1, mid(db)) is None     # нет такого продукта
    assert await fn.quiz_answer(U, "mama", 2, 1, mid(db)) is None        # у курса нет теста
    assert (dict(db.get_quiz(U, KEY)), len(messenger.sent), len(messenger.edits)) == before
    await answer(fn, db, answers_for(3, 5, 2, 1), start=2)
    n = len(messenger.sent)
    assert await fn.quiz_answer(U, KEY, 11, 2, mid(db)) == STALE         # после конца теста
    assert await fn.quiz_answer(U, KEY, 3, 2, mid(db)) == STALE
    assert await fn.quiz_start(U, KEY) == "Тест уже пройден: твой тип — «Туман». Результат выше в чате."
    assert len(messenger.sent) == n and db.get_quiz(U, KEY)["result"] == "tuman"


async def test_answer_without_started_test_ignored(fn, messenger, db):
    assert await fn.quiz_answer(U, KEY, 0, 2, 1) is None
    assert db.get_quiz(U, KEY) is None and messenger.sent == []


# ---------------------------------------------------------------- ничья и «везде ≤ 2»


@pytest.mark.parametrize("scores,tied,head", [
    ((4, 4, 1, 0), ["razgon", "tuman"], "<b>Вровень два типа: «Разгон» и «Туман» — по 4 из 6.</b>"),
    ((3, 0, 3, 3), ["razgon", "steklo", "tishina"], "<b>Вровень три типа: «Разгон», «Стекло» и «Тишина» — по 3 из 6.</b>"),
    ((5, 5, 5, 5), TYPES, "<b>Вровень четыре типа: «Разгон», «Туман», «Стекло» и «Тишина» — по 5 из 6.</b>"),
])
async def test_tie_choice_then_three_messages(fn, messenger, db, cat, scores, tied, head):
    await begin(fn)
    await answer(fn, db, answers_for(*scores))
    q = messenger.to(U)[-1]
    assert [m["type"] for m in messenger.to(U)] == ["text", "text"]      # пока только выбор: без PDF и продажи
    line = " · ".join(f"{NAMES[t]} {s}" for t, s in zip(TYPES, scores))
    portraits = "\n".join(f"<b>«{NAMES[t]}»</b> — " + cat.get(KEY).quiz.block_of_type(t).portrait[0].lower()
                          + cat.get(KEY).quiz.block_of_type(t).portrait[1:] for t in tied)
    assert q["text"] == f"{head}\n{line}\n\nКакой больше похож на твой прошлый январь? 👇\n\n{portraits}"
    assert "ты из тех, кто" in q["text"]
    assert labels(q) == [[NAMES[t]] for t in tied] and cbs(q) == [f"qt:plan2027:{t}" for t in tied]
    row = db.get_quiz(U, KEY)
    assert row["finished_at"] and row["result"] is None and row["tie"] == ",".join(tied)
    assert await fn.quiz_pick(U, KEY, "nope", q["id"]) == STALE
    pick = tied[-1]
    await fn.quiz_pick(U, KEY, pick, q["id"])
    diag, pdf, sale = messenger.to(U)[1:]
    assert diag["id"] == q["id"] and diag["kb"] == []
    assert diag["text"].startswith(f"<b>Твой тип — «{NAMES[pick]}»</b>\n{line}\n")
    note = f"У тебя два типа: «{NAMES[pick]}» и «{NAMES[tied[0]]}» — сделай оба действия."
    assert (note in diag["text"]) == (len(tied) == 2)                   # два вровень — «сделай оба действия», как в PDF
    assert pdf["caption"] == PDF_CAPTION and sale["text"].startswith(OFFER_HEAD)
    assert db.get_quiz(U, KEY)["result"] == pick
    assert await fn.quiz_pick(U, KEY, tied[0], q["id"]) == STALE         # второй выбор — старая кнопка
    assert len(messenger.to(U)) == 4


@pytest.mark.parametrize("scores", [(2, 2, 2, 2), (2, 1, 0, 2), (0, 0, 0, 0)])
async def test_everywhere_two_or_less_is_tuman(fn, messenger, db, scores):
    await begin(fn)
    await answer(fn, db, answers_for(*scores))
    diag, pdf, sale = messenger.to(U)[1:]
    assert diag["text"].startswith("<b>Твой тип — «Туман»</b>\n")
    assert ("Везде 2 балла и меньше — явного слабого места нет: начни с типа «Туман» и иди по его совету."
            in diag["text"])
    assert "Вровень" not in diag["text"] and pdf["type"] == "file"
    assert db.get_quiz(U, KEY)["result"] == "tuman" and db.has_event(U, KEY, "quiz_low")


async def test_one_leader_has_no_low_note(fn, messenger, db):
    await begin(fn)
    await answer(fn, db, answers_for(3, 2, 2, 2))
    diag = messenger.to(U)[1]
    assert diag["text"].startswith("<b>Твой тип — «Разгон»</b>\nРазгон 3 · Туман 2 · Стекло 2 · Тишина 2\n\n<b>«Разгон»")


# ---------------------------------------------------------------- ответы словом


async def test_text_answers(fn, messenger, db):
    await begin(fn)
    first = mid(db)
    await fn.handle_text(U, "user", "Аня", "да")
    row = db.get_quiz(U, KEY)
    assert (row["answers"], row["step"]) == ("2", 1)
    second = messenger.to(U)[-1]
    assert second["id"] != first and second["text"].startswith("<b>Вопрос 2 из 12</b>")   # новое сообщение под ответом
    assert first in messenger.stripped and next(m for m in messenger.sent if m["id"] == first)["kb"] == []
    for word in ("Нет!", "  иногда ", "ДА", "нет."):
        await fn.handle_text(U, "user", "Аня", word)
    assert db.get_quiz(U, KEY)["answers"] == "20120"
    await fn.quiz_answer(U, KEY, 5, 1, mid(db))                 # дальше можно и кнопками
    await asyncio.gather(fn.handle_text(U, "u", "Аня", "да"), fn.handle_text(U, "u", "Аня", "да"))
    assert db.get_quiz(U, KEY)["answers"] == "2012012" + "2"     # два «да» подряд — два ответа
    for _ in range(4):
        await fn.handle_text(U, "user", "Аня", "нет")
    msgs = messenger.to(U)
    assert [m["type"] for m in msgs[-3:]] == ["text", "file", "text"]
    assert msgs[-3]["text"].startswith("<b>Твой тип — «")
    assert db.has_event(U, KEY, "quiz_text_answer")
    assert not any(m["text"].startswith("Привет! Бесплатные файлы") for m in msgs if m["type"] == "text")


async def test_yes_without_test_is_ordinary_text(fn, messenger, db):
    await fn.handle_text(U, "user", "Аня", "да")
    assert messenger.to(U)[-1]["text"].startswith("Привет! Бесплатные файлы приходят по ссылке")
    await begin(fn, U + 1)
    await answer(fn, db, answers_for(3, 5, 2, 1), uid=U + 1)
    n = len(messenger.to(U + 1))
    await fn.handle_text(U + 1, "user", "Аня", "да")           # тест пройден — «да» уже не ответ
    assert len(messenger.to(U + 1)) == n + 1 and messenger.to(U + 1)[-1]["text"].startswith("Привет!")


async def test_type_word_during_test_and_tie(fn, messenger, db):
    await begin(fn)
    await answer(fn, db, [2, 2])
    await fn.handle_text(U, "user", "Аня", "туман")             # название типа словом — как раньше
    msg = messenger.to(U)[-1]
    assert msg["text"] == fn.type_text(fn.catalog.get(KEY), "tuman") and labels(msg)[0] == [f"Оплатить — {PRICE}"]
    assert db.get_quiz(U, KEY)["step"] == 2                     # тест не тронут
    await answer(fn, db, answers_for(4, 4, 1, 0), start=2)
    assert db.get_quiz(U, KEY)["tie"] == "razgon,tuman"
    await fn.handle_text(U, "user", "Аня", "Стекло")            # не из ничьей — обычный ответ типа
    assert messenger.to(U)[-1]["text"].startswith("<b>«Стекло»") and db.get_quiz(U, KEY)["result"] is None
    await fn.handle_text(U, "user", "Аня", "«Разгон»")          # из ничьей — выбор
    assert db.get_quiz(U, KEY)["result"] == "razgon"
    assert [m["type"] for m in messenger.to(U)[-3:]] == ["text", "file", "text"]
    assert messenger.to(U)[-3]["text"].startswith("<b>Твой тип — «Разгон»</b>")


# ---------------------------------------------------------------- дожим через 30 минут по состоянию теста


async def test_followup_not_started(fn, messenger, db):
    await begin(fn)                                             # нажал «Начать тест», но не ответил
    old = mid(db)
    messenger.clear()
    await tick(fn, 30)
    [msg] = messenger.to(U)
    assert msg["text"] == ("Тест — 12 вопросов, отвечаешь кнопками. В конце — твой тип срыва и "
                           "что сделать уже сегодня 👇")
    assert labels(msg) == [["Начать тест"], ["Не напоминать"]] and cbs(msg) == ["qs:plan2027", "stop:plan2027"]
    await fn.quiz_start(U, KEY, msg["id"])
    q = messenger.to(U)[-1]
    assert q["text"].startswith("<b>Вопрос 1 из 12</b>") and q["id"] not in (old, msg["id"])
    assert old in messenger.stripped


async def test_followup_in_progress_and_continue(fn, messenger, db):
    await begin(fn)
    vals = answers_for(3, 5, 2, 1)
    await answer(fn, db, vals[:4])
    old = mid(db)
    messenger.clear()
    await tick(fn, 30)
    [msg] = messenger.to(U)
    assert msg["text"] == ("Ты остановился на вопросе 5 из 12 — осталось чуть-чуть 👇\n"
                           "Ответы сохранены: продолжишь с того же места.")
    assert labels(msg) == [["Продолжить"], ["Не напоминать"]] and cbs(msg) == ["qs:plan2027", "stop:plan2027"]
    await fn.quiz_start(U, KEY, msg["id"])
    q = messenger.to(U)[-1]
    assert q["text"].startswith("<b>Вопрос 5 из 12</b>") and q["id"] != old and old in messenger.stripped
    await answer(fn, db, vals, start=4)
    assert db.get_quiz(U, KEY)["result"] == "tuman"
    assert [m["type"] for m in messenger.to(U)[-3:]] == ["text", "file", "text"]


async def test_followup_done(fn, messenger, db):
    await begin(fn)
    await answer(fn, db, answers_for(3, 5, 2, 1))
    messenger.clear()
    await tick(fn, 30)
    [msg] = messenger.to(U)
    assert msg["text"].startswith("Свой тип ты уже знаешь — это место, где план обычно ломается.\n\n"
                                  "Без плана на этот день всё повторится")
    assert "✅ 🔔 бот напишет сам: 13, 17, 19 и 24 января" in msg["text"]
    assert msg["text"].endswith(f"«Анти-слив планер 2027» — {PRICE}, одна оплата 👇")
    assert labels(msg) == [["Посмотреть, что внутри"], [f"Оплатить — {PRICE}"], ["Не напоминать"]]
    assert not any(c.startswith(("type:", "qt:", "qs:")) for c in cbs(msg))   # тип известен — кнопок типов нет
    assert db.has_event(U, KEY, "followup_0")


async def test_followup_done_with_tie_not_chosen(fn, messenger, db):
    await begin(fn)
    await answer(fn, db, answers_for(4, 4, 1, 0))
    messenger.clear()
    await tick(fn, 30)
    [msg] = messenger.to(U)
    assert labels(msg) == [["Разгон"], ["Туман"], ["Посмотреть, что внутри"], [f"Оплатить — {PRICE}"], ["Не напоминать"]]
    await fn.quiz_pick(U, KEY, "tuman", msg["id"])              # выбор с кнопки дожима — новым сообщением
    assert [m["type"] for m in messenger.to(U)[-3:]] == ["text", "file", "text"] and messenger.to(U)[-3]["id"] != msg["id"]


async def test_followups_stay_five_and_skip_buyer(fn, messenger, db):
    await begin(fn)
    await answer(fn, db, answers_for(3, 5, 2, 1))
    assert len(db.q("SELECT 1 FROM scheduled WHERE tg_id=? AND kind='followup'", (U,))) == 5
    pay(db)
    messenger.clear()
    fn.clock.ts = dt(2027, 2, 27)
    await fn.process_due()
    assert messenger.to(U) == []


async def test_notice_mode_followups_from_start(settings, cat, db, messenger):
    """CONSENT_MODE=notice: приветствие со строкой об оферте, дожимы — с /start; через 30 минут «не начал»."""
    fn = Funnel(settings, cat, db, messenger, clock=Clock(dt(2026, 11, 29, 14)))
    await fn.start(U, "user", "Аня", KEY)
    [w] = messenger.to(U)
    assert "Пользуясь ботом, ты принимаешь" in w["text"] and labels(w) == [["Начать тест"]]
    assert len(db.q("SELECT 1 FROM scheduled WHERE tg_id=?", (U,))) == 5
    messenger.clear()
    await tick(fn, 30)
    assert messenger.to(U)[0]["text"].startswith("Тест — 12 вопросов")


# ---------------------------------------------------------------- возврат, сбои, конец продаж


async def test_restart_mid_test_and_after(fn, messenger, db):
    await begin(fn)
    vals = answers_for(3, 3, 3, 0)                               # ничья трёх
    await answer(fn, db, vals[:3])
    old = mid(db)
    messenger.clear()
    await fn.start(U, "user", "Аня", KEY)                       # снова по ссылке посреди теста — тот же вопрос
    [q] = messenger.to(U)
    assert q["text"].startswith("<b>Вопрос 4 из 12</b>") and old in messenger.stripped
    await answer(fn, db, vals, start=3)
    messenger.clear()
    await fn.start(U, "user", "Аня", KEY)                       # ничья не выбрана — выбор ещё раз
    assert messenger.to(U)[0]["text"].startswith("<b>Вровень три типа")
    await fn.quiz_pick(U, KEY, "steklo", messenger.to(U)[0]["id"])
    messenger.clear()
    await fn.start(U, "user", "Аня", KEY)                       # тест пройден — результат ещё раз
    assert [m["type"] for m in messenger.to(U)] == ["text", "file", "text"]
    assert messenger.to(U)[0]["text"].startswith("<b>Твой тип — «Стекло»</b>")
    assert len(db.q("SELECT 1 FROM events WHERE tg_id=? AND event='quiz_type_steklo'", (U,))) == 1
    pay(db)
    messenger.clear()
    await fn.start(U, "user", "Аня", KEY)                       # купил — сразу платные файлы
    assert [m["type"] for m in messenger.to(U)] == ["file", "file", "file"]
    assert await fn.quiz_start(U, KEY) is None
    assert messenger.to(U)[-1]["text"].startswith("«Анти-слив планер 2027» у тебя уже есть")


async def test_edit_failure_falls_back_to_new_message(fn, messenger, db):
    await begin(fn)
    m = mid(db)
    messenger.edit_fails.add(m)
    await fn.quiz_answer(U, KEY, 0, 2, m)
    q = messenger.to(U)[-1]
    assert q["id"] != m and q["text"].startswith("<b>Вопрос 2 из 12</b>") and mid(db) == q["id"]


async def test_blocked_mid_test(fn, messenger, db):
    await begin(fn)
    messenger.blocked.add(U)
    await fn.quiz_answer(U, KEY, 0, 2, mid(db))
    assert db.is_blocked(U) and db.get_quiz(U, KEY)["step"] == 1


async def test_after_sale_until(make, messenger, db):
    fn = make()
    await begin(fn)
    late = make(dt(2027, 3, 1, 12))
    messenger.clear()
    await late.quiz_answer(U, KEY, 0, 2, mid(db))
    await late.quiz_start(U, KEY)
    assert [m["text"] for m in messenger.to(U)] == ["Продажи «Анти-слив планера 2027» закрылись 28 февраля."] * 2
    assert db.get_quiz(U, KEY)["step"] == 0


async def test_missing_pdf_still_diag_and_sale(fn, messenger, db, cat):
    cat.get(KEY).lead_magnet.path.unlink()
    await begin(fn)
    await answer(fn, db, answers_for(3, 5, 2, 1))
    assert [m["type"] for m in messenger.to(U)[-2:]] == ["text", "text"]
    assert messenger.to(U)[-1]["text"].startswith(OFFER_HEAD)


# ---------------------------------------------------------------- продукт без quiz и три продукта в одном боте


async def test_product_without_quiz_works_as_before(fn, messenger, db, cat):
    cat.get(KEY).quiz = None
    await fn.start(U, "user", "Аня", KEY)
    [w] = messenger.to(U)
    assert w["text"].startswith("Держи бесплатный самотест «Почему я сливаюсь» — 12 вопросов 👇")
    assert labels(w) == [["Получить файл"]] and cbs(w) == ["get:plan2027"]
    await fn.consent_given(U, KEY)
    f1 = messenger.to(U)[-1]
    assert f1["type"] == "file" and labels(f1) == [[f"Полная версия — {PRICE}"]]
    messenger.clear()
    await tick(fn, 30)
    [d] = messenger.to(U)
    assert d["text"].startswith("Ну что, какой тип вышел? 👇")                 # запасной text + buttons: types
    assert labels(d)[:2] == [["Разгон", "Туман"], ["Стекло", "Тишина"]]
    assert db.get_quiz(U, KEY) is None
    await fn.handle_text(U, "u", "Аня", "да")                                    # без теста «да» — обычный текст
    assert messenger.to(U)[-1]["text"].startswith("Привет! Бесплатные файлы")


async def test_course_by_link_has_no_quiz(fn, messenger, db):
    """Гайд (22.12.2026): подарок — промпт 1 текстом без кнопок → через 15 мин вопрос с кнопками → не нажала
    за час — PDF, фраза и оффер с одной кнопкой «Оплатить» сразу в оплату → 5 дожимов. Самотеста нет."""
    await fn.start(U, "user", "Аня", "mama")
    f0, fp, fa = messenger.to(U)                            # урока в тестах нет — пояснение, промпт, «что после»
    assert f0["type"] == "text" and f0["text"].startswith("👇 Нажми на промпт ниже") and f0["kb"] == []
    assert fp["text"].startswith("<pre>") and not any("1 990" in x["text"] for x in (f0, fp, fa))
    messenger.clear()
    await tick(fn, 1)
    assert messenger.to(U) == []
    await tick(fn, 15)
    [q] = messenger.to(U)
    assert len(q["kb"]) == 3 and all(b.callback.startswith("pq:mama:") for row in q["kb"] for b in row)
    messenger.clear()
    await tick(fn, 60)
    m = messenger.to(U)
    assert m[0]["type"] == "file" and m[0]["file"] == "3_промпта_бесплатно.pdf"
    o = m[-1]
    assert o["text"].startswith("До Нового года — свои деньги") and rub(1990) in o["text"]
    assert labels(o) == [[f"Оплатить — {rub(1990)}"]] and "/pay/" in o["kb"][0][0].url
    jobs = db.q("SELECT step FROM scheduled WHERE tg_id=? AND product_key='mama' AND kind='followup'", (U,))
    assert [r["step"] for r in jobs] == [0, 1, 2, 3, 4]
    messenger.clear()
    await tick(fn, 1440)
    [d] = messenger.to(U)
    assert d["text"].startswith("Под тем роликом")
    assert labels(d) == [[f"Оплатить — {rub(1990)}"], ["Не напоминать"]]
    assert db.get_quiz(U, "mama") is None and await fn.quiz_start(U, "mama") is None


async def test_inactive_slogi_coming_soon(fn, messenger, db):
    fn.catalog.get("slogi").active = False   # в боевом конфиге включён с 01.12.2026; проверяем «скоро будет»
    await fn.start(U, "user", "Аня", "slogi")
    [m] = messenger.to(U)
    assert m["text"] == "Скоро будет! «Слоги без слёз» мы как раз доделываем — загляни сюда чуть позже."
    assert m["kb"] == [] and db.q("SELECT 1 FROM scheduled") == [] and db.get_quiz(U, "slogi") is None


@pytest.mark.parametrize("word,expect", [
    ("АНТИСЛИВ", ("«Думаете, мы будем этим пользоваться?»", "qs:plan2027")), ("антислив", ("«Думаете, мы будем этим пользоваться?»", "qs:plan2027")),
    ("Анти-слив!", ("«Думаете, мы будем этим пользоваться?»", "qs:plan2027")),
    ("СТАРТ", ("👇 Нажми на промпт ниже", None)), ("старт", ("👇 Нажми на промпт ниже", None)),
])
async def test_code_words_open_own_funnel(fn, messenger, word, expect):
    await fn.handle_text(U, "user", "Аня", word)
    m = messenger.to(U)[0]
    if m["type"] == "file":
        assert expect[0] in m["caption"] and cbs(m) == []
        return
    assert expect[0] in m["text"][:80] and cbs(m) == ([expect[1]] if expect[1] else [])


async def test_planner_quiz_does_not_disturb_course(fn, messenger, db):
    """Один человек пришёл по обеим ссылкам: тест планера идёт своим ходом, воронка курса — своим."""
    fn.catalog.get("mama").pre_question = None   # цепочка гайда без вопроса: оффер через 30 с
    await begin(fn)
    vals = answers_for(3, 5, 1, 2)                               # 4-й ответ — «да» словом
    await answer(fn, db, vals[:3])
    await fn.start(U, "user", "Аня", "mama")
    assert messenger.to(U)[-1]["caption"].startswith("Держи подарок") and cbs(messenger.to(U)[-1]) == []
    await tick(fn, 1)
    assert messenger.to(U)[-1]["text"].startswith("До Нового года — свои деньги")
    assert db.get_quiz(U, KEY)["step"] == 3 and db.get_quiz(U, "mama") is None
    await fn.handle_text(U, "user", "Аня", "да")                 # «да» — ответ в тест планера, курс не трогает
    assert db.get_quiz(U, KEY)["answers"] == "".join(map(str, vals[:4]))
    messenger.clear()
    await tick(fn, 30)
    got = {m["text"].split("\n")[0]: m for m in messenger.to(U)}
    assert set(got) == {"Ты остановился на вопросе 5 из 12 — осталось чуть-чуть 👇"}
    pay(db, key="mama")                                           # купил курс — тест планера продолжается
    await answer(fn, db, vals, start=4)
    assert db.get_quiz(U, KEY)["result"] == "tuman"
    assert messenger.to(U)[-1]["text"].startswith(OFFER_HEAD)
    messenger.clear()
    await tick(fn, 24 * 60)
    assert [m["text"][:20] for m in messenger.to(U)] == [visible(fn.followup_text(
        fn.catalog.get(KEY), fn.catalog.get(KEY).followups[1]))[:20]]   # гайд куплен — его напоминания нет, планеру — №2


# ---------------------------------------------------------------- лимиты Telegram и HTML


async def test_telegram_limits_and_html(fn, cat, messenger, db, settings):
    plan = cat.get(KEY)
    q = plan.quiz
    texts: list[str] = []
    await fn.start(U, "user", "Аня", KEY)
    texts.append(messenger.to(U)[0]["text"])
    settings.consent_mode = "notice"
    await fn.start(U + 1, "user", "Аня", KEY)
    texts.append(messenger.to(U + 1)[0]["text"])
    texts += [fn.quiz_question_text(plan, i) for i in range(q.total)]
    rows = []
    for t in TYPES:
        rows.append({"answers": "".join(map(str, answers_for(*[6 if x == t else 1 for x in TYPES]))), "result": t, "tie": None})
        for o in TYPES:
            if o != t:
                rows.append({"answers": "".join(map(str, answers_for(*[4 if x in (t, o) else 0 for x in TYPES]))),
                             "result": t, "tie": ",".join(x for x in TYPES if x in (t, o))})
    rows.append({"answers": "0" * 12, "result": "tuman", "tie": None})
    texts += [fn.quiz_diag_text(plan, r) for r in rows]
    texts += [fn.quiz_tie_text(plan, r)[0] for r in rows if r["tie"]]
    texts += [fn.quiz_tie_text(plan, {"answers": "".join(map(str, answers_for(6, 6, 6, 6))), "tie": ",".join(TYPES)})[0]]
    texts += [fn.quiz_offer_text(plan, t) for t in TYPES]
    fu = plan.followups[0]
    for ts in (dt(2026, 11, 29, 14), dt(2027, 1, 20, 12), dt(2027, 2, 25, 12)):   # с 21.02 — строка о конце продаж
        fn.clock.ts = ts
        texts += [fn.followup_text(plan, fu, fu.by_quiz[s], n=12, total=12) for s in fu.by_quiz]
    for t in texts:
        assert utf16_len(visible(t)) <= TG_MAX_TEXT, t[:60]
        assert not tg_html_errors(t), (tg_html_errors(t), t[:80])
        assert not re.findall(r"\{[a-z_]+\}", t), t[:80]
        low = visible(t).lower()
        assert not re.search(r"(?<![а-яё])(вы|вас|вам|ваш\w*|вами)(?![а-яё])", low), t[:80]
        for bad in ("гарантируем результат", "заработ", "осталось мест", "только сегодня", "успей", "чаще всего"):
            assert bad not in low, (bad, t[:80])
    caption = fn.qtext(plan, "pdf_caption")
    assert caption == PDF_CAPTION and utf16_len(caption) <= TG_MAX_CAPTION and not tg_html_errors(caption)
    for name in ("quiz_toast_stale", "quiz_toast_here", "quiz_toast_done"):   # answerCallbackQuery: до 200 знаков
        assert 0 < utf16_len(fn.common(name, type="Тишина")) <= 200
    long_key = "k" * 32                                           # самый длинный ключ продукта — 32 символа
    calls = [f"q:{long_key}:{q.total - 1}:{max(a.value for a in q.answers)}", f"qs:{long_key}",
             f"qt:{long_key}:{'t' * 16}"]
    calls += [c for i in range(q.total) for row in fn.quiz_keyboard(plan, i) for c in [b.callback for b in row]]
    assert max(len(c.encode()) for c in calls) <= TG_MAX_CALLBACK
    assert all(len(row) == 3 for i in range(q.total) for row in fn.quiz_keyboard(plan, i))   # одна строка кнопок


# ---------------------------------------------------------------- /stats


async def test_stats_quiz(fn, messenger, db):
    for i, scores in enumerate([(3, 5, 2, 1), (6, 0, 0, 0), (1, 1, 1, 1)]):
        await begin(fn, U + i)
        await answer(fn, db, answers_for(*scores), uid=U + i)
    await begin(fn, U + 3)
    await answer(fn, db, answers_for(4, 4, 0, 0), uid=U + 3)      # ничья, ещё не выбрал
    await begin(fn, U + 4)
    await answer(fn, db, [1, 1], uid=U + 4)                       # бросил
    await begin(fn, U + 5)
    await answer(fn, db, answers_for(0, 0, 4, 4), uid=U + 5)
    await fn.quiz_pick(U + 5, KEY, "tishina", mid(db, U + 5))
    pay(db, U)                                                    # прошёл и оплатил
    pay(db, U + 4)                                                # оплатил, не пройдя тест, — не в конверсии теста
    s = fn.stats_text()
    assert "  Самотест в боте: начали 6, прошли 5 (83%), бросили 1" in s
    assert ("  Типы по итогам теста (людей): Разгон — 1, Туман — 2, Стекло — 0, Тишина — 1; из них «везде ≤ 2»: 1; "
            "ничья → выбрали сами: 1, ещё не выбрали: 1") in s
    assert "  Конверсия «прошёл тест → оплатил»: 1 из 5 (20.0%)" in s


async def test_stats_without_quiz_product(fn):
    s = fn.stats_text()
    mama = s.split("гайд «20 форматов» (mama)")[1].split("\n\n")[0]
    assert "Самотест" not in mama


# ---------------------------------------------------------------- проверки конфига (механика общая)

QUIZ_YAML = TEST_YAML.replace(
    '    texts: {welcome: "Привет, планер"}\n    followups:\n      - {delay_minutes: 20, text: "Дожим планер"}',
    '    texts: {welcome: "Привет, планер", type_a_diag: "Диагноз А", type_a_offer: "Оффер А",\n'
    '            type_b_diag: "Диагноз Б", type_b_offer: "Оффер Б", type_buy: "{title} — {price}"}\n'
    '    types: [{key: a, button: "Альфа"}, {key: b, button: "Бета"}]\n'
    '    quiz:\n'
    '      intro: "Тест"\n'
    '      answers: [{value: 0, button: "Нет", words: [нет]}, {value: 2, button: "Да", words: [да]}]\n'
    '      blocks: [{letter: "1", type: a, portrait: "Ты А"}, {letter: "2", type: b, portrait: "Ты Б"}]\n'
    '      questions: [{block: "1", text: "Вопрос один"}, {block: "2", text: "Вопрос два"}]\n'
    '      low_max: 0\n'
    '      low_type: b\n'
    '    followups:\n'
    '      - delay_minutes: 20\n'
    '        by_quiz: {not_started: "Не начал", in_progress: "На {n} из {total}", done: "Прошёл"}')


def _load(tmp_path, text):
    p = tmp_path / "p.yaml"
    p.write_text(text, encoding="utf-8")
    return load_catalog(p, tmp_path)


def test_config_generic_quiz(tmp_path):
    cat = _load(tmp_path, QUIZ_YAML)
    q = cat.get("plan2027").quiz
    assert q.total == 2 and [b.type_key for b in q.blocks] == ["a", "b"] and q.answer_by_word("ДА!").value == 2
    assert cat.get("plan2027").followups[0].by_quiz["in_progress"] == "На {n} из {total}"
    assert cat.get("mama").quiz is None


async def test_generic_quiz_runs(tmp_path, settings, db, messenger):
    for name in ("mama_lead", "mama_paid", "plan_lead", "plan_paid", "slogi_lead", "slogi_paid"):
        (tmp_path / "files").mkdir(exist_ok=True)
        (tmp_path / "files" / f"{name}.pdf").write_bytes(b"%PDF-1.4 test")
    cat = _load(tmp_path, QUIZ_YAML)
    fn = Funnel(settings, cat, db, messenger, clock=Clock(dt(2026, 11, 29, 14)))
    await fn.start(U, "u", "Аня", "plan2027")
    await fn.quiz_start(U, "plan2027")
    assert labels(messenger.to(U)[-1]) == [["Нет", "Да"]]
    await fn.quiz_answer(U, "plan2027", 0, 2, db.get_quiz(U, "plan2027")["msg_id"])
    await fn.handle_text(U, "u", "Аня", "нет")
    diag, pdf, sale = messenger.to(U)[-3:]
    assert diag["text"].startswith("<b>Твой тип — «Альфа»</b>\nАльфа 2 · Бета 0\n\nДиагноз А")
    assert pdf["file"] == "Лид планер.pdf" and sale["text"] == f"Оффер А\n\nПланер — {PRICE}"


@pytest.mark.parametrize("old,new", [
    ('type: b, portrait', 'type: zz, portrait'),                                 # тип блока не из types
    ('type_b_offer: "Оффер Б"', 'type_b_x: "Оффер Б"'),                           # нет type_*_offer
    ('portrait: "Ты Б"', 'portrait: ""'),                                         # нет портрета (нужен при ничьей)
    ('{block: "2", text: "Вопрос два"}', '{block: "9", text: "Вопрос два"}'),     # вопрос из неизвестного блока
    ('{block: "2", text: "Вопрос два"}', '{block: "1", text: "Вопрос два"}'),     # в блоке нет вопросов
    ('words: [да]', 'words: [старт]'),                                            # слово ответа = кодовое слово
    ('words: [да]', 'words: [альфа]'),                                            # слово ответа = название типа
    ('words: [да]', 'words: [нет]'),                                              # одно слово у двух ответов
    ('{value: 2, button: "Да"', '{value: 0, button: "Да"'),                       # баллы повторяются
    ('low_type: b', 'low_type: zz'),                                              # «везде ≤» — неизвестный тип
    ('      low_type: b\n', ''),                                                  # low_max без low_type
    ('done: "Прошёл"}', 'done: ""}'),                                             # пустой вариант дожима
    ('in_progress: "На {n} из {total}", ', ''),                                   # нет варианта дожима
    ('intro: "Тест"', 'intro: ""'),                                               # нет приветствия
])
def test_config_rejects_bad_quiz(tmp_path, old, new):
    assert old in QUIZ_YAML
    with pytest.raises(ConfigError):
        _load(tmp_path, QUIZ_YAML.replace(old, new))


def test_config_by_quiz_without_quiz_needs_text(tmp_path):
    bad = QUIZ_YAML.replace("    quiz:\n", "    quiz_off:\n")
    with pytest.raises(ConfigError):
        _load(tmp_path, bad)


def _card_funnel(root, click, db, messenger):
    shutil.copytree(ROOT / "files" / "plan2027" / "cards", root / "files" / "plan2027" / "cards")
    cat2 = load_catalog(ROOT / "products.yaml", root)
    cat2.get(KEY).quiz.texts.pop("btn_next", None)   # здесь проверяем карточку и выдачу подряд
    assert all(t.card and t.card.exists for t in cat2.get(KEY).types)
    return Funnel(click, cat2, db, messenger, clock=Clock(dt(2026, 11, 29, 14)))


async def test_type_card_and_diagnosis_in_one_message(root, click, db, messenger):
    """01.12: итог теста — одно сообщение: карточка «Твой тип срыва — …» и диагноз подписью под ней.
    Сообщение с последним вопросом убрано; дальше PDF и продажа."""
    f = _card_funnel(root, click, db, messenger)
    await begin(f)
    qmid = db.get_quiz(U, KEY)["msg_id"]
    await answer(f, db, answers_for(1, 5, 2, 1))
    kinds = [x["type"] for x in messenger.to(U)]
    assert kinds == ["text", "photo", "file", "text"], kinds   # приветствие, карточка с диагнозом, PDF, продажа
    photo = messenger.to(U)[1]
    row = db.get_quiz(U, KEY)
    assert photo["file"] == f"type_{row['result']}.png"
    assert photo["text"] == f.quiz_diag_text(f.catalog.get(KEY), row)       # диагноз целиком — в подписи
    assert "Твой тип" in photo["text"] and "Сделай сегодня" in photo["text"]
    assert qmid in messenger.deleted and row["msg_id"] is None
    assert not any("Вопрос" in (x.get("text") or "") for x in messenger.to(U))


async def test_card_result_question_not_deleted_then_buttons_removed(root, click, db, messenger):
    f = _card_funnel(root, click, db, messenger)
    await begin(f)
    qmid = db.get_quiz(U, KEY)["msg_id"]
    messenger.delete_fails.add(qmid)
    await answer(f, db, answers_for(1, 5, 2, 1))
    assert qmid in messenger.stripped and [x["type"] for x in messenger.to(U)][-3:] == ["photo", "file", "text"]


async def test_too_long_diagnosis_falls_back_to_text_then_card(root, click, db, messenger, monkeypatch):
    """Подпись к фото — до 1024 знаков: не влезло — как раньше, диагноз текстом в сообщении теста, карточка следом."""
    import app.funnel as fm
    monkeypatch.setattr(fm, "TG_CAPTION_MAX", 50)
    f = _card_funnel(root, click, db, messenger)
    await begin(f)
    await answer(f, db, answers_for(1, 5, 2, 1))
    kinds = [x["type"] for x in messenger.to(U)]
    assert kinds == ["text", "text", "photo", "file", "text"], kinds
    assert "Твой тип" in messenger.to(U)[1]["text"] and not messenger.deleted


def test_every_type_diagnosis_fits_photo_caption(root, click, db, messenger):
    """Реальные тексты всех 4 типов (с пометками «везде ≤ 2» и «два типа») влезают в подпись к фото."""
    from app.funnel import TG_CAPTION_MAX, caption_len
    f = _card_funnel(root, click, db, messenger)
    p = f.catalog.get(KEY)
    keys = [t.key for t in p.types]
    for t in keys:
        other = next(k for k in keys if k != t)
        for answers, tie in (("2" * 12, None), ("0" * 12, None), ("2" * 12, f"{t},{other}")):
            row = {"result": t, "answers": answers, "tie": tie}
            assert caption_len(f.quiz_diag_text(p, row)) <= TG_CAPTION_MAX, (t, tie)


def test_lead_and_paid_files_have_covers():
    cat2 = load_catalog(ROOT / "products.yaml", ROOT)
    p = cat2.get(KEY)
    for spec in [p.lead_magnet, p.paid, p.paid_extra[0]]:
        assert spec.thumb and spec.thumb.is_file() and spec.thumb.stat().st_size < 200_000


# ---------------------------------------------------------------- 05.12.2026: обложка теста и продажа по шагам


def _step_funnel(root, click, db, messenger, cover: bool = True):
    """Настоящий products.yaml как есть: с обложкой теста и кнопкой шага под PDF (btn_next)."""
    if cover:
        (root / "files" / "plan2027").mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / "files" / "plan2027" / "quiz_cover.jpg", root / "files" / "plan2027" / "quiz_cover.jpg")
    cat2 = load_catalog(ROOT / "products.yaml", root)
    return Funnel(click, cat2, db, messenger, clock=Clock(dt(2026, 11, 29, 14)))


async def test_quiz_intro_with_cover_photo(root, click, db, messenger):
    fn = _step_funnel(root, click, db, messenger)
    await fn.start(U, "user", "Аня", KEY)
    [w] = messenger.to(U)
    assert w["type"] == "photo" and w["file"] == "quiz_cover.jpg"
    assert w["text"].startswith(INTRO) and cbs(w) == ["qs:plan2027"]


async def test_quiz_intro_without_cover_file_is_text(root, click, db, messenger):
    fn = _step_funnel(root, click, db, messenger, cover=False)
    await fn.start(U, "user", "Аня", KEY)
    [w] = messenger.to(U)
    assert w["type"] == "text" and w["text"].startswith(INTRO)


async def test_result_then_step_button_then_offer(root, click, db, messenger):
    """Тип → PDF с кнопкой «Как не слиться в этот раз» → продажа только по нажатию."""
    fn = _step_funnel(root, click, db, messenger, cover=False)
    await begin(fn)
    await answer(fn, db, answers_for(3, 5, 2, 1))
    msgs = messenger.to(U)
    assert [m["type"] for m in msgs][-2:] == ["text", "file"]          # диагноз и PDF, продажи пока нет
    pdf = msgs[-1]
    assert labels(pdf) == [["Как не слиться в этот раз 🎯"]] and cbs(pdf) == ["qo:plan2027"]
    assert "как не слиться в этот раз" in pdf["caption"] and "990" not in pdf["caption"]
    assert db.one("SELECT magnet_sent FROM leads WHERE tg_id=?", (U,))["magnet_sent"] == 1

    await fn.quiz_offer(U, KEY, None)
    sale = messenger.to(U)[-1]
    assert sale["text"].startswith(OFFER_HEAD) and sale["text"].endswith(BUY_END)
    assert labels(sale) == [["Посмотреть, что внутри"], [f"Оплатить — {PRICE}"]]
    assert db.has_event(U, KEY, "quiz_next")


async def test_step_button_before_result_does_nothing(root, click, db, messenger):
    fn = _step_funnel(root, click, db, messenger, cover=False)
    await begin(fn)
    n = len(messenger.to(U))
    await fn.quiz_offer(U, KEY, None)
    assert len(messenger.to(U)) == n


async def test_step_button_after_purchase_no_offer(root, click, db, messenger):
    fn = _step_funnel(root, click, db, messenger, cover=False)
    await begin(fn)
    await answer(fn, db, answers_for(3, 5, 2, 1))
    pay(db)
    n = len(messenger.to(U))
    await fn.quiz_offer(U, KEY, None)
    assert all("Оплатить" not in str(labels(m)) for m in messenger.to(U)[n:])
