"""Ставка №1 Коуча (21.12.2026) на боевом products.yaml: подарок → через 10 мин вопрос с 3 кнопками →
по нажатию ответ под кнопку и сразу оффер Ж3; не нажала за час — оффер как раньше. Дожимы, цена и ЮKassa те же.
Тексты вопроса пока заглушки. Запуск с выводом: pytest -s tests/test_walk_mama_v4.py"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

from app.config import ConfigError, load_catalog
from app.funnel import Funnel
from conftest import MSK, Clock
from tests.test_walk_mama_v3 import PAY, buttons, show

ROOT = Path(__file__).resolve().parent.parent
U = 777
TEST_TG = 401740389          # bot.stats_exclude — тестовый аккаунт Владимира


@pytest.fixture
def clock():
    return Clock(datetime(2026, 12, 22, 12, 0, tzinfo=MSK).timestamp())   # 22.12, 12:00 МСК


@pytest.fixture
def fn(tmp_path, settings, db, messenger, clock):
    cat = load_catalog(ROOT / "products.yaml", tmp_path)
    p = cat.get("mama")
    for s in [p.lead_magnet, p.paid, p.video, *p.case_photos, *[f.photo for f in p.followups if f.photo]]:
        s.path.parent.mkdir(parents=True, exist_ok=True)
        s.path.write_bytes(b"x")
    return Funnel(settings, cat, db, messenger, clock=clock)


async def tick(fn, minutes):
    fn.clock.advance(minutes=minutes)
    await fn.process_due()
    await fn.drain()


def is_offer(m):
    return m["type"] == "text" and m["text"].startswith("До Нового года — свои деньги") and buttons(m) == [[PAY]]


async def gift(fn, messenger, tg=U):
    await fn.start(tg, "anna", "Анна", "mama-a")
    assert [x["type"] for x in messenger.to(tg)] == ["video", "file"]
    messenger.clear()


async def test_question_then_answer_then_offer(fn, messenger, db):
    pq = fn.catalog.get("mama").pre_question
    assert pq and pq.delay_sec == 600 and pq.timeout_sec == 3600 and len(pq.buttons) == 3
    await gift(fn, messenger)
    await tick(fn, 9)
    assert messenger.to(U) == []                                  # 9 мин — ни вопроса, ни оффера
    await tick(fn, 1)
    [q] = messenger.to(U)
    show("1. Через 10 мин — вопрос", [q])
    assert q["text"] == pq.text and buttons(q) == [[b.label] for b in pq.buttons]
    assert [b.callback for row in q["kb"] for b in row] == ["pq:mama:0", "pq:mama:1", "pq:mama:2"]

    messenger.clear()
    await fn.pre_answer(U, "mama", 1, q["id"])
    m = messenger.to(U)
    show("2. Нажала кнопку 2 — ответ и сразу оффер", m)
    assert m[0]["text"].startswith("У моего аккаунта без лица в день выхода ролика было 31 подписчик, рекламы нет.")
    assert "С одного ролика — почти 1 400 просмотров, и больше 20 человек сами написали «ГАЙД»." in m[0]["text"]
    assert "{" not in m[0]["text"] and m[0]["text"].endswith("Вот что внутри 👇")
    assert is_offer(m[-1]) and q["kb"] == []                     # у вопроса кнопки убраны
    assert db.has_event(U, "mama", "question_answer_1")

    messenger.clear()
    await fn.pre_answer(U, "mama", 0, q["id"])                    # второе нажатие — ничего
    await tick(fn, 61)                                            # страховочный оффер отменён
    assert messenger.to(U) == []
    await tick(fn, 1440)                                          # дожим №1 — как раньше
    [d] = messenger.to(U)
    assert buttons(d) == [[PAY], ["Не напоминать"]]


async def test_no_answer_offer_after_hour(fn, messenger):
    await gift(fn, messenger)
    await tick(fn, 10)
    assert len(messenger.to(U)) == 1                              # вопрос
    messenger.clear()
    await tick(fn, 59)
    assert messenger.to(U) == []
    await tick(fn, 1)
    m = messenger.to(U)
    show("Не нажала за час — страховка и оффер", m)
    assert m[0]["text"].startswith("Промпт 1 уже попробовала?") and is_offer(m[-1])
    messenger.clear()
    await fn.pre_answer(U, "mama", 0)                             # нажала потом — ответ и оффер ещё раз
    assert is_offer(messenger.to(U)[-1])


async def test_pdf_button_before_question_skips_it(fn, messenger):
    await gift(fn, messenger)
    await tick(fn, 3)
    await fn.start(U, "anna", "Анна", "mama-pdf")                 # кнопка в конце PDF
    assert is_offer(messenger.to(U)[-1])
    messenger.clear()
    await tick(fn, 10)
    await tick(fn, 70)
    assert messenger.to(U) == []                                  # оффер уже был — вопрос не шлём


async def test_pdf_button_after_question_no_second_offer(fn, messenger):
    await gift(fn, messenger)
    await tick(fn, 10)
    messenger.clear()
    await fn.start(U, "anna", "Анна", "mama-pdf")
    assert is_offer(messenger.to(U)[-1])
    messenger.clear()
    await tick(fn, 61)
    assert messenger.to(U) == []                                  # страховочный оффер не нужен


async def test_stats_question_line_and_test_accounts_excluded(fn, messenger):
    await gift(fn, messenger)
    await gift(fn, messenger, TEST_TG)
    await tick(fn, 10)
    await fn.pre_answer(U, "mama", 2)
    await fn.pre_answer(TEST_TG, "mama", 2)
    s = fn.stats_text()
    print("\n" + s)
    labels = [b.label for b in fn.catalog.get("mama").pre_question.buttons]
    assert ("Шаги (людей, всё время / 7 дней): подарок 1 / 1 → оффер 1 / 1 → нажали «Оплатить» 0 / 0 "
            "→ оплатили 0 / 0") in s
    assert (f"Вопрос перед оффером (всё время, людей): показан 1 → нажали 1 («{labels[0]}» 0, «{labels[1]}» 0, "
            f"«{labels[2]}» 1) → оффер 1 → нажали «Оплатить» 0 → оплатили 0") in s


def test_pre_question_config_checks(tmp_path):
    base = (ROOT / "products.yaml").read_text(encoding="utf-8")
    bad = base.replace("      timeout_sec: 3600\n", "      timeout_sec: 10\n", 1)
    (tmp_path / "p.yaml").write_text(bad, encoding="utf-8")
    with pytest.raises(ConfigError, match="timeout_sec"):
        load_catalog(tmp_path / "p.yaml", tmp_path)


def test_podp_declension():
    from app.config import PreQuestion, PreQuestionButton
    for n, word in ((31, "31 подписчик"), (22, "22 подписчика"), (11, "11 подписчиков"), (105, "105 подписчиков")):
        pq = PreQuestion(text="x", buttons=[PreQuestionButton("a", "b")], case={"podp": str(n)})
        assert Funnel.pq_text(pq, "было {podp}.") == f"было {word}."
