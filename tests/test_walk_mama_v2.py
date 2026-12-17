"""Сквозной проход бесплатника гайда v2 на боевом products.yaml (17.12.2026): все шаги по порядку, как увидит человек.
Запуск с выводом сообщений: pytest -s tests/test_walk_mama_v2.py"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.config import load_catalog
from app.funnel import Funnel
from tests.test_funnel import pay

ROOT = Path(__file__).resolve().parent.parent
U = 777


def show(title, msgs):
    print(f"\n===== {title}")
    for m in msgs:
        body = m.get("text") or m.get("caption") or ""
        name = m.get("file") or m.get("files") or ""
        print(f"--- [{m['type']}] {name}\n{re.sub(r'<[^>]+>', '', body).strip()}")
        for row in m.get("kb") or []:
            print("   " + " | ".join(f"[{b.text}]" for b in row))


@pytest.fixture
def fn(tmp_path, settings, db, messenger, clock):
    cat = load_catalog(ROOT / "products.yaml", tmp_path)
    p = cat.get("mama")
    specs = [p.lead_magnet, p.paid, p.video, *p.bonus_files, *p.preview_album.photos,
             *[f.photo for f in p.followups if f.photo]]
    plan = cat.get("plan2027")
    specs += [plan.paid, *plan.paid_extra]
    for s in specs:
        s.path.parent.mkdir(parents=True, exist_ok=True)
        s.path.write_bytes(b"x")
    p.lesson_delay_sec = 0
    return Funnel(settings, cat, db, messenger, clock=clock)


def texts(msgs):
    return " ".join((m.get("text") or m.get("caption") or "") for m in msgs)


async def test_walk_buyer(fn, messenger, db):
    await fn.start(U, "anna", "Анна", "mama-a")
    m = messenger.to(U)
    show("1. /start по ссылке mama-a", m)
    assert [x["type"] for x in m] == ["file", "video"]
    assert m[0]["file"].startswith("Промпт «Вскрытие»") and m[0]["kb"] == []
    assert [b.callback for r in m[1]["kb"] for b in r] == ["get:mama", "buy:mama"]
    assert db.q("SELECT 1 FROM events WHERE tg_id=? AND event='src:a'", (U,))

    messenger.clear()
    await fn.consent_given(U, "mama")
    m = messenger.to(U)
    show("2. «Посмотрела ✅»", m)
    assert [x["type"] for x in m] == ["file", "album", "text"]
    assert m[0]["file"] == "Промпты для мини-продукта — бесплатно.pdf" and "шаг 7" in m[0]["caption"]
    assert len(m[1]["files"]) == 3 and "17 промптов" in m[2]["text"]

    messenger.clear()
    await fn.show_pay_screen(U, "mama")
    m = messenger.to(U)
    show("3. «Хочу гайд»", m)
    assert [x["type"] for x in m] == ["text"]                    # альбом второй раз не шлём
    assert len([b for r in m[0]["kb"] for b in r if b.url]) == 2  # гайд и комплект с планером

    messenger.clear()
    await pay(fn, "s", "mama", U)
    m = messenger.to(U)
    show("4. Оплата прошла", m)
    assert any(x.get("file") == "20 форматов мини-продуктов — гайд.pdf" for x in m)
    assert "Вскрытия" in texts(m)

    messenger.clear()
    fn.clock.advance(hours=80)
    await fn.process_due()
    m = messenger.to(U)
    show("5. Через 80 ч после покупки (дожимы не должны прийти)", m)
    assert "успела" not in texts(m) and "Последнее от меня" not in texts(m)


async def test_walk_no_click(fn, messenger, db):
    await fn.start(U, "anna", "Анна", "mama")
    messenger.clear()
    fn.clock.advance(hours=25)
    await fn.process_due()
    m = messenger.to(U)
    show("6. Не нажала ничего, через 24 ч", m)
    assert m[0]["file"] == "Промпты для мини-продукта — бесплатно.pdf" and "вдруг урок не досмотрела" in m[0]["caption"]
    assert "Ты успела сделать «Вскрытие»?" in m[1]["text"]
    messenger.clear()
    fn.clock.advance(hours=48)
    await fn.process_due()
    m = messenger.to(U)
    show("7. Через 72 ч", m)
    assert [x["type"] for x in m] == ["photo"] and "таблица 20 форматов" in m[0]["text"]   # промпты второй раз не шлём

    messenger.clear()
    await fn.start(U, "anna", "Анна", "mama-g")
    m = messenger.to(U)
    show("8. Снова пришла по ссылке", m)
    assert [x["type"] for x in m] == ["album", "text"]


async def test_walk_buy_from_lesson(fn, messenger):
    await fn.start(U, "anna", "Анна", "mama")
    messenger.clear()
    await fn.show_pay_screen(U, "mama")              # «Хочу гайд» прямо под уроком
    m = messenger.to(U)
    show("9. «Хочу гайд» под уроком, без просмотра", m)
    assert [x["type"] for x in m] == ["album", "text"]


async def test_walk_watched_no_late_bonus(fn, messenger):
    await fn.start(U, "anna", "Анна", "mama")
    await fn.consent_given(U, "mama")
    messenger.clear()
    fn.clock.advance(hours=25)
    await fn.process_due()
    assert [x["type"] for x in messenger.to(U)] == ["text"]      # посмотрела — промпты уже были, только дожим
