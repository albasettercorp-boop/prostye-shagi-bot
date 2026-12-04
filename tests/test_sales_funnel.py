"""Воронка продаж планера (planner_2027/review/S1_sales_playbook.md, K1–K5) на НАСТОЯЩЕМ products.yaml:
кнопки «мой тип» и ввод типа текстом, альбом превью один раз, «Вопросы и возврат», фото-дожим,
{care_when} до и после 11.01, ограничения Telegram на всех текстах воронки, проверки конфига.

Файлы — во временной папке: PDF-заглушки и настоящие картинки превью из files/plan2027/preview.
"""
from __future__ import annotations

import asyncio
import re
import shutil
from datetime import date, datetime, timedelta

import pytest

from app.config import ConfigError, load_catalog
from app.funnel import Funnel, ru_dates
from conftest import MSK, ROOT, TEST_YAML, Clock
from tg_check import TG_MAX_CALLBACK, TG_MAX_CAPTION, TG_MAX_TEXT, tg_html_errors, utf16_len, visible

U = 501
PRICE = "990 ₽"
TYPES = [("razgon", "Разгон"), ("tuman", "Туман"), ("steklo", "Стекло"), ("tishina", "Тишина")]
ALBUM = ["m8_inside.png", "m4_types.png", "m5_relapse.png", "m2_phone_pages.png"]


def dt(y, mo, d, h=12, mi=0) -> float:
    return datetime(y, mo, d, h, mi, tzinfo=MSK).timestamp()


@pytest.fixture
def root(tmp_path):
    """Корень с файлами по путям products.yaml: PDF-заглушки и настоящие превью."""
    for rel in ("files/plan2027/lead_planer_2027.pdf", "files/plan2027/paid_planer_2027_a4.pdf",
                "files/plan2027/paid_planer_2027_phone.pdf", "files/plan2027/paid_wallpaper_2027.png",
                "files/mama/lead_pervyj_shag_10_minut.pdf", "files/mama/paid_kurs_5_vecherov.pdf"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_bytes(b"%PDF-1.4 test")
    shutil.copytree(ROOT / "files" / "plan2027" / "preview", tmp_path / "files" / "plan2027" / "preview")
    return tmp_path


@pytest.fixture
def cat(root):
    return load_catalog(ROOT / "products.yaml", root)


@pytest.fixture
def make(settings, db, messenger, cat):
    def _make(ts: float) -> Funnel:
        return Funnel(settings, cat, db, messenger, clock=Clock(ts))
    return _make


def rows(msg) -> list[list[tuple[str, str | None, str | None]]]:
    return [[(b.text, b.url, b.callback) for b in row] for row in msg["kb"]]


def labels(msg) -> list[list[str]]:
    return [[b.text for b in row] for row in msg["kb"]]


def cbs(msg) -> list[str]:
    return [b.callback for row in msg["kb"] for b in row if b.callback]


async def lead(f: Funnel, uid: int = U) -> None:
    await f.start(uid, f"user{uid}", "Аня", "plan2027")


async def tick(f: Funnel, minutes: float) -> None:
    f.clock.advance(minutes=minutes)
    await f.process_due()
    await f.drain()


# ---------------------------------------------------------------- K1: кнопки типов под дожимом через 30 минут


async def test_first_followup_has_type_buttons_without_quiz(make, messenger, cat):
    """Запасной вариант дожима 1 (buttons: types) — если quiz у планера убрать. С quiz — см. test_quiz.py."""
    cat.get("plan2027").quiz = None
    f = make(dt(2026, 11, 29, 14))
    await lead(f)
    messenger.clear()
    await tick(f, 30)
    [msg] = messenger.to(U)
    assert msg["type"] == "text" and msg["text"].startswith("Ну что, какой тип вышел? 👇")
    assert labels(msg) == [["Разгон", "Туман"], ["Стекло", "Тишина"], ["Посмотреть, что внутри"], ["Не напоминать"]]
    assert cbs(msg) == [f"type:plan2027:{k}" for k, _ in TYPES] + ["look:plan2027", "stop:plan2027"]
    assert not any(b.url for row in msg["kb"] for b in row)          # оплаты под первым дожимом нет — сначала тип


@pytest.mark.parametrize("key,button", TYPES)
async def test_type_button_sends_type_message(make, messenger, db, key, button):
    f = make(dt(2026, 11, 29, 14))
    await lead(f)
    await tick(f, 30)
    jobs_before = db.q("SELECT step, due_at, status FROM scheduled WHERE tg_id=? ORDER BY id", (U,))
    messenger.clear()
    await f.show_type(U, "plan2027", key)
    [msg] = messenger.to(U)
    assert msg["text"] == f.type_text(f.catalog.get("plan2027"), key)
    assert msg["text"].startswith(f"<b>«{button}»")
    assert msg["text"].rstrip().endswith("A4, телефон и обои в одной покупке 👇") and f"<b>{PRICE}, одна оплата.</b>" in msg["text"]
    r = rows(msg)
    assert [len(x) for x in r] == [1, 1, 1]
    assert r[0][0][0] == f"Только планер 2027 — {PRICE}" and r[0][0][1].startswith("https://pay.example.ru/pay/s.plan2027.")
    assert r[1][0][0] == "Планер + гайд «20 форматов» — 2 190 ₽ (вместо 2 980)"
    assert r[2][0] == ("Посмотреть, что внутри", None, "look:plan2027")
    assert db.has_event(U, "plan2027", f"type_{key}")
    # это ответ на нажатие, а не дожим: расписание дожимов не изменилось, дожимов по-прежнему 5
    assert db.q("SELECT step, due_at, status FROM scheduled WHERE tg_id=? ORDER BY id", (U,)) == jobs_before
    assert len(jobs_before) == 5


async def test_tishina_uses_care_when(make, messenger):
    f = make(dt(2026, 11, 29, 14))
    await f.show_type(U, "plan2027", "tishina")
    assert "Бот сам напишет тебе в дни риска</b>: 13, 17, 19 и 24 января — не забудешь про цель" in messenger.to(U)[-1]["text"]


@pytest.mark.parametrize("typed,key", [
    ("Туман", "tuman"), ("туман", "tuman"), ("«Туман»", "tuman"), ('"Тишина"', "tishina"),
    ("СТЁКЛО", "steklo"), ("стёкло", "steklo"), (" разгон! ", "razgon"), ("„Разгон“", "razgon"),
])
async def test_type_typed_as_text_gets_same_message(make, messenger, typed, key):
    f = make(dt(2026, 11, 29, 14))
    await lead(f)
    await f.show_type(U, "plan2027", key)
    by_button = messenger.to(U)[-1]
    messenger.clear()
    await f.handle_text(U, "user", "Аня", typed)
    [msg] = messenger.to(U)
    assert msg["text"] == by_button["text"]
    assert rows(msg) == rows(by_button)
    assert "Бесплатные файлы приходят по ссылке" not in msg["text"]   # не start_no_link


async def test_type_text_without_lead_and_other_words(make, messenger, db):
    f = make(dt(2026, 11, 29, 14))
    await f.handle_text(U, "user", "Аня", "туман")          # тип без самотеста — тоже ответ типа
    assert messenger.to(U)[-1]["text"].startswith("<b>«Туман»")
    for word in ("туманно", "мой тип туман", "Туман и Стекло"):   # не название типа — обычный ответ на текст
        messenger.clear()
        f.clock.advance(minutes=11)
        await f.handle_text(U, "user", "Аня", word)
        [msg] = messenger.to(U)
        assert msg["text"].startswith("Привет! Бесплатные файлы приходят по ссылке"), word


async def test_type_text_from_buyer_or_after_sale_is_not_a_sales_message(make, messenger, db, settings):
    f = make(dt(2026, 11, 29, 14))
    db.create_order(tg_id=U, product_key="plan2027", items=["plan2027"], kind="single", amount=990,
                    base_amount=990, is_test=False, now=f.now())
    db.mark_paid(100000, f.now(), "990", None, None)
    await f.handle_text(U, "user", "Аня", "Туман")
    assert messenger.to(U)[-1]["text"].startswith("Привет! Бесплатные файлы приходят по ссылке")
    f2 = make(dt(2027, 3, 1, 12))
    messenger.clear()
    await f2.handle_text(U + 1, "user", "Аня", "Туман")
    assert messenger.to(U + 1)[-1]["text"].startswith("Привет! Бесплатные файлы приходят по ссылке")
    messenger.clear()
    await f2.show_type(U + 1, "plan2027", "tuman")           # старая кнопка после 28.02
    assert messenger.to(U + 1)[-1]["text"] == "Продажи «Анти-слив планера 2027» закрылись 28 февраля."


# ---------------------------------------------------------------- K2 + K5: альбом один раз → экран оплаты


async def test_album_once_then_pay_screen(make, messenger, db):
    f = make(dt(2026, 11, 29, 14))
    await lead(f)
    messenger.clear()
    await f.show_pay_screen(U, "plan2027")                     # «Полная версия — 990 ₽» под самотестом
    album, screen = messenger.to(U)
    assert album["type"] == "album" and album["files"] == ALBUM
    assert album["text"] == f.catalog.get("plan2027").preview_album.caption
    assert album["text"].startswith("Так выглядит планер изнутри 👆")
    assert screen["type"] == "text" and screen["text"].startswith("<b>Анти-слив планер 2027</b>")
    r = rows(screen)
    assert r[0][0][0] == f"Только планер 2027 — {PRICE}" and r[0][0][1].startswith("https://pay.example.ru/pay/")
    assert r[1][0][0] == "Планер + гайд «20 форматов» — 2 190 ₽ (вместо 2 980)"
    assert r[2][0] == ("Вопросы", None, "faq:plan2027") and len(r) == 3
    # второй раз — сразу экран оплаты, и из «Посмотреть, что внутри» тоже
    for via in ("buy", "look"):
        messenger.clear()
        await f.show_pay_screen(U, "plan2027", via=via)
        assert [m["type"] for m in messenger.to(U)] == ["text"]
        assert messenger.to(U)[0]["text"] == screen["text"]
    assert len(db.q("SELECT 1 FROM events WHERE tg_id=? AND event='preview_album'", (U,))) == 1
    assert db.has_event(U, "plan2027", "look")


async def test_album_first_via_look_and_double_tap(make, messenger):
    f = make(dt(2026, 11, 29, 14))
    await asyncio.gather(f.show_pay_screen(U, "plan2027", via="look"), f.show_pay_screen(U, "plan2027", via="look"))
    types = [m["type"] for m in messenger.to(U)]
    assert types == ["album", "text", "text"]                 # альбом один, и экран оплаты его не обгоняет


async def test_album_not_sent_to_buyer_or_after_sale(make, messenger, db):
    f = make(dt(2026, 11, 29, 14))
    db.create_order(tg_id=U, product_key="plan2027", items=["plan2027"], kind="single", amount=990,
                    base_amount=990, is_test=False, now=f.now())
    db.mark_paid(100000, f.now(), "990", None, None)
    await f.show_pay_screen(U, "plan2027", via="look")
    assert [m["type"] for m in messenger.to(U)] == ["text"]
    assert messenger.to(U)[0]["text"] == "«Анти-слив планер 2027» у тебя уже есть. Прислать файлы ещё раз: /files"
    f2 = make(dt(2027, 3, 1, 12))
    await f2.show_pay_screen(U + 1, "plan2027", via="look")
    assert [m["type"] for m in messenger.to(U + 1)] == ["text"]


async def test_album_missing_photo_sends_rest(make, messenger, cat):
    album = cat.get("plan2027").preview_album
    album.photos[1].path.unlink()
    f = make(dt(2026, 11, 29, 14))
    await f.show_pay_screen(U, "plan2027")
    assert messenger.to(U)[0]["files"] == [ALBUM[0], ALBUM[2], ALBUM[3]]


# ---------------------------------------------------------------- K3: «Вопросы и возврат»


async def test_faq_with_single_pay_button(make, messenger, db):
    f = make(dt(2026, 11, 29, 14))
    await f.show_pay_screen(U, "plan2027")
    messenger.clear()
    await f.show_faq(U, "plan2027")
    [msg] = messenger.to(U)
    assert msg["text"].startswith("<b>Частые вопросы перед покупкой</b>")
    r = rows(msg)
    assert len(r) == 2 and len(r[0]) == 1 and r[0][0][0] == f"Только планер 2027 — {PRICE}" and r[0][0][1]
    t = visible(msg["text"])
    for must in ("Сколько сил нужно?", "рассчитан на срывы", "Картой на защищённой странице оплаты"):
        assert must in t, must
    assert "вернём" not in t.lower() and "возврат" not in t.lower()     # возврат не обещаем (Владимир, 02.12.2026)
    assert db.has_event(U, "plan2027", "faq")


# ---------------------------------------------------------------- K4: дожим через 24 часа — фото с подписью


async def test_followup_24h_is_photo_with_caption(make, messenger):
    f = make(dt(2026, 11, 29, 14))
    await lead(f)
    await tick(f, 30)
    messenger.clear()
    await tick(f, 23 * 60 + 30)
    [msg] = messenger.to(U)
    assert msg["type"] == "photo" and msg["file"] == "m5_relapse.png"
    assert msg["text"].startswith("«Об этом я подумаю завтра…» — так пишут под роликами про цели.")
    assert utf16_len(visible(msg["text"])) <= TG_MAX_CAPTION
    assert labels(msg) == [[f"Только планер 2027 — {PRICE}"], ["Планер + гайд «20 форматов» — 2 190 ₽ (вместо 2 980)"], ["Посмотреть, что внутри"], ["Не напоминать"]]
    assert cbs(msg) == ["look:plan2027", "stop:plan2027"]


async def test_followup_photo_missing_falls_back_to_text(make, messenger, cat):
    cat.get("plan2027").followups[1].photo.path.unlink()
    f = make(dt(2026, 11, 29, 14))
    await lead(f)
    await tick(f, 30)
    messenger.clear()
    await tick(f, 23 * 60 + 30)
    [msg] = messenger.to(U)
    assert msg["type"] == "text" and msg["text"].startswith("«Об этом я подумаю завтра…»")


async def test_followups_2_to_5_have_pay_and_look(make, messenger):
    f = make(dt(2026, 11, 29, 14))
    await lead(f)
    messenger.clear()
    f.clock.ts = dt(2027, 2, 27)
    await f.process_due()
    fu = messenger.to(U)
    assert len(fu) == 5
    for msg in fu[1:]:
        assert labels(msg) == [[f"Только планер 2027 — {PRICE}"], ["Планер + гайд «20 форматов» — 2 190 ₽ (вместо 2 980)"], ["Посмотреть, что внутри"], ["Не напоминать"]]


# ---------------------------------------------------------------- {care_when}


def test_ru_dates():
    assert ru_dates([date(2027, 1, d) for d in (24, 13, 19, 17)]) == "13, 17, 19 и 24 января"
    assert ru_dates([date(2027, 1, 28), date(2027, 2, 3), date(2027, 2, 10)]) == "28 января, 3 и 10 февраля"
    assert ru_dates([date(2027, 1, 13)]) == "13 января"


@pytest.mark.parametrize("ts,expected", [
    (dt(2026, 11, 29, 14), "13, 17, 19 и 24 января"),
    (dt(2027, 1, 10, 23, 59), "13, 17, 19 и 24 января"),
    (dt(2027, 1, 11, 0, 0), "на 3-й, 7-й и 14-й день после покупки и 19 января"),
    (dt(2027, 1, 18, 11, 0), "на 3-й, 7-й и 14-й день после покупки и 19 января"),
    (dt(2027, 1, 18, 13, 0), "на 3-й, 7-й и 14-й день после покупки"),
    (dt(2027, 1, 20, 12, 0), "на 3-й, 7-й и 14-й день после покупки"),
    (dt(2027, 2, 26, 19, 30), "на 3-й, 7-й и 14-й день после покупки"),
])
async def test_care_when_before_and_after_start(make, messenger, ts, expected):
    f = make(ts)
    plan = f.catalog.get("plan2027")
    assert f.care_when(plan) == expected
    await f.show_pay_screen(U, "plan2027")
    assert f"🔔 Бот пишет в дни риска: {expected}\n" in messenger.to(U)[-1]["text"]
    await f.show_type(U, "plan2027", "tishina")
    assert f"Бот сам напишет тебе в дни риска</b>: {expected} — не забудешь" in messenger.to(U)[-1]["text"]
    assert f"бот напишет тебе сам: {expected}." in f.followup_text(plan, plan.followups[3])


@pytest.mark.parametrize("ts", [dt(2026, 11, 29, 14), dt(2027, 1, 5, 15), dt(2027, 1, 11, 15), dt(2027, 1, 15, 15),
                                dt(2027, 1, 18, 15), dt(2027, 2, 20, 15)])
def test_care_when_matches_real_schedule(make, db, ts):
    """{care_when} обещает ровно те дни, на которые schedule_care ставит напоминания при покупке сегодня."""
    f = make(ts)
    plan = f.catalog.get("plan2027")
    order = db.create_order(tg_id=U, product_key="plan2027", items=["plan2027"], kind="single", amount=990,
                            base_amount=990, is_test=False, now=ts)
    db.mark_paid(order.id, ts, "990", None, None)
    f.schedule_care(db.get_order(order.id))
    days = [datetime.fromtimestamp(r["due_at"], MSK).date()
            for r in db.q("SELECT due_at FROM scheduled WHERE tg_id=? AND kind='care' ORDER BY due_at", (U,))]
    when = f.care_when(plan)
    paid = datetime.fromtimestamp(ts, MSK).date()
    if paid < plan.care_start:
        assert when == ru_dates(days)
    else:
        rel = {paid + timedelta(days=n) for n in (3, 7, 14)}
        dated = sorted(set(days) - rel)
        assert set(days) - set(dated) <= rel
        assert when == "на 3-й, 7-й и 14-й день после покупки" + (f" и {ru_dates(dated)}" if dated else "")


# ---------------------------------------------------------------- ограничения Telegram на всех текстах воронки


@pytest.mark.parametrize("ts", [dt(2026, 11, 29, 14), dt(2027, 1, 11, 19, 30), dt(2027, 2, 24, 12)])
async def test_telegram_limits_on_sales_texts(make, messenger, cat, ts):
    """Текст ≤ 4096, подпись к фото и альбому ≤ 1024 (после разметки, UTF-16), callback_data ≤ 64 байт,
    HTML — только теги Telegram, всё закрыто и экранировано. Плюс рамки владельца: «ты», без «гарантируем
    результат», без СБП, без неподставленных переменных."""
    f = make(ts)
    plan = cat.get("plan2027")
    await lead(f)
    await f.show_pay_screen(U, "plan2027")
    await f.show_faq(U, "plan2027")
    for k, _ in TYPES:
        await f.show_type(U, "plan2027", k)
    msgs = [m for m in messenger.to(U) if m["type"] != "file"]   # файл самотеста — без текста
    texts = [m["text"] for m in msgs] + [f.followup_text(plan, fu) for fu in plan.followups]
    texts += [f.ptext(plan, "thanks"), f.ptext(plan, "sale_closed"), f.common("reminders_stopped"),
              f.common("start_no_link"), f.common("file_missing_paid", title=plan.title)]
    captions = [m["text"] for m in msgs if m["type"] in ("album", "photo")]
    captions += [f.followup_text(plan, fu) for fu in plan.followups if fu.photo]
    for t in texts:
        assert utf16_len(visible(t)) <= TG_MAX_TEXT
        assert not tg_html_errors(t), (tg_html_errors(t), t[:80])
        assert not re.findall(r"\{[a-z_]+\}", t), t[:80]
        low = visible(t).lower()
        assert "гарантируем результат" not in low and "сбп" not in low, t[:80]
        assert not re.search(r"(?<![а-яё])(вы|вас|вам|ваш\w*|вами)(?![а-яё])", low), t[:80]
    assert captions and max(utf16_len(visible(c)) for c in captions) <= TG_MAX_CAPTION
    # подпись фото-дожима с добавленной строкой «Продажи … открыты до 28.02 включительно» (за 7 дней до конца)
    if ts >= dt(2027, 2, 21):
        assert "открыты до 28.02 включительно" in f.followup_text(plan, plan.followups[1])
    callbacks = {b.callback for m in msgs for row in m["kb"] for b in row if b.callback}
    callbacks |= {f"type:plan2027:{k}" for k, _ in TYPES} | {"look:plan2027", "faq:plan2027", "stop:plan2027"}
    assert max(len(c.encode()) for c in callbacks) <= TG_MAX_CALLBACK


def test_welcome_thanks_and_common_texts(cat):
    plan = cat.get("plan2027")
    w = plan.texts["welcome"]
    assert "самотест «Почему я сливаюсь»" in w
    assert "Открой в «Файлах» на iPhone или в Adobe/Xodo на Android" in w
    assert plan.texts["thanks"].startswith("Готово, планер твой 🎉\nНачни с одного: найди страницу своего типа")
    assert "/files" in plan.texts["thanks"]
    assert plan.texts["thanks_bundle"].startswith("Готово, планер и гайд твои 🎉") and "/files" in plan.texts["thanks_bundle"]
    assert "/start" not in cat.common["reminders_stopped"]
    assert "/files" in cat.common["start_no_link"]
    assert "/start — начать" not in cat.common["help"]
    screen = visible(plan.texts["pay_screen"])
    assert "одна оплата" in screen and "без подписки" in screen
    for t in [plan.texts[k] for k in ("pay_screen", "faq")] + [fu.text for fu in plan.followups]:
        assert "вернём" not in t.lower(), t[:60]          # возврат не обещаем (Владимир, 02.12.2026)


async def test_stats_show_types_album_faq(make, messenger):
    f = make(dt(2026, 11, 29, 14))
    await lead(f)
    await f.show_type(U, "plan2027", "tuman")
    await f.handle_text(U, "u", "Аня", "туман")
    await f.show_pay_screen(U, "plan2027", via="look")
    await f.show_faq(U, "plan2027")
    s = f.stats_text()
    assert "Нажали «мой тип» (людей): Разгон — 0, Туман — 1, Стекло — 0, Тишина — 0" in s
    assert "Смотрели альбом: 1; экран оплаты: 1; «Вопросы»: 1 (людей)" in s


# ---------------------------------------------------------------- проверки конфига


def _load(tmp_path, text):
    p = tmp_path / "p.yaml"
    p.write_text(text, encoding="utf-8")
    return load_catalog(p, tmp_path)


TYPES_YAML = TEST_YAML.replace(
    '    texts: {welcome: "Привет, планер"}\n    followups:\n      - {delay_minutes: 20, text: "Дожим планер"}',
    '    texts: {welcome: "Привет, планер", type_a: "Тип А {title}", type_b: "Тип Б"}\n'
    '    types: [{key: a, button: "Альфа"}, {key: b, button: "Бета"}]\n'
    '    preview_album: {caption: "Превью", photos: [files/p1.png, files/p2.png]}\n'
    '    followups:\n      - {delay_minutes: 20, buttons: types, text: "Дожим планер"}\n'
    '      - {delay_minutes: 1440, photo: files/p1.png, text: "Фото-дожим"}')


def test_config_types_album_photo(tmp_path):
    cat = _load(tmp_path, TYPES_YAML)
    p = cat.get("plan2027")
    assert [(t.key, t.button) for t in p.types] == [("a", "Альфа"), ("b", "Бета")]
    assert [x.path.name for x in p.preview_album.photos] == ["p1.png", "p2.png"]
    assert p.followups[0].buttons == "types" and p.followups[1].photo.path.name == "p1.png"
    assert cat.by_type_word("«альфа»")[0][1].key == "a"


@pytest.mark.parametrize("old,new", [
    ('type_b: "Тип Б"', 'type_x: "Тип Б"'),                                  # нет текста для типа
    ('{key: b, button: "Бета"}', '{key: B!, button: "Бета"}'),               # плохой ключ
    ('{key: b, button: "Бета"}', '{key: b, button: "альфа"}'),               # то же слово у двух типов
    ('{key: b, button: "Бета"}', '{key: b, button: "Анти-слив"}'),           # совпадает с кодовым словом
    ('photos: [files/p1.png, files/p2.png]', 'photos: [files/p1.png]'),      # в альбоме одно фото
    ('photo: files/p1.png', 'photo: files/p1.pdf'),                          # фото не картинка
    ('buttons: types', 'buttons: menu'),                                     # неизвестные кнопки
    ('Фото-дожим', 'а' * 1030),                                              # подпись к фото > 1024
])
def test_config_rejects_bad_sales_blocks(tmp_path, old, new):
    assert old in TYPES_YAML
    with pytest.raises(ConfigError):
        _load(tmp_path, TYPES_YAML.replace(old, new))


def test_config_types_buttons_need_types(tmp_path):
    bad = TEST_YAML.replace('{delay_minutes: 20, text: "Дожим планер"}',
                            '{delay_minutes: 20, buttons: types, text: "Дожим планер"}')
    with pytest.raises(ConfigError):
        _load(tmp_path, bad)
