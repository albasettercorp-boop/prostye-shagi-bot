"""Дожимы до покупки: шаги «через N минут», «N-й день в ЧЧ:ММ», «в дату»; тихие часы при постановке
и при отправке; строка о настоящем дедлайне сезона; «Не напоминать»; купившим не пишем; /stats; боевой конфиг."""
from __future__ import annotations

import re
from datetime import date, datetime

import pytest

from app import robokassa as rk
from app.config import ConfigError, load_catalog, visible_len
from app.funnel import Funnel
from conftest import MSK, ROOT, TEST_YAML

U = 111

PLAN_FU_OLD = '      - {delay_minutes: 20, text: "Дожим планер"}\n'
PLAN_FU_NEW = """      - {delay_minutes: 30, text: "П1 {title} {price}"}
      - {delay_minutes: 1440, text: "П2"}
      - {day: 3, at: "19:30", text: "П3"}
      - {on_date: 2027-01-11, at: "19:30", min_days_after_lead: 5, text: "П-янв"}
      - {on_date: 2027-02-26, at: "19:30", min_days_after_lead: 5, text: "П-конец до {sale_until}"}
"""
YAML = TEST_YAML.replace(PLAN_FU_OLD, PLAN_FU_NEW).replace(
    '    price: 990\n    rk_description: "PDF-планер"',
    '    price: 990\n    sale_until: 2027-02-28\n    rk_description: "PDF-планер"',
).replace(
    "    btn_stop: \"Не напоминать\"\n",
    "    btn_stop: \"Не напоминать\"\n    followup_sale_note: \"Продажи «{title}» до {sale_until}\"\n",
)
assert PLAN_FU_NEW in YAML and "sale_until: 2027-02-28" in YAML and "followup_sale_note" in YAML


def ts(y, mo, d, h=12, mi=0) -> float:
    return datetime(y, mo, d, h, mi, tzinfo=MSK).timestamp()


def fmt(t: float) -> str:
    return datetime.fromtimestamp(t, MSK).strftime("%Y-%m-%d %H:%M")


@pytest.fixture
def catalog(tmp_path):
    files = tmp_path / "files"
    files.mkdir()
    for name in ("mama_lead", "mama_paid", "plan_lead", "plan_paid", "slogi_lead", "slogi_paid"):
        (files / f"{name}.pdf").write_bytes(b"%PDF-1.4 test")
    yml = tmp_path / "products.yaml"
    yml.write_text(YAML, encoding="utf-8")
    return load_catalog(yml, tmp_path)


@pytest.fixture
def funnel(settings, catalog, db, messenger, clock):
    settings.quiet_hours = (21, 10)
    return Funnel(settings, catalog, db, messenger, clock=clock)


def plan_jobs(db, tg=U):
    return [(j["step"], fmt(j["due_at"])) for j in db.q(
        "SELECT step, due_at FROM scheduled WHERE tg_id=? AND product_key='plan2027' AND kind='followup' "
        "ORDER BY step", (tg,))]


def followup_texts(messenger, tg=U):
    return [m["text"] for m in messenger.to(tg)
            if any(b.callback and b.callback.startswith("stop:") for row in m["kb"] for b in row)]


async def run_until(funnel, clock, until: float, step_minutes: int = 30) -> None:
    """Гоняем планировщик каждые step_minutes, как в бою (раз в N секунд)."""
    while clock.ts < until:
        clock.advance(minutes=step_minutes)
        await funnel.process_due()


# ---------------------------------------------------------------- конфиг


def test_followup_kinds_parsed_and_sorted(catalog):
    fus = catalog.products["plan2027"].followups
    assert [(f.delay_minutes, f.day, f.at, f.on_date) for f in fus] == [
        (30, None, None, None), (1440, None, None, None), (None, 3, (19, 30), None),
        (None, None, (19, 30), date(2027, 1, 11)), (None, None, (19, 30), date(2027, 2, 26))]
    assert fus[3].min_days_after_lead == 5


@pytest.mark.parametrize("bad", [
    '{delay_minutes: 30, day: 1, at: "12:00", text: "x"}',      # два способа сразу
    '{day: 1, text: "x"}',                                      # day без at
    '{day: 0, at: "12:00", text: "x"}',                         # day < 1
    '{on_date: 2027-01-11, text: "x"}',                         # дата без at
    '{on_date: 2027-03-05, at: "12:00", text: "x"}',            # после sale_until
    '{delay_minutes: 0, text: "x"}',
    '{delay_minutes: 30, at: "12:00", text: "x"}',
    '{delay_minutes: 30, text: ""}',
    '{on_date: 2027-01-11, at: "12:00", min_days_after_lead: 0, text: "x"}',
])
def test_bad_followup_rejected(tmp_path, bad):
    yml = YAML.replace('      - {delay_minutes: 1440, text: "П2"}\n', f"      - {bad}\n")
    p = tmp_path / "p.yaml"
    p.write_text(yml, encoding="utf-8")
    with pytest.raises(ConfigError):
        load_catalog(p, tmp_path)


# ---------------------------------------------------------------- расписание


async def test_december_lead_full_schedule(funnel, db, clock):
    clock.ts = ts(2026, 12, 5, 12, 0)
    await funnel.start(U, None, None, "plan2027")
    assert plan_jobs(db) == [
        (0, "2026-12-05 12:30"),   # через 30 минут
        (1, "2026-12-06 12:00"),   # через 24 часа — в то же время, когда человек был активен
        (2, "2026-12-08 19:30"),   # 3-й день, вечер
        (3, "2027-01-11 19:30"),   # после каникул
        (4, "2027-02-26 19:30"),   # за 2 дня до конца продаж
    ]


async def test_dated_step_skipped_if_lead_too_close(funnel, db, clock):
    clock.ts = ts(2027, 1, 7, 15, 0)          # до 11.01 — 4 дня < 5: январский шаг не ставим
    await funnel.start(U, None, None, "plan2027")
    steps = [s for s, _ in plan_jobs(db)]
    assert 3 not in steps and 4 in steps
    clock.ts = ts(2027, 1, 6, 15, 0)          # ровно 5 дней — ставим
    await funnel.start(222, None, None, "plan2027")
    assert (3, "2027-01-11 19:30") in plan_jobs(db, 222)


async def test_dated_step_in_the_past_not_scheduled(funnel, db, clock):
    clock.ts = ts(2027, 2, 24, 12, 0)
    await funnel.start(U, None, None, "plan2027")
    assert [s for s, _ in plan_jobs(db)] == [0, 1, 2]


async def test_late_evening_lead_shifts_to_morning(funnel, db, clock):
    clock.ts = ts(2026, 12, 5, 20, 50)
    await funnel.start(U, None, None, "plan2027")
    jobs = dict(plan_jobs(db))
    assert jobs[0] == "2026-12-06 10:00"      # 21:20 попадает в тихие часы → 10:00
    assert jobs[1] == "2026-12-06 20:50"      # 24 ч — ещё до 21:00
    assert jobs[2] == "2026-12-08 19:30"


async def test_day_step_inside_quiet_hours_is_shifted(funnel, db, clock, catalog):
    catalog.products["plan2027"].followups[2].at = (22, 0)
    clock.ts = ts(2026, 12, 5, 12, 0)
    await funnel.start(U, None, None, "plan2027")
    assert dict(plan_jobs(db))[2] == "2026-12-09 10:00"


# ---------------------------------------------------------------- отправка


async def test_chain_sends_in_order_with_stop_button(funnel, messenger, clock):
    clock.ts = ts(2026, 12, 5, 12, 0)
    await funnel.start(U, None, None, "plan2027")
    messenger.clear()
    await run_until(funnel, clock, ts(2026, 12, 9, 0, 0))
    texts = followup_texts(messenger)
    assert texts == ["П1 Планер 990\u00a0₽", "П2", "П3"]
    last = messenger.to(U)[-1]
    assert last["kb"][-1][0].callback == "stop:plan2027"
    assert any(b.url for row in last["kb"] for b in row)          # кнопки оплаты на месте


async def test_quiet_hours_checked_again_at_send_time(funnel, messenger, db, clock):
    clock.ts = ts(2026, 12, 5, 12, 0)
    await funnel.start(U, None, None, "plan2027")
    messenger.clear()
    clock.ts = ts(2026, 12, 5, 23, 40)        # сервер «проснулся» ночью после простоя
    await funnel.process_due()
    assert followup_texts(messenger) == []
    job = db.one("SELECT status, due_at FROM scheduled WHERE tg_id=? AND step=0 AND product_key='plan2027'", (U,))
    assert job["status"] == "pending" and fmt(job["due_at"]) == "2026-12-06 10:00"
    clock.ts = ts(2026, 12, 6, 10, 1)
    await funnel.process_due()
    assert followup_texts(messenger)[0].startswith("П1")


async def test_upsell_reminder_respects_quiet_hours_at_send_time(funnel, messenger, db, clock):
    clock.ts = ts(2026, 12, 5, 12, 0)
    await funnel.start(U, None, None, "plan2027")
    await buy(funnel, "s", "plan2027")                       # разовое предложение курса на 24 ч
    rem = db.one("SELECT id FROM scheduled WHERE kind='upsell_reminder'")
    assert rem is not None
    db.reschedule(rem["id"], ts(2026, 12, 5, 22, 0))        # как будто срок пришёлся на ночь
    messenger.clear()
    clock.ts = ts(2026, 12, 5, 22, 30)
    await funnel.process_due()
    assert messenger.to(U) == []
    assert db.one("SELECT status FROM scheduled WHERE id=?", (rem["id"],))["status"] == "pending"


async def test_sale_note_added_in_last_week(funnel, messenger, clock):
    clock.ts = ts(2027, 2, 23, 12, 0)
    await funnel.start(U, None, None, "plan2027")
    messenger.clear()
    clock.advance(minutes=31)
    await funnel.process_due()
    assert followup_texts(messenger) == ["П1 Планер 990\u00a0₽\n\nПродажи «Планер» до 28.02"]


async def test_no_sale_note_far_from_deadline_and_no_duplicate(funnel, messenger, clock):
    clock.ts = ts(2027, 2, 15, 12, 0)
    await funnel.start(U, None, None, "plan2027")
    messenger.clear()
    clock.advance(minutes=31)
    await funnel.process_due()
    assert followup_texts(messenger) == ["П1 Планер 990\u00a0₽"]           # до конца 13 дней — без строки
    await run_until(funnel, clock, ts(2027, 2, 26, 20, 0))
    last = followup_texts(messenger)[-1]
    assert last == "П-конец до 28.02"                                  # {sale_until} в тексте — строку не дублируем


async def test_nothing_after_sale_closed(funnel, messenger, db, clock):
    clock.ts = ts(2027, 2, 27, 20, 0)
    await funnel.start(U, None, None, "plan2027")
    messenger.clear()
    await run_until(funnel, clock, ts(2027, 3, 3, 0, 0))
    assert len(followup_texts(messenger)) == 2      # 27.02 и 28.02 ушли, 3-й день (02.03) — уже нет
    sent_after_close = db.q("SELECT * FROM scheduled WHERE product_key='plan2027' AND status='sent' AND done_at>=?",
                            (ts(2027, 3, 1, 0, 0),))
    assert sent_after_close == []


async def test_stop_cancels_dated_steps_too(funnel, messenger, db, clock):
    clock.ts = ts(2026, 12, 5, 12, 0)
    await funnel.start(U, None, None, "plan2027")
    await funnel.stop_reminders(U, "plan2027")
    messenger.clear()
    await run_until(funnel, clock, ts(2027, 1, 12, 0, 0), step_minutes=360)
    assert followup_texts(messenger) == []
    assert db.one("SELECT COUNT(*) c FROM scheduled WHERE product_key='plan2027' AND status='pending'")["c"] == 0


async def test_buyer_gets_no_dated_steps(funnel, messenger, db, clock):
    clock.ts = ts(2026, 12, 5, 12, 0)
    await funnel.start(U, None, None, "plan2027")
    await buy(funnel, "s", "plan2027")
    messenger.clear()
    await run_until(funnel, clock, ts(2027, 1, 12, 0, 0), step_minutes=360)
    assert followup_texts(messenger) == []


async def test_stats_show_followup_steps(funnel, messenger, db, clock):
    clock.ts = ts(2026, 12, 5, 12, 0)
    await funnel.start(U, None, None, "plan2027")
    await funnel.start(222, None, None, "plan2027")
    await run_until(funnel, clock, ts(2026, 12, 6, 13, 0))
    await funnel.stop_reminders(222, "plan2027")
    await buy(funnel, "s", "plan2027")
    lines = funnel.stats_text().splitlines()
    start = next(i for i, s in enumerate(lines) if "(plan2027)" in s)
    line = next(s for s in lines[start:] if "Дожимы отправлено" in s)
    assert line.strip() == ("Дожимы отправлено: №1 — 2, №2 — 2, №3 — 0, №4 — 0, №5 — 0; "
                            "«Не напоминать»: 1; оплат после дожима: 1")


async def buy(funnel, kind: str, key: str, tg: int = U):
    token = funnel.pay_link(kind, key, tg).rsplit("/", 1)[1]
    d = funnel.open_pay_link(token)
    assert d.action == "redirect", d.page
    p = {"OutSum": f"{d.order.amount:.6f}", "InvId": str(d.order.id), "Shp_kind": d.order.kind,
         "Shp_product": d.order.product_key, "Shp_tg": str(tg)}
    p["SignatureValue"] = rk.sign_result_for_tests(p, "live_p2")
    assert funnel.handle_result(p)[0] == 200
    await funnel.drain()
    return d.order


# ---------------------------------------------------------------- боевой конфиг


def test_shipped_followups_match_schedule():
    cat = load_catalog(ROOT / "products.yaml", ROOT)
    plan, mama, slogi = cat.products["plan2027"], cat.products["mama"], cat.products["slogi"]
    sched = lambda p: [(f.delay_minutes, f.day, f.at, f.on_date) for f in p.followups]  # noqa: E731
    assert sched(mama) == [(m, None, None, None) for m in (1440, 2880, 5760, 7200, 10080)]  # +1, +2, +4, +5, +7 дней (20.12.2026)
    assert sched(slogi) == [(120, None, None, None), (None, 1, (18, 30), None), (None, 3, (18, 30), None)]  # 2 ч / 24 ч / 3-й день (Владимир, 01.12.2026)
    assert sched(plan) == [(30, None, None, None), (1440, None, None, None), (None, 3, (19, 30), None),
                           (None, None, (19, 30), date(2027, 1, 11)), (None, None, (19, 30), date(2027, 2, 26))]
    assert all(f.min_days_after_lead == 5 for f in plan.followups if f.on_date)
    assert all(f.on_date <= plan.sale_until for f in plan.followups if f.on_date)
    assert "{sale_until}" in plan.followups[-1].text and "{sale_until}" in cat.common["followup_sale_note"]


@pytest.mark.parametrize("key", ["mama", "plan2027", "slogi"])
def test_shipped_followup_texts_follow_brand_rules(key):
    """Голос «ты/мы», без давления и выдуманных цифр: нет обращения на «вы», нет «осталось N мест»,
    «только сегодня», процентов и сумм дохода.
    Длина: slogi — не длиннее 3 строк; mama — оффер по формуле ценности (решение Владимира 02.12.2026),
    до 800 видимых знаков. plan2027 — тексты плейбука продаж (S1, 3.2): одна мысль и одно
    действие, до 800 видимых знаков; проценты — только цифры исследований из планера (в том же абзаце
    «исследовани…» или «эксперимент…»)."""
    p = load_catalog(ROOT / "products.yaml", ROOT).products[key]
    for f in p.followups:
        t = f.text
        low = t.lower()
        if key == "mama":
            assert visible_len(t) <= 800, (visible_len(t), t)
            assert "%" not in low, t
        elif key == "plan2027":
            assert visible_len(t) <= 800, (visible_len(t), t)
            for para in low.split("\n\n"):
                if "%" in para:
                    assert re.search(r"исследовани|эксперимент", para), para
        else:
            assert len(t.strip().splitlines()) <= 3, t
            assert "%" not in low, t
        assert not re.search(r"\b(вы|вас|вам|ваш\w*)\b", low), t
        for banned in ("только сегодня", "осталось мест", "успей", "последний шанс", "заработ", "слил",
                       "гарантируем результат", "сбп"):
            assert banned not in low, (banned, t)
