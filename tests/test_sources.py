"""Метки источника в ссылке ?start=<ключ>-<метка>: видно, с какого ролика заявка и оплата — в каждом продукте.
Ссылки без метки работают как раньше."""
from __future__ import annotations

from datetime import date

from test_funnel import pay

U1, U2, U3, U4 = 111, 222, 333, 444
DAY = date(2026, 11, 29)


def events(db, tg):
    return [r["event"] for r in db.q("SELECT event FROM events WHERE tg_id=? ORDER BY id", (tg,))]


def block(text: str, title: str) -> str:
    return text.split(title)[1].split("\n\n")[0]


async def test_tagged_link_opens_same_product_as_plain_link(funnel, messenger, db):
    await funnel.start(U1, None, None, "plan2027")
    await funnel.start(U2, None, None, "plan2027-r1")
    plain = [(m["type"], m.get("text"), m.get("kb")) for m in messenger.to(U1)]
    tagged = [(m["type"], m.get("text"), m.get("kb")) for m in messenger.to(U2)]
    assert plain == tagged                                   # человек видит ровно то же самое
    assert db.one("SELECT COUNT(*) c FROM leads WHERE product_key='plan2027'")["c"] == 2
    assert "src:r1" in events(db, U2) and "start" in events(db, U2)
    assert not any(e.startswith("src:") for e in events(db, U1))
    assert not any(e.startswith("start_unknown") for e in events(db, U2))


async def test_tag_is_lowercased_and_bad_tag_ignored_but_product_opens(funnel, db):
    await funnel.start(U1, None, None, "plan2027-R5")
    assert "src:r5" in events(db, U1)
    await funnel.start(U2, None, None, "plan2027-ролик")       # не латиница — метку не пишем, продукт открываем
    assert "start" in events(db, U2) and not any(e.startswith("src:") for e in events(db, U2))


async def test_unknown_product_with_tag_is_still_unknown(funnel, db):
    await funnel.start(U1, None, None, "zzz-r1")
    ev = events(db, U1)
    assert "start_unknown:zzz-r1" in ev and not any(e.startswith("src:") for e in ev)
    assert db.one("SELECT COUNT(*) c FROM leads")["c"] == 0


async def test_tags_work_for_every_product(funnel, db):
    await funnel.start(U1, None, None, "mama-r2")
    await funnel.start(U2, None, None, "slogi-r3")
    assert db.one("SELECT product_key FROM events WHERE event='src:r2'")["product_key"] == "mama"
    assert db.one("SELECT product_key FROM events WHERE event='src:r3'")["product_key"] == "slogi"


async def test_daily_report_shows_leads_and_payments_per_tag(funnel, clock):
    await funnel.start(U1, None, None, "plan2027-r1")
    await funnel.start(U2, None, None, "plan2027-r1")
    await funnel.start(U3, None, None, "plan2027-r2")
    await funnel.start(U4, None, None, "plan2027")            # без метки
    await pay(funnel, "s", "plan2027", U1)
    await pay(funnel, "s", "plan2027", U4)
    plan = block(funnel.daily_report_text(DAY), "планер (plan2027)")
    assert ("  По ссылкам:\n"
            "    r1 — пришли 2, оплат 1 на 990 ₽ (50%)\n"
            "    r2 — пришли 1, оплат 0\n"
            "    без метки — пришли 1, оплат 1 на 990 ₽ (100%)") in plan
    assert "Оплаты: 2 на 1 980 ₽" in plan               # старые строки на месте


async def test_payment_goes_to_last_tag_before_payment(funnel, clock):
    await funnel.start(U1, None, None, "plan2027-r1")
    clock.advance(minutes=5)
    await funnel.start(U1, None, None, "plan2027-r2")          # вернулся из другого ролика
    clock.advance(minutes=5)
    await pay(funnel, "s", "plan2027", U1)
    clock.advance(minutes=5)
    await funnel.start(U1, None, None, "plan2027-r3")          # после оплаты — оплату не перетягивает
    rows = {r[0]: r for r in funnel._by_source("plan2027")}
    assert rows["r2"][2] == 1 and rows["r1"][2] == 0 and rows["r3"][2] == 0


async def test_report_without_tags_unchanged(funnel):
    await funnel.start(U1, None, None, "plan2027")
    assert "По ссылкам" not in funnel.daily_report_text(DAY)


async def test_sources_text_all_time_and_test_payments(funnel, clock):
    await funnel.start(U1, None, None, "plan2027-r1")
    await funnel.start(U2, None, None, "mama-r1")
    funnel.s.rk_is_test = True
    await pay(funnel, "s", "plan2027", U1)
    text = funnel.sources_text()
    assert text.startswith("🔗 Откуда пришли")
    assert "?start=plan2027-r1" in text
    assert "r1 — пришли 1, оплат 0" in block(text, "планер (plan2027)")   # тестовая оплата не считается
    assert "r1 — пришли 1, оплат 0" in block(text, "(mama)")
    assert "r1 — пришли 1, оплат 1 на 990 ₽ (100%)" in block(funnel.sources_text(include_test=True),
                                                                  "планер (plan2027)")


async def test_queued_tagged_starts_answered_once(funnel, messenger, db, clock):
    """Метка не ломает защиту от повторов: 3 одинаковых /start из очереди после простоя — ответ один раз."""
    sent = clock() - 3600
    for i in range(3):
        await funnel.start(U1, "anna", "Анна", "plan2027-r1", sent_at=sent + i * 600)
    ev = events(db, U1)
    assert ev.count("start") == 1 and ev.count("start_repeat") == 2 and ev.count("src:r1") == 1


async def test_admin_texts_are_safe_for_html_parse_mode(funnel, clock):
    """Бот шлёт с parse_mode=HTML: «<…>» в тексте Telegram не примет, сообщение не уйдёт."""
    await funnel.start(U1, None, None, "plan2027-r1")
    await pay(funnel, "s", "plan2027", U1)
    for text in (funnel.sources_text(), funnel.sources_text(include_test=True), funnel.daily_report_text(DAY)):
        assert "<" not in text and ">" not in text
