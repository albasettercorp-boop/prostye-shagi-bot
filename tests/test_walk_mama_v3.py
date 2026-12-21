"""Сквозной проход короткой цепочки гайда на боевом products.yaml (20.12.2026): /start → подарок без кнопок →
через минуту оффер с одной кнопкой «Оплатить» сразу в оплату → 5 дожимов за 7 дней → /stats.
Запуск с выводом сообщений, как их увидит человек: pytest -s tests/test_walk_mama_v3.py"""
from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

import pytest

from app.config import load_catalog
from app.funnel import Funnel, rub
from conftest import MSK, Clock
from tests.test_funnel import pay

ROOT = Path(__file__).resolve().parent.parent
U = 777
PAY = f"Оплатить — {rub(1990)}"


def show(title, msgs):
    print(f"\n===== {title}")
    for m in msgs:
        body = m.get("text") or m.get("caption") or ""
        name = m.get("file") or m.get("files") or ""
        print(f"--- [{m['type']}] {name}\n{re.sub(r'<[^>]+>', '', body).strip()}")
        for row in m.get("kb") or []:
            print("   " + " | ".join(f"[{b.text}]" + (f" → {b.url.split('/pay/')[0]}/pay/…" if b.url else "")
                                     for b in row))


def p_album_none(fn):
    return fn.catalog.get("mama").preview_album is None


def buttons(m):
    return [[b.text for b in row] for row in m.get("kb") or []]


@pytest.fixture
def clock():
    return Clock(datetime(2026, 12, 20, 17, 0, tzinfo=MSK).timestamp())   # 20.12, 17:00 МСК


@pytest.fixture
def fn(tmp_path, settings, db, messenger, clock):
    cat = load_catalog(ROOT / "products.yaml", tmp_path)
    p = cat.get("mama")
    p.pre_question = None   # этот проход — цепочка без вопроса (оффер через 30 с); вопрос — test_walk_mama_v4.py
    specs = [p.lead_magnet, p.paid, p.video, *p.case_photos,
             *[f.photo for f in p.followups if f.photo]]
    for s in specs:
        s.path.parent.mkdir(parents=True, exist_ok=True)
        s.path.write_bytes(b"x")
    return Funnel(settings, cat, db, messenger, clock=clock)


async def tick(fn, minutes):
    fn.clock.advance(minutes=minutes)
    await fn.process_due()
    await fn.drain()


async def test_walk_buyer(fn, messenger, db):
    await fn.start(U, "anna", "Анна", "mama-test")
    m = messenger.to(U)
    show("1. /start по ссылке mama-test — подарок: урок и сразу под ним PDF", m)
    assert [x["type"] for x in m] == ["video", "file"]
    assert m[1]["file"] == "3_промпта_бесплатно.pdf" and m[1]["caption"].startswith("Держи подарок 🎁")
    assert "Сначала видео — как такие файлы продают без лица. Под ним 3 промпта" in m[1]["caption"]
    assert m[1]["caption"].rstrip().endswith("Через минуту пришлю, как на эту тему приходят первые заявки 👇")
    assert all(not x["kb"] for x in m)                                    # без кнопок
    assert db.q("SELECT 1 FROM events WHERE tg_id=? AND event='src:test'", (U,))

    messenger.clear()
    await tick(fn, 0.25)
    assert messenger.to(U) == []                                          # через 15 с оффера ещё нет
    await tick(fn, 0.25)
    m = messenger.to(U)
    show("2. Через 30 с — оффер", m)
    assert [x["type"] for x in m] == ["album", "text"]                   # 2 скрина кейса, оффер (страниц гайда нет)
    assert len(m[0]["files"]) == 2 and p_album_none(fn)
    o = m[1]
    assert o["text"].startswith("До Нового года — свои деньги") and "🎁 Первым 10" in o["text"]
    assert buttons(o) == [[PAY]] and "/pay/s.mama." in o["kb"][0][0].url  # сразу в оплату, без экрана и планера

    d = fn.open_pay_link(o["kb"][0][0].url.split("/pay/")[1])             # «Оплатить» → заказ на 1 990 ₽
    assert d.action == "redirect" and d.order.amount == 1990 and d.order.items == ["mama"]

    messenger.clear()                                                      # кнопка в конце PDF: t.me/…?start=mama-pdf
    await fn.start(U, "anna", "Анна", "mama-pdf")
    m = messenger.to(U)
    show("2б. Кнопка «Забрать гайд» в PDF → тот же оффер с оплатой", m)
    assert m[-1]["text"].startswith("До Нового года — свои деньги") and buttons(m[-1]) == [[PAY]]
    assert not any(x["type"] in ("video", "file") for x in m)            # подарок повторно не шлём
    assert db.q("SELECT 1 FROM events WHERE tg_id=? AND event='src:pdf'", (U,))

    messenger.clear()
    await pay(fn, "s", "mama", U)
    m = messenger.to(U)
    show("3. Оплата прошла", m)
    assert any(x.get("file") == "20 форматов мини-продуктов — гайд.pdf" for x in m)
    assert "пришли PDF сюда" in m[0]["text"]                               # первым 10 — проверка файла
    assert "планер" not in " ".join((x.get("text") or x.get("caption") or "") for x in m).lower()

    s = fn.stats_text()
    print("\n===== 4. /stats у админа\n" + s)
    assert ("Шаги (людей, всё время / 7 дней): подарок 1 / 1 → оффер 1 / 1 → нажали «Оплатить» 1 / 1 "
            "→ оплатили 1 / 1") in s
    assert "По дням подарка (подарок → оффер → нажали «Оплатить» → оплатили):\n    20.12: 1 → 1 → 1 → 1" in s

    messenger.clear()
    await tick(fn, 8 * 24 * 60)
    show("5. Неделя после покупки — дожимов нет", messenger.to(U))
    assert not any(x["type"] in ("text", "photo") and "гайд" in (x.get("text") or "") for x in messenger.to(U))


async def test_walk_no_buy_followups(fn, messenger, db):
    await fn.start(U, "anna", "Анна", "mama-a")
    await tick(fn, 1)
    messenger.clear()
    got = []
    for day, minutes in ((1, 1440), (2, 1440), (4, 2880), (5, 1440), (7, 2880)):
        await tick(fn, minutes)
        m = messenger.to(U)
        show(f"Дожим, день +{day}", m)
        assert len(m) == 1 and buttons(m[0]) == [[PAY], ["Не напоминать"]]
        assert m[0]["kb"][0][0].url and "/pay/s.mama." in m[0]["kb"][0][0].url
        got.append(m[0]["type"])
        messenger.clear()
    assert got == ["text", "text", "photo", "text", "text"]               # день +4 — таблица 20 форматов
    await tick(fn, 14 * 24 * 60)
    assert messenger.to(U) == []                                          # больше не пишем

    await fn.start(U, "anna", "Анна", "mama-a")
    m = messenger.to(U)
    show("Снова пришла по ссылке — сразу оффер", m)
    assert [x["type"] for x in m] == ["album", "text"] and buttons(m[-1]) == [[PAY]]


async def test_walk_old_v2_buttons(fn, messenger):
    """Кнопки из старых сообщений v2 («Посмотрела ✅», «Хочу гайд») ведут в тот же оффер с оплатой."""
    await fn.start(U, "anna", "Анна", "mama")
    messenger.clear()
    await fn.consent_given(U, "mama")
    assert buttons(messenger.to(U)[-1]) == [[PAY]]
    messenger.clear()
    await fn.show_pay_screen(U, "mama")
    assert buttons(messenger.to(U)[-1]) == [[PAY]]


def test_ny_evenings():
    from datetime import date
    from app.funnel import NY_DROP, ny_evenings
    assert ny_evenings(date(2026, 12, 20)) == "11 вечеров"
    assert ny_evenings(date(2026, 12, 10)) == "21 вечер"
    assert ny_evenings(date(2026, 12, 9)) == "22 вечера"
    assert ny_evenings(date(2026, 12, 28)) == "3 вечера"
    assert ny_evenings(date(2026, 12, 29)) == NY_DROP and ny_evenings(date(2027, 1, 3)) == NY_DROP


async def test_gift_without_lesson(fn, messenger):
    fn.catalog.get("mama").lesson = False
    await fn.start(U, "anna", "Анна", "mama")
    [f] = messenger.to(U)
    assert f["type"] == "file" and "видео" not in f["caption"]


async def test_buyer_message_forwarded_to_admin(fn, messenger):
    from conftest import ADMIN
    await fn.start(U, "anna", "Анна", "mama")
    await pay(fn, "s", "mama", U)
    messenger.clear()
    fn.catalog.get("mama").forward_buyer_messages = False
    await fn.handle_text(U, "anna", "Анна", "Моя тема — меню для ребёнка")
    assert messenger.to(ADMIN) == [] and messenger.to(U)[-1]["text"]   # выключено — обычный автоответ
    fn.catalog.get("mama").forward_buyer_messages = True
    messenger.clear()
    await fn.handle_text(U, "anna", "Анна", "Моя тема — <меню> для ребёнка")
    assert messenger.to(U) == []                                       # без автоответа
    [a] = messenger.to(ADMIN)
    show("Админу: сообщение покупателя", [a])
    assert "Анна @anna, id 777" in a["text"] and "&lt;меню&gt;" in a["text"] and "/reply 777" in a["text"]
    assert await fn.admin_reply("777 Бери «чек-лист»") == "Отправлено пользователю 777."
    assert messenger.to(U)[-1]["text"] == "Бери «чек-лист»"
    assert await fn.admin_reply("777") == "Формат: /reply <id> <текст>"
    messenger.clear()
    await fn.handle_text(U + 1, "x", "Икс", "привет")                 # не купил — как раньше, админу не идёт
    assert messenger.to(ADMIN) == []


async def test_buyer_pdf_and_stats(fn, messenger):
    from conftest import ADMIN
    await fn.start(U, "anna", "Анна", "mama")
    await pay(fn, "s", "mama", U)
    messenger.clear()
    await fn.buyer_file(U, "anna", "Анна", "вот мой чек-лист", is_pdf=True)   # сам файл пересылает слой aiogram
    [a] = messenger.to(ADMIN)
    show("Админу: подпись к пересланному PDF", [a])
    assert "Файл на проверку" in a["text"] and "id 777" in a["text"] and "Проверка: лист из 5 пунктов" in a["text"]
    assert messenger.to(U)[-1]["text"] == "Получила ✅ Посмотрю и отвечу здесь."
    await fn.admin_reply("777 Поправь обложку")
    assert "Проверка файла (первым 10): пригласили 1, файлов на проверку: 1, сообщений: 0, ответов: 1" in fn.stats_text()


async def test_first_10_then_bonus_disappears(fn, messenger, db):
    """После 10 настоящих оплат 🎁 пропадает из оффера, 11-й получает обычное «спасибо» без «пришли PDF»."""
    from app.funnel import rub as _rub
    for i in range(10):
        o = db.create_order(tg_id=5000 + i, product_key="mama", items=["mama"], kind="single", amount=1990,
                            base_amount=1990, is_test=False, now=fn.now())
        db.mark_paid(o.id, fn.now(), "1990.00", "0", "test")
    await fn.start(U, "anna", "Анна", "mama")
    await tick(fn, 1)
    o = messenger.to(U)[-1]
    assert "🎁" not in o["text"] and "🤝 Застрянешь" in o["text"] and _rub(1990) in o["text"]
    messenger.clear()
    await pay(fn, "s", "mama", U)
    t = " ".join(x.get("text") or "" for x in messenger.to(U))
    assert "Застрянешь на любом шаге — пиши сюда, отвечу." in t and "пришли PDF" not in t
