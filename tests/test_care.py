"""Напоминания покупателям: расписание, интервал 3 дня, тихие часы 21–10, 19 января,
«Не напоминать», /notify_release; окно продаж планера; кодовые слова; контакт поддержки."""
from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

import pytest
from dotenv import dotenv_values

from app import robokassa as rk
from app.config import ConfigError, load_catalog
from conftest import ADMIN, MSK, ROOT, TEST_YAML

U = 111


def ts(y, mo, d, h=12, mi=0) -> float:
    return datetime(y, mo, d, h, mi, tzinfo=MSK).timestamp()


def fmt(t: float) -> str:
    return datetime.fromtimestamp(t, MSK).strftime("%Y-%m-%d %H:%M")


async def buy(funnel, kind: str, key: str, tg: int = U):
    token = funnel.pay_link(kind, key, tg).rsplit("/", 1)[1]
    d = funnel.open_pay_link(token)
    assert d.action == "redirect", d.page
    p = {"OutSum": f"{d.order.amount:.6f}", "InvId": str(d.order.id), "Shp_kind": d.order.kind,
         "Shp_product": d.order.product_key, "Shp_tg": str(tg)}
    p["SignatureValue"] = rk.sign_result_for_tests(p, "test_p2" if d.order.is_test else "live_p2")
    assert funnel.handle_result(p)[0] == 200
    await funnel.drain()
    return d.order


def care_msgs(messenger, tg=U):
    return [m for m in messenger.to(tg)
            if any(b.callback and b.callback.startswith("carestop:") for row in m["kb"] for b in row)]


async def simulate(funnel, clock, messenger, until: float, step_min: int = 60, tg=U) -> list[tuple[str, str]]:
    """Гоняем планировщик по часам, возвращаем [(время, текст)] напоминаний покупателю."""
    out: list[tuple[str, str]] = []
    seen = len(messenger.sent)
    while clock.ts < until:
        clock.advance(minutes=step_min)
        await funnel.process_due()
        for m in messenger.sent[seen:]:
            if m["to"] == tg and any(b.callback and b.callback.startswith("carestop:")
                                     for row in m["kb"] for b in row):
                out.append((fmt(clock.ts), m.get("text") or m.get("file")))
        seen = len(messenger.sent)
    return out


def scheduled(db, tg=U, kind="care"):
    return [(r["product_key"], r["step"], fmt(r["due_at"]), r["status"])
            for r in db.q("SELECT * FROM scheduled WHERE tg_id=? AND kind=? ORDER BY due_at, id", (tg, kind))]


# ---------------------------------------------------------------- расписание


async def test_planner_schedule_after_purchase(funnel, db):
    await buy(funnel, "s", "plan2027")  # 29.11.2026 12:00 МСК
    assert scheduled(db) == [
        ("plan2027", 0, "2026-12-02 12:00", "pending"),
        ("plan2027", 1, "2026-12-06 12:00", "pending"),
        ("plan2027", 2, "2026-12-13 12:00", "pending"),
        ("plan2027", 3, "2027-01-19 12:00", "pending"),
        ("plan2027", 4, "2027-02-02 12:00", "pending"),
    ]


async def test_care_start_counts_days_from_start(funnel, db, clock):
    """Купил в декабре — дни 3/7/14 считаются от 1 января, а не от покупки."""
    funnel.catalog.get("plan2027").care_start = date(2027, 1, 1)
    await buy(funnel, "s", "plan2027")  # 29.11.2026
    assert scheduled(db) == [
        ("plan2027", 0, "2027-01-03 12:00", "pending"),
        ("plan2027", 1, "2027-01-07 12:00", "pending"),
        ("plan2027", 2, "2027-01-14 12:00", "pending"),
        ("plan2027", 3, "2027-01-19 12:00", "pending"),
        ("plan2027", 4, "2027-02-02 12:00", "pending"),
    ]
    clock.ts = ts(2027, 1, 25, 15)  # купил после старта — считаем от покупки
    await buy(funnel, "s", "plan2027", tg=222)
    assert [d for _, _, d, _ in scheduled(db, tg=222)][:2] == ["2027-01-28 12:00", "2027-02-01 12:00"]


async def test_extra_paid_files_delivered(funnel, messenger, tmp_path):
    from app.config import FileSpec
    p = funnel.catalog.get("plan2027")
    tablet = tmp_path / "files" / "plan_tablet.pdf"
    tablet.write_bytes(b"%PDF-1.4 test")
    p.paid_extra = [FileSpec(tablet, "Планшет.pdf"), FileSpec(tmp_path / "files" / "нет.png", "Обои.png")]
    await buy(funnel, "s", "plan2027")
    assert messenger.files_to(U) == ["Планер.pdf", "Планшет.pdf"]  # отсутствующий доп. файл пропущен
    messenger.clear()
    await funnel.resend_files(U)
    assert messenger.files_to(U) == ["Планер.pdf", "Планшет.pdf"]


async def test_bundle_schedules_both_products(funnel, db):
    await buy(funnel, "b", "plan2027")
    keys = {k for k, *_ in scheduled(db)}
    assert keys == {"plan2027", "mama"}


async def test_dated_steps_skipped_if_too_close_or_past(funnel, db, clock):
    clock.ts = ts(2027, 1, 18, 20, 30)  # до 19.01 12:00 меньше суток
    await buy(funnel, "s", "plan2027")
    steps = [s for k, s, *_ in scheduled(db)]
    assert 3 not in steps and 4 in steps
    clock.ts = ts(2027, 1, 25, 15)
    await buy(funnel, "s", "plan2027", tg=222)
    assert scheduled(db, tg=222) == [   # 19.01 уже прошло
        ("plan2027", 0, "2027-01-28 12:00", "pending"),
        ("plan2027", 1, "2027-02-01 12:00", "pending"),
        ("plan2027", 4, "2027-02-02 12:00", "pending"),
        ("plan2027", 2, "2027-02-08 12:00", "pending"),
    ]


async def test_relative_step_on_forced_day_is_dropped(funnel, db, clock):
    clock.ts = ts(2027, 1, 12, 14)  # день 7 = 19.01 — в этот день уже уходит обязательное сообщение
    await buy(funnel, "s", "plan2027")
    assert scheduled(db) == [
        ("plan2027", 0, "2027-01-15 12:00", "pending"),
        ("plan2027", 3, "2027-01-19 12:00", "pending"),
        ("plan2027", 2, "2027-01-26 12:00", "pending"),
        ("plan2027", 4, "2027-02-02 12:00", "pending"),
    ]


# ---------------------------------------------------------------- интервал и тихие часы


async def test_gap_three_days_across_products(funnel, messenger, clock):
    await buy(funnel, "s", "mama")
    await buy(funnel, "s", "plan2027")  # оба — 29.11.2026 12:00
    sent = await simulate(funnel, clock, messenger, ts(2027, 2, 10))
    assert sent == [
        ("2026-12-01 12:00", "care mama d2"),
        ("2026-12-04 12:00", "care mama d5"),
        # «care plan d3» (2.12) упёрлось в интервал, к новому сроку подошёл день 7 — d3 пропущен
        ("2026-12-07 12:00", "care plan d7"),   # 6.12 → перенесено на 7.12 (3 дня после 4.12)
        ("2026-12-13 12:00", "care plan d14"),
        ("2027-01-19 12:00", "care plan jan19"),
        ("2027-02-02 12:00", "care plan feb2"),
    ]
    times = [datetime.strptime(t, "%Y-%m-%d %H:%M") for t, _ in sent]
    for a, b in zip(times, times[1:]):
        assert (b - a).total_seconds() >= 72 * 3600
    for t in times:
        assert 10 <= t.hour < 21


async def test_jan19_sent_even_inside_gap(funnel, messenger, clock):
    clock.ts = ts(2027, 1, 4, 15)
    await buy(funnel, "s", "plan2027")
    sent = await simulate(funnel, clock, messenger, ts(2027, 2, 5))
    assert sent == [
        ("2027-01-07 12:00", "care plan d3"),
        ("2027-01-11 12:00", "care plan d7"),
        ("2027-01-18 12:00", "care plan d14"),
        ("2027-01-19 12:00", "care plan jan19"),  # через сутки после прошлого — так и задумано
        ("2027-02-02 12:00", "care plan feb2"),
    ]


async def test_quiet_hours_at_runtime(funnel, messenger, db, clock):
    await buy(funnel, "s", "plan2027")
    clock.ts = ts(2026, 12, 2, 22)  # планировщик «проснулся» ночью (например, после перезапуска)
    await funnel.process_due()
    assert care_msgs(messenger) == []
    assert scheduled(db)[0] == ("plan2027", 0, "2026-12-03 10:00", "pending")
    clock.ts = ts(2026, 12, 3, 10)
    await funnel.process_due()
    assert [m["text"] for m in care_msgs(messenger)] == ["care plan d3"]


async def test_forced_respects_quiet_hours(funnel, messenger, db, clock):
    clock.ts = ts(2027, 1, 4, 15)
    await buy(funnel, "s", "plan2027")
    db.ex("UPDATE scheduled SET status='cancelled' WHERE step IN (0,1,2)")
    clock.ts = ts(2027, 1, 19, 21, 30)
    await funnel.process_due()
    assert care_msgs(messenger) == []
    clock.ts = ts(2027, 1, 20, 10)
    await funnel.process_due()
    assert [m["text"] for m in care_msgs(messenger)] == ["care plan jan19"]


# ---------------------------------------------------------------- «Не напоминать»


async def test_care_stop_per_product(funnel, messenger, clock, db):
    await buy(funnel, "s", "mama")
    await buy(funnel, "s", "plan2027")
    sent = await simulate(funnel, clock, messenger, ts(2026, 12, 1, 13))
    assert sent == [("2026-12-01 12:00", "care mama d2")]
    await funnel.care_stop(U, "mama")
    assert messenger.to(U)[-1]["text"] == "Больше не напоминаю про Курс"
    sent = await simulate(funnel, clock, messenger, ts(2026, 12, 20))
    assert [t for _, t in sent] == ["care plan d3", "care plan d7", "care plan d14"]
    assert funnel.notify_release("mama")["optout"] == 1


async def test_no_care_for_blocked_user(funnel, messenger, clock, db):
    await buy(funnel, "s", "slogi")
    messenger.blocked.add(U)
    db.set_blocked(U)
    await simulate(funnel, clock, messenger, ts(2026, 12, 10))
    assert {r["status"] for r in db.q("SELECT status FROM scheduled WHERE kind='care'")} == {"skipped"}


# ---------------------------------------------------------------- /notify_release


async def test_notify_release(funnel, messenger, clock, db):
    await buy(funnel, "s", "mama", tg=U)
    await buy(funnel, "b", "plan2027", tg=222)   # курс в пакете
    await buy(funnel, "s", "mama", tg=333)
    await funnel.care_stop(333, "mama")
    await buy(funnel, "s", "slogi", tg=444)      # курса нет
    clock.ts = ts(2026, 12, 1, 12)
    await funnel.process_due()                   # всем ушло напоминание дня 2
    assert care_msgs(messenger, U)[-1]["text"] == "care mama d2"
    clock.ts = ts(2026, 12, 1, 13)
    text = funnel.notify_release_text("mama")
    assert text == ("Рассылка «Курс»: в очереди 2, уже получали 0, отказались от напоминаний 1, "
                    "заблокировали бота 0. Отправка: сейчас.")
    messenger.clear()
    await funnel.process_due()                   # рассылка не ждёт 3 дня (это выдача материалов)
    for tg in (U, 222):
        msgs = messenger.to(tg)
        assert msgs[0]["text"] == "Вышли вечера Курс"
        assert msgs[1]["type"] == "file" and msgs[1]["file"] == "Курс.pdf"
        assert msgs[1]["kb"][0][0].callback == "carestop:mama"
    assert messenger.to(333) == [] and messenger.to(444) == []
    assert "уже получали 2" in funnel.notify_release_text("mama")  # повтор не дублирует


async def test_notify_release_at_night_waits_until_10(funnel, messenger, clock):
    await buy(funnel, "s", "mama")
    clock.ts = ts(2026, 11, 29, 23)
    assert funnel.notify_release_text("mama").endswith("Отправка: 30.11 в 10:00 (МСК) (тихие часы).")
    await funnel.process_due()
    assert care_msgs(messenger) == []
    clock.ts = ts(2026, 11, 30, 10)
    await funnel.process_due()
    assert messenger.files_to(U)[-1] == "Курс.pdf"


async def test_notify_release_usage(funnel):
    assert funnel.notify_release_text(None).startswith("Использование: /notify_release")
    assert "mama" in funnel.notify_release_text("plan2027")  # у планера нет release — подсказка


async def test_stats_has_care_line(funnel, messenger, clock):
    await buy(funnel, "s", "slogi")
    await simulate(funnel, clock, messenger, ts(2026, 12, 2, 13))
    await funnel.care_stop(U, "slogi")
    assert "Напоминания покупателям: отправлено 1, нажали «Не напоминать» 1" in funnel.stats_text()


# ---------------------------------------------------------------- окно продаж планера


async def test_planner_sale_window(funnel, messenger, clock):
    funnel.catalog.products["plan2027"].sale_until = date(2027, 2, 28)
    clock.ts = ts(2027, 2, 28, 23, 30)
    assert funnel.open_pay_link(funnel.pay_link("s", "plan2027", U).rsplit("/", 1)[1]).action == "redirect"
    clock.ts = ts(2027, 3, 1, 0, 30)
    assert funnel.open_pay_link(funnel.pay_link("s", "plan2027", U).rsplit("/", 1)[1]).page == "closed"
    messenger.clear()
    await funnel.start(222, None, None, "plan2027")
    msgs = messenger.to(222)
    assert [m["text"] for m in msgs] == ["Закрыто Планер"]       # без меню и без кнопок (start_mode: link)
    assert msgs[0]["kb"] == []
    assert funnel.pay_keyboard(222, funnel.catalog.get("plan2027")) == []
    funnel.catalog.start_mode = "menu"                           # в старом режиме — меню без планера
    messenger.clear()
    await funnel.start(333, None, None, "plan2027")
    msgs = messenger.to(333)
    assert msgs[0]["text"] == "Закрыто Планер"
    assert [b.callback for row in msgs[1]["kb"] for b in row] == ["prod:mama", "prod:slogi"]


# ---------------------------------------------------------------- кодовые слова и поддержка


@pytest.mark.parametrize("text,key", [("СТАРТ", "mama"), ("старт", "mama"), ("Старт!", "mama"),
                                      ("АНТИСЛИВ", "plan2027"), ("анти-слив", "plan2027")])
async def test_code_words(funnel, messenger, text, key):
    await funnel.handle_text(U, None, None, text)
    expected = {"mama": "Лид курс.pdf", "plan2027": "Лид планер.pdf"}[key]
    assert messenger.files_to(U) == [expected]


async def test_other_text_link_mode_and_menu_mode(funnel, messenger):
    await funnel.handle_text(U, None, None, "привет, а где файл?")
    assert messenger.files_to(U) == [] and messenger.to(U)[-1]["text"] == "Файлы по ссылке"
    funnel.catalog.start_mode = "menu"                           # в старом режиме — /help, как раньше
    await funnel.handle_text(222, None, None, "привет, а где файл?")
    assert messenger.files_to(222) == [] and messenger.to(222)[-1]["text"].startswith("Помощь")


async def test_extra_code_word_opens_product_with_segment_tag(funnel, messenger, db):
    funnel.catalog.products["mama"].extra_code_words = {"СХЕМА": "g"}
    funnel.catalog.products["mama"].code_word_src = "a"
    await funnel.handle_text(U, None, None, "схема")
    assert messenger.files_to(U) == ["Лид курс.pdf"]
    await funnel.handle_text(222, None, None, "Старт")
    tags = [r["event"] for r in db.q("SELECT event FROM events WHERE event LIKE 'src:%' ORDER BY id")]
    assert tags == ["src:g", "src:a"]


def test_extra_code_word_duplicate_and_bad_tag_rejected(tmp_path):
    y = tmp_path / "p.yaml"
    y.write_text(TEST_YAML.replace('code_word: "АНТИСЛИВ"', 'code_word: "АНТИСЛИВ"\n    extra_code_words: {старт: x}'),
                 encoding="utf-8")
    with pytest.raises(ConfigError):
        load_catalog(y, tmp_path)
    y.write_text(TEST_YAML.replace('code_word: "АНТИСЛИВ"', 'code_word: "АНТИСЛИВ"\n    extra_code_words: {ЦЕЛЬ: "Bad tag"}'),
                 encoding="utf-8")
    with pytest.raises(ConfigError):
        load_catalog(y, tmp_path)


def test_duplicate_code_word_rejected(tmp_path):
    y = tmp_path / "p.yaml"
    y.write_text(TEST_YAML.replace('code_word: "АНТИСЛИВ"', 'code_word: "старт"'), encoding="utf-8")
    with pytest.raises(ConfigError):
        load_catalog(y, tmp_path)


@pytest.mark.parametrize("bad", ["{after_days: 3, on_date: 2027-01-19, text: x}", "{text: x}",
                                 "{after_days: 0, text: x}", "{after_days: 3, text: ''}"])
def test_bad_care_step_rejected(tmp_path, bad):
    y = tmp_path / "p.yaml"
    y.write_text(TEST_YAML.replace('{after_days: 3, text: "care slogi d3"}', bad), encoding="utf-8")
    with pytest.raises(ConfigError):
        load_catalog(y, tmp_path)


async def test_support_in_help(funnel, messenger):
    funnel.s.support_contact = ""
    funnel.catalog.common["help"] = "Поддержка: {support}"
    await funnel.help(U)
    assert messenger.to(U)[-1]["text"] == "Поддержка: support@test.ru, +7 000"   # из products.yaml
    funnel.s.support_contact = "prostyeshagi@yandex.com, +7 968 996-66-60"      # из .env важнее
    await funnel.help(U)
    assert messenger.to(U)[-1]["text"] == "Поддержка: prostyeshagi@yandex.com, +7 968 996-66-60"


# ---------------------------------------------------------------- боевой конфиг


def test_shipped_config_matches_task():
    cat = load_catalog(ROOT / "products.yaml", ROOT)
    plan, mama, slogi = cat.products["plan2027"], cat.products["mama"], cat.products["slogi"]
    assert plan.sale_until == date(2027, 2, 28)
    assert mama.code_word == "ГАЙД" and plan.code_word == "АНТИСЛИВ"
    assert mama.code_word_src == "a" and mama.extra_code_words == {"СХЕМА": "g", "СТАРТ": ""}
    assert [(s.after_days, s.on_date, s.force) for s in plan.care] == [
        (3, None, False), (7, None, False), (14, None, False),
        (None, date(2027, 1, 19), True)]  # 29.11: Владимир оставил только дни риска
    assert plan.care_start == date(2027, 1, 11)
    assert [x.path.name for x in plan.paid_extra] == [
        "paid_planer_2027_phone.pdf", "paid_wallpaper_2027.png"]
    assert plan.paid.path.name == "paid_planer_2027_a4.pdf"
    plan_texts = " ".join([s.text for s in plan.care] + [f.text for f in plan.followups] + list(plan.texts.values()))
    for bad in ("планер на год", "стр.", "чаще всего", "своя страница", "18 страниц"):
        assert bad not in plan_texts, bad
    assert [s.after_days for s in mama.care] == [3] and mama.release is None  # гайд целиком, без выпусков (02.12.2026)
    assert [s.after_days for s in slogi.care] == [3, 5]  # день 3 — подсказка (02.12.2026), день 5 — просьба об отзыве
    assert [x.path.name for x in slogi.paid_extra] == ["paid_slogi_telefon.pdf"]
    assert cat.care_min_gap_hours == 72 and cat.care_quiet_hours == (21, 10)
    assert "prostyeshagi@yandex.com" in cat.support and "+7 968 996-66-60" in cat.support
    assert "{support}" in cat.common["help"]
    for p in cat.products.values():
        for step in p.care:
            if p.key not in ("plan2027", "slogi", "mama"):  # тексты планера, слогов и гайда уже не черновые
                assert step.text.startswith("[ЧЕРНОВИК]")
            assert len(step.text.strip().splitlines()) <= 3
            assert "слил" not in step.text.lower()


def test_env_example_support_contact():
    env = dotenv_values(Path(ROOT) / ".env.example")
    assert env["SUPPORT_CONTACT"] == "prostyeshagi@yandex.com, +7 968 996-66-60"
    assert env["QUIET_HOURS"] == "21-10"
    assert ADMIN  # фикстура админа используется в других тестах
