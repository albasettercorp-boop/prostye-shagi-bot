"""Цепочка гайда 22.12.2026 (Формула 1) на боевом products.yaml: /start → урок + промпт 1 текстом (нажала —
скопировался) → через 15 мин вопрос с 3 кнопками → нажала: PDF с 3 промптами, ответ под кнопку, оффер Ж3;
промолчала час: PDF, фраза, оффер. Дожимы, цена и ЮKassa — как были. С выводом: pytest -s tests/test_walk_mama_v4.py"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

from app.config import ConfigError, PreQuestion, PreQuestionButton, load_catalog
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


def is_pdf(m):
    return m["type"] == "file" and m["file"] == "3_промпта_бесплатно.pdf"


async def gift(fn, messenger, tg=U):
    await fn.start(tg, "anna", "Анна", "mama-a")
    m = messenger.to(tg)
    assert [x["type"] for x in m] == ["video", "text", "text", "text"]   # урок, пояснение, промпт, «что после»; PDF нет
    messenger.clear()
    return m


async def test_gift_is_lesson_and_prompt_text(fn, messenger, db):
    pq = fn.catalog.get("mama").pre_question
    assert pq.delay_sec == 900 and pq.timeout_sec == 3600 and len(pq.buttons) == 3 and pq.gift_prompt
    m = await gift(fn, messenger)
    show("1. Сразу — урок и промпт 1 текстом", m)
    assert m[0]["text"].startswith("Держи подарок 🎁") and "Следующим сообщением — короткий промпт" in m[0]["text"]
    intro, pr, after = m[1], m[2], m[3]
    assert intro["text"].startswith("Нажми на текст ниже") and intro["kb"] == [] and "<pre>" not in intro["text"]
    assert pr["text"].startswith("<pre>") and pr["text"].endswith("</pre>")          # в сообщении только промпт
    raw = pq.gift_prompt.strip()
    if len(raw) <= 256:
        assert [[b.copy for b in row] for row in pr["kb"]] == [[raw]]               # кнопка «Скопировать промпт»
    else:
        assert pr["kb"] == []
    assert after["text"].startswith("Нейросеть задаст 3 вопроса") and after["text"].endswith("спрошу, что получилось.")
    assert all(len(x["text"]) < 4096 for x in m[1:])
    assert db.has_event(U, "mama", "gift")


async def test_answer_then_pdf_answer_offer(fn, messenger, db):
    pq = fn.catalog.get("mama").pre_question
    await gift(fn, messenger)
    await tick(fn, 14)
    assert messenger.to(U) == []                                  # 14 мин — ни вопроса, ни оффера
    await tick(fn, 1)
    [q] = messenger.to(U)
    show("2. Через 15 мин — вопрос", [q])
    assert q["text"] == pq.text and buttons(q) == [[b.label] for b in pq.buttons]
    assert [b.callback for row in q["kb"] for b in row] == ["pq:mama:0", "pq:mama:1", "pq:mama:2"]

    for idx in range(3):                                          # каждая кнопка — у своего человека
        tg = 1000 + idx
        await gift(fn, messenger, tg)
        await tick(fn, 15)
        [qq] = messenger.to(tg)
        messenger.clear()
        await fn.pre_answer(tg, "mama", idx, qq["id"])
        m = messenger.to(tg)
        show(f"3.{idx + 1}. Нажала «{pq.buttons[idx].label}» — PDF, ответ, оффер", m)
        assert is_pdf(m[0]) and m[0]["caption"].startswith("Здесь 3 промпта подарка. Первый — полное «Вскрытие»")
        assert m[1]["text"] == pq.buttons[idx].answer and m[1]["text"].endswith("👇")
        assert is_offer(m[-1]) and qq["kb"] == []                 # у вопроса кнопки убраны
        assert db.has_event(tg, "mama", f"question_answer_{idx}")
        messenger.clear()

    await fn.pre_answer(U, "mama", 1, q["id"])
    assert is_offer(messenger.to(U)[-1])
    messenger.clear()
    await fn.pre_answer(U, "mama", 0, q["id"])                    # второе нажатие — ничего
    await tick(fn, 61)                                            # страховочный оффер отменён
    assert messenger.to(U) == []
    await tick(fn, 1440)                                          # дожим №1 — как раньше
    [d] = messenger.to(U)
    assert buttons(d) == [[PAY], ["Не напоминать"]]


async def test_silent_hour_pdf_phrase_offer(fn, messenger, db):
    pq = fn.catalog.get("mama").pre_question
    await gift(fn, messenger)
    await tick(fn, 15)
    assert len(messenger.to(U)) == 1                              # вопрос
    messenger.clear()
    await tick(fn, 59)
    assert messenger.to(U) == []
    await tick(fn, 1)
    m = messenger.to(U)
    show("4. Промолчала час — PDF, фраза, оффер", m)
    assert is_pdf(m[0]) and m[1]["text"] == pq.timeout_text and is_offer(m[-1])
    assert db.has_event(U, "mama", "question_timeout")
    messenger.clear()
    await fn.pre_answer(U, "mama", 0)                             # нажала потом — ответ и оффер, PDF второй раз нет
    m = messenger.to(U)
    assert not any(is_pdf(x) for x in m) and is_offer(m[-1])


async def test_repeat_start_before_question_gets_pdf_and_offer(fn, messenger):
    await gift(fn, messenger)
    await tick(fn, 3)
    await fn.start(U, "anna", "Анна", "mama-a")                   # вернулась по ссылке ещё раз
    m = messenger.to(U)
    assert is_pdf(m[0]) and is_offer(m[-1])                       # обещанный PDF не теряется
    messenger.clear()
    await tick(fn, 15)
    await tick(fn, 70)
    assert messenger.to(U) == []                                  # оффер уже был — вопрос не шлём


async def test_pdf_button_after_question_no_second_offer(fn, messenger):
    await gift(fn, messenger)
    await tick(fn, 15)
    await fn.pre_answer(U, "mama", 0)
    messenger.clear()
    await fn.start(U, "anna", "Анна", "mama-pdf")                 # кнопка в конце PDF
    m = messenger.to(U)
    assert is_offer(m[-1]) and not any(is_pdf(x) for x in m)
    messenger.clear()
    await tick(fn, 61)
    assert messenger.to(U) == []


async def test_stats_question_line_and_test_accounts_excluded(fn, messenger):
    await gift(fn, messenger)
    await gift(fn, messenger, TEST_TG)
    await gift(fn, messenger, 555)
    await tick(fn, 15)
    await fn.pre_answer(U, "mama", 2)
    await fn.pre_answer(TEST_TG, "mama", 2)
    await tick(fn, 60)                                            # 555 промолчал
    s = fn.stats_text()
    print("\n" + s)
    labels = [b.label for b in fn.catalog.get("mama").pre_question.buttons]
    assert ("Шаги (людей, всё время / 7 дней): подарок 2 / 2 → оффер 2 / 2 → нажали «Оплатить» 0 / 0 "
            "→ оплатили 0 / 0") in s
    assert (f"Вопрос перед оффером (всё время, людей): показан 2 → нажали 1 («{labels[0]}» 0, «{labels[1]}» 0, "
            f"«{labels[2]}» 1), промолчали 1 → PDF 2 → оффер 2 → нажали «Оплатить» 0 → оплатили 0") in s


def test_podp_declension():
    for n, word in ((31, "31 подписчик"), (22, "22 подписчика"), (11, "11 подписчиков"), (105, "105 подписчиков")):
        pq = PreQuestion(text="x", buttons=[PreQuestionButton("a", "b")], case={"podp": str(n)})
        assert Funnel.pq_text(pq, "было {podp}.") == f"было {word}."


def test_pre_question_config_checks(tmp_path):
    base = (ROOT / "products.yaml").read_text(encoding="utf-8")
    for old, new, err in (("      timeout_sec: 3600\n", "      timeout_sec: 10\n", "timeout_sec"),
                          ("        {prompt}\n", "        без промпта\n", "prompt")):
        (tmp_path / "p.yaml").write_text(base.replace(old, new, 1), encoding="utf-8")
        with pytest.raises(ConfigError, match=err):
            load_catalog(tmp_path / "p.yaml", tmp_path)


async def test_prompt_page_mode_short_message_webapp_and_fallback(fn, messenger, db):
    """prompt_page (22.12, вариант «кнопка → страничка»): вместо полотна — короткий текст, кнопка мини-страницы
    /p/mama и запасная «показать промпт здесь»; страница отдаёт весь промпт и большую кнопку «Скопировать»."""
    from dataclasses import replace
    from aiohttp.test_utils import TestClient, TestServer
    from app.web import build_app
    p = fn.catalog.get("mama")
    p.pre_question = replace(p.pre_question, prompt_page="Промпт — по кнопке ниже 👇", prompt_page_title="Промпт 1")
    await fn.start(U, "anna", "Анна", "mama-a")
    m = messenger.to(U)
    mid = m[2]
    assert "<pre>" not in mid["text"] and mid["text"] == "Промпт — по кнопке ниже 👇"
    [[w], [fb]] = mid["kb"]
    assert w.web_app == "https://pay.example.ru/p/mama" and fb.callback == "pqp:mama"
    messenger.clear()
    await fn.send_prompt_block(U, "mama")
    [blk] = messenger.to(U)
    assert blk["text"] == f"<pre>{p.pre_question.gift_prompt.strip()}</pre>" and db.has_event(U, "mama", "prompt_copy")
    async with TestClient(TestServer(build_app(fn))) as c:
        r = await c.get("/p/mama")
        body = await r.text()
        assert r.status == 200 and "Скопировать промпт" in body and "ситуация покупателя самая узкая" in body
        assert (await c.get("/p/plan2027")).status == 404


async def test_prompt_fold_mode_counts_copy_presses(fn, messenger, db):
    """prompt_fold (Владимир 22.12): промпт свёрнутой цитатой + кнопка; нажатие засчитывается и бот шлёт блок для
    копии; в /stats — «нажали «Скопировать промпт»»."""
    from dataclasses import replace
    p = fn.catalog.get("mama")
    p.pre_question = replace(p.pre_question, prompt_fold="📋 Скопировать промпт", prompt_copy_toast="Коснись текста")
    await fn.start(U, "anna", "Анна", "mama-a")
    await fn.start(555, "b", "Б", "mama-a")
    mid = messenger.to(U)[2]
    assert mid["text"].startswith("<blockquote expandable>Ты — продуктовый стратег") and mid["text"].endswith("</blockquote>")
    [[b]] = mid["kb"]
    assert b.text == "📋 Скопировать промпт" and b.callback == "pqp:mama"
    messenger.clear()
    assert await fn.send_prompt_block(U, "mama") == "Коснись текста"
    [blk] = messenger.to(U)
    assert blk["text"].startswith("<pre>Ты — продуктовый стратег") and blk["kb"] == []
    s = fn.stats_text()
    assert "Промпт 1 (людей): всё время: получили 2 → нажали «Скопировать промпт» 1" in s


async def test_prompt_fold_short_prompt_copies_directly(fn, messenger):
    from dataclasses import replace
    p = fn.catalog.get("mama")
    p.pre_question = replace(p.pre_question, prompt_fold="📋 Скопировать промпт", gift_prompt="Ты — стратег. " * 10)
    await fn.start(U, "anna", "Анна", "mama-a")
    [[b]] = messenger.to(U)[2]["kb"]
    assert b.copy == p.pre_question.gift_prompt.strip() and b.callback is None
