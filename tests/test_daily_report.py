"""Дневная сводка админу: отдельно по каждому продукту, за вчера по местному времени, один раз в день."""
from __future__ import annotations

from datetime import date

from conftest import ADMIN
from test_funnel import pay

U1, U2, U3 = 111, 222, 333


def admin_texts(messenger):
    return [m["text"] for m in messenger.sent if m["to"] == ADMIN and m["type"] == "text"]


async def test_report_split_by_product_and_counts_followup(funnel, messenger, clock):
    await funnel.start(U1, None, None, "plan2027")
    await funnel.start(U2, None, None, "plan2027")
    await funnel.start(U3, None, None, "mama")
    clock.advance(minutes=30)
    await funnel.process_due()              # U1, U2 получили дожим планера
    await pay(funnel, "s", "plan2027", U1)  # купил после дожима
    text = funnel.daily_report_text(date(2026, 11, 29))
    assert "Сводка за 29.11 (вс)" in text
    plan = text.split("планер (plan2027)")[1].split("\n\n")[0]
    mama = text.split("курс (mama)")[1].split("\n\n")[0]
    assert "Новых в боте: 2" in plan
    assert "Оплаты: 1 на 990\u00a0₽ — 50.0% от новых" in plan
    assert "после дожима №1 — 1" in plan
    assert "Новых в боте: 1" in mama
    assert "Оплаты: 0" in mama
    assert "Итого за день: оплат 1, выручка 990\u00a0₽" in text
    # другой день — пусто, но активные продукты видны
    empty = funnel.daily_report_text(date(2026, 11, 30))
    assert "планер (plan2027) — за день никого" in empty


async def test_test_payments_not_counted(funnel, clock):
    await funnel.start(U1, None, None, "plan2027")
    funnel.s.rk_is_test = True
    await pay(funnel, "s", "plan2027", U1)
    text = funnel.daily_report_text(date(2026, 11, 29))
    assert "Итого за день: оплат 0" in text
    assert "Тестовых оплат не учтено: 1" in text
    assert "Итого за день: оплат 1" in funnel.daily_report_text(date(2026, 11, 29), include_test=True)


async def test_daily_report_sent_once_after_time(funnel, messenger, clock):
    await funnel.start(U1, None, None, "plan2027")
    # 29.11 12:00 → до 12:30 не шлём
    assert await funnel.maybe_send_daily_report() is False
    clock.advance(minutes=31)                         # 29.11 12:31 → сводка за 28.11
    assert await funnel.maybe_send_daily_report() is True
    assert await funnel.maybe_send_daily_report() is False   # второй раз в тот же день — нет
    assert any("Сводка за 28.11" in t for t in admin_texts(messenger))
    clock.advance(hours=24)                           # 30.11 12:31 → сводка за 29.11 с новым лидом
    assert await funnel.maybe_send_daily_report() is True
    last = admin_texts(messenger)[-1]
    assert "Сводка за 29.11" in last and "Новых в боте: 1" in last


async def test_daily_report_off(funnel, clock):
    funnel.s.daily_report_at = None
    clock.advance(hours=5)
    assert await funnel.maybe_send_daily_report() is False


def test_parse_daily_report_at():
    import pytest
    from app.config import ConfigError, _parse_hhmm
    assert _parse_hhmm("12:30", "X") == (12, 30)
    assert _parse_hhmm("off", "X") is None
    with pytest.raises(ConfigError):
        _parse_hhmm("25:00", "X")
