"""Вход только по ссылке (bot.start_mode: link): /start без параметра, неизвестный параметр, произвольный текст
и антиспам ответа; повторный переход по ссылке; кодовое слово текстом; неактивный продукт («скоро будет»);
оплата без платного файла; слой aiogram (/files, /stats); боевой products.yaml."""
from __future__ import annotations

import re

import pytest
from aiogram import Dispatcher
from aiogram.methods import SendMessage

from app import robokassa as rk
from app.bot_handlers import build_router
from app.config import ConfigError, load_catalog
from app.funnel import DEFAULT_COMING_SOON, DEFAULT_NO_LINK, Funnel
from conftest import ADMIN, ROOT, TEST_YAML
from test_bot_layer import cb_update, make_bot, msg_update

U = 111
NO_LINK = "Файлы по ссылке"   # bot.texts.start_no_link в тестовом конфиге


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


def texts(messenger, tg=U):
    return [m["text"] for m in messenger.to(tg) if m["type"] == "text"]


def all_callbacks(messenger, tg=U):
    return [b.callback for m in messenger.to(tg) for row in m["kb"] for b in row if b.callback]


def url_buttons(messenger, tg=U):
    return [b for m in messenger.to(tg) for row in m["kb"] for b in row if b.url]


# ---------------------------------------------------------------- /start без ссылки на продукт


async def test_start_without_payload_one_message_no_menu(funnel, messenger, db):
    assert funnel.catalog.start_mode == "link"          # по умолчанию
    await funnel.start(U, "anna", "Анна", None)
    assert [(m["type"], m["text"], m["kb"]) for m in messenger.to(U)] == [("text", NO_LINK, [])]
    assert db.one("SELECT COUNT(*) c FROM leads")["c"] == 0
    assert db.one("SELECT COUNT(*) c FROM scheduled")["c"] == 0


async def test_start_unknown_payload_same_message(funnel, messenger, db):
    await funnel.start(U, None, None, "zzz")
    assert texts(messenger) == [NO_LINK] and all_callbacks(messenger) == []
    assert db.one("SELECT COUNT(*) c FROM events WHERE event='start_unknown:zzz'")["c"] == 1


async def test_start_without_payload_default_text_when_not_configured(funnel, messenger):
    del funnel.catalog.common["start_no_link"]
    await funnel.start(U, None, None, None)
    assert texts(messenger) == [DEFAULT_NO_LINK]


# ---------------------------------------------------------------- произвольный текст и антиспам


async def test_free_text_reply_not_more_than_once_per_10_minutes(funnel, messenger, clock):
    await funnel.handle_text(U, None, None, "привет")
    assert texts(messenger) == [NO_LINK]
    clock.advance(minutes=5)
    await funnel.handle_text(U, None, None, "ау, где файл?")
    await funnel.handle_text(U, None, None, None)          # стикер / фото без текста
    await funnel.handle_text(U, None, None, "СТАРД")       # слово с ошибкой
    assert texts(messenger) == [NO_LINK]                   # остальное молча игнорируем
    clock.advance(minutes=4, hours=0)
    await funnel.handle_text(U, None, None, "ещё раз")
    assert texts(messenger) == [NO_LINK]                   # прошло 9 минут
    clock.advance(minutes=1)
    await funnel.handle_text(U, None, None, "ещё раз")
    assert texts(messenger) == [NO_LINK, NO_LINK]          # прошло 10 минут — можно снова
    assert all_callbacks(messenger) == [] and messenger.files_to(U) == []


async def test_cooldown_is_per_person(funnel, messenger):
    await funnel.handle_text(U, None, None, "привет")
    await funnel.handle_text(222, None, None, "привет")
    assert texts(messenger, U) == [NO_LINK] and texts(messenger, 222) == [NO_LINK]


async def test_start_always_answers_and_text_right_after_is_silent(funnel, messenger, clock):
    await funnel.start(U, None, None, None)
    clock.advance(minutes=1)
    await funnel.handle_text(U, None, None, "привет")      # то же сообщение второй раз подряд не шлём
    assert texts(messenger) == [NO_LINK]
    await funnel.start(U, None, None, None)                # явная команда /start отвечает всегда
    assert texts(messenger) == [NO_LINK, NO_LINK]


async def test_cooldown_setting(funnel, messenger, clock):
    funnel.catalog.reply_cooldown_minutes = 0
    await funnel.handle_text(U, None, None, "a")
    await funnel.handle_text(U, None, None, "b")
    assert texts(messenger) == [NO_LINK, NO_LINK]


async def test_code_word_typed_delivers_product_silently(funnel, messenger, db):
    await funnel.handle_text(U, None, None, "Старт!")
    await funnel.handle_text(U, None, None, "анти-слив")
    assert messenger.files_to(U) == ["Лид курс.pdf", "Лид планер.pdf"]
    assert NO_LINK not in texts(messenger)
    assert db.last_event_at(U, "no_link_reply") is None   # кодовое слово не расходует антиспам


# ---------------------------------------------------------------- повторный переход по ссылке


async def test_repeat_deeplink_gives_product_again_without_questions(funnel, messenger, db):
    await funnel.start(U, None, None, "mama")
    messenger.clear()
    await funnel.start(U, None, None, "mama")             # человек уже был в боте и снова нажал «Старт»
    assert [(m["type"], m.get("file") or m["text"]) for m in messenger.to(U)] == [
        ("text", "Привет, курс"), ("file", "Лид курс.pdf")]
    assert db.one("SELECT COUNT(*) c FROM scheduled")["c"] == 2   # дожимы не задвоились
    await funnel.start(U, None, None, "plan2027")         # потом пришёл по ссылке другого продукта
    assert messenger.files_to(U)[-1] == "Лид планер.pdf"


async def test_repeat_deeplink_after_purchase_sends_paid_file(funnel, messenger):
    await buy(funnel, "s", "mama")
    messenger.clear()
    await funnel.start(U, None, None, "mama")
    assert messenger.files_to(U) == ["Курс.pdf"]
    assert url_buttons(messenger) == [] and texts(messenger) == []
    await buy(funnel, "b", "plan2027", tg=222)            # пакет: курс и планер
    messenger.clear()
    await funnel.start(222, None, None, "mama")
    await funnel.start(222, None, None, "plan2027")
    assert messenger.files_to(222) == ["Курс.pdf", "Планер.pdf"]


async def test_repeat_deeplink_after_purchase_file_missing(funnel, messenger):
    await buy(funnel, "s", "mama")
    funnel.catalog.get("mama").paid.path.unlink()
    messenger.clear()
    await funnel.start(U, None, None, "mama")
    assert texts(messenger) == ["Файл готовим Курс"] and messenger.files_to(U) == []


async def test_old_menu_button_opens_product_without_list(funnel, messenger):
    await funnel.open_product(U, "plan2027")              # кнопка prod:plan2027 из старого сообщения
    assert messenger.files_to(U) == ["Лид планер.pdf"]
    assert not any(c.startswith("prod:") for c in all_callbacks(messenger))


async def test_files_without_purchases_link_mode(funnel, messenger):
    await funnel.resend_files(U)
    assert texts(messenger) == ["Покупок нет", NO_LINK] and all_callbacks(messenger) == []


# ---------------------------------------------------------------- неактивный продукт


@pytest.fixture
def slogi_off(funnel):
    funnel.catalog.products["slogi"].active = False
    return funnel


async def test_inactive_product_by_link_says_coming_soon(slogi_off, messenger, db):
    await slogi_off.start(U, None, None, "slogi")
    assert [(m["type"], m["text"], m["kb"]) for m in messenger.to(U)] == [("text", "Скоро Слоги", [])]
    assert db.one("SELECT COUNT(*) c FROM leads")["c"] == 0
    assert db.one("SELECT COUNT(*) c FROM scheduled")["c"] == 0
    assert db.one("SELECT COUNT(*) c FROM events WHERE event='coming_soon' AND product_key='slogi'")["c"] == 1


async def test_inactive_product_by_code_word(slogi_off, messenger):
    slogi_off.catalog.products["slogi"].code_word = "СЛОГИ"
    await slogi_off.handle_text(U, None, None, "слоги")
    assert texts(messenger) == ["Скоро Слоги"] and messenger.files_to(U) == []


async def test_inactive_product_no_payment_anywhere(slogi_off, messenger):
    await slogi_off.show_pay_screen(U, "slogi")           # старая кнопка «Полная версия»
    await slogi_off.consent_given(U, "slogi")             # старая кнопка «Получить файл»
    assert texts(messenger) == ["Скоро Слоги", "Скоро Слоги"]
    assert url_buttons(messenger) == [] and messenger.files_to(U) == []
    assert slogi_off.pay_keyboard(U, slogi_off.catalog.get("slogi")) == []
    token = slogi_off.pay_link("s", "slogi", U).rsplit("/", 1)[1]
    assert slogi_off.open_pay_link(token).page == "closed"   # старая ссылка на оплату не продаёт
    assert "slogi" not in [b.callback.split(":")[1] for row in slogi_off.menu_keyboard() for b in row]


async def test_inactive_product_default_text(slogi_off, messenger):
    del slogi_off.catalog.common["coming_soon"]
    await slogi_off.start(U, None, None, "slogi")
    assert texts(messenger) == [DEFAULT_COMING_SOON.format(title="Слоги")]


async def test_inactive_product_stops_pending_followups(funnel, messenger, clock):
    await funnel.start(U, None, None, "plan2027")         # взял лид-магнит, пока продукт был активен
    funnel.catalog.products["plan2027"].active = False
    messenger.clear()
    clock.advance(minutes=21)
    await funnel.process_due()
    assert messenger.to(U) == []


async def test_inactive_product_buyer_still_gets_file(funnel, messenger):
    await buy(funnel, "s", "slogi")
    funnel.catalog.products["slogi"].active = False
    messenger.clear()
    await funnel.start(U, None, None, "slogi")
    await funnel.resend_files(U)
    assert messenger.files_to(U) == ["Слоги.pdf", "Слоги.pdf"]


async def test_inactive_product_in_stats(slogi_off):
    await slogi_off.start(U, None, None, "slogi")
    await slogi_off.start(U, None, None, "slogi")
    await slogi_off.start(222, None, None, "slogi")
    text = slogi_off.stats_text()
    assert "слоги (slogi) [неактивен: отвечаем «скоро будет»]" in text
    assert "Спрашивали, пока не готов (людей): 2" in text


# ---------------------------------------------------------------- оплата без платного файла


async def test_payment_without_paid_file_only_file_coming_message(funnel, messenger, db):
    funnel.catalog.get("mama").paid.path.unlink()
    order = await buy(funnel, "s", "mama")
    assert [(m["type"], m.get("text")) for m in messenger.to(U)] == [("text", "Файл готовим Курс")]
    assert db.get_order(order.id).delivered_at is not None
    admin = messenger.to(ADMIN)[-1]["text"]
    assert "ПЛАТНОГО ФАЙЛА НЕТ" in admin and "mama_paid.pdf" in admin and f"#{order.id}" in admin
    assert "файлы выданы" not in admin
    # файл положили — человек получает его по /files
    funnel.catalog.get("mama").paid.path.write_bytes(b"%PDF-1.4 test")
    await funnel.resend_files(U)
    assert messenger.files_to(U) == ["Курс.pdf"]


async def test_payment_with_paid_file_thanks_then_file(funnel, messenger):
    await buy(funnel, "s", "mama")
    assert [(m["type"], m.get("text") or m.get("file")) for m in messenger.to(U)] == [
        ("text", "Спасибо"), ("file", "Курс.pdf")]


async def test_bundle_with_one_file_missing(funnel, messenger):
    funnel.catalog.get("mama").paid.path.unlink()
    await buy(funnel, "b", "plan2027")
    assert [(m["type"], m.get("text") or m.get("file")) for m in messenger.to(U)] == [
        ("text", "Спасибо"), ("file", "Планер.pdf"), ("text", "Файл готовим Курс")]
    assert "Спасибо за пакет" not in texts(messenger)     # «оба файла ниже» — неправда


async def test_bundle_with_both_files_missing(funnel, messenger):
    funnel.catalog.get("mama").paid.path.unlink()
    funnel.catalog.get("plan2027").paid.path.unlink()
    await buy(funnel, "b", "plan2027")
    assert texts(messenger) == ["Файл готовим Планер", "Файл готовим Курс"]
    assert messenger.files_to(U) == []


async def test_payment_without_file_blocked_user_retried(funnel, messenger, db, clock):
    funnel.catalog.get("mama").paid.path.unlink()
    messenger.blocked.add(U)
    token = funnel.pay_link("s", "mama", U).rsplit("/", 1)[1]
    d = funnel.open_pay_link(token)
    p = {"OutSum": f"{d.order.amount:.6f}", "InvId": str(d.order.id), "Shp_kind": "single",
         "Shp_product": "mama", "Shp_tg": str(U)}
    p["SignatureValue"] = rk.sign_result_for_tests(p, "live_p2")
    assert funnel.handle_result(p)[0] == 200
    await funnel.drain()
    assert db.get_order(d.order.id).delivered_at is None
    messenger.blocked.clear()
    await funnel.handle_text(U, None, None, "я разблокировала бота")   # написала — значит, разблокировала
    clock.advance(minutes=3)
    await funnel.process_due()
    assert texts(messenger) == [NO_LINK, "Файл готовим Курс"]          # без «Спасибо, вот ваш файл»
    assert db.get_order(d.order.id).delivered_at is not None


async def test_shipped_texts_no_contradiction_when_paid_file_missing(settings, db, messenger, clock, tmp_path):
    """Живой баг 29.11: «Спасибо! Вот ваш курс…» и сразу «Оплата получена… файл готовим»."""
    cat = load_catalog(ROOT / "products.yaml", ROOT)
    cat.products["mama"].active = True   # курс в боевом конфиге выключен до готовности (30.11) — проверяем тексты
    cat.products["mama"].paid.path = tmp_path / "нет_такого.pdf"
    funnel = Funnel(settings, cat, db, messenger, clock=clock)
    await buy(funnel, "s", "mama")
    sent = texts(messenger)
    assert len(sent) == 1 and sent[0].startswith("Оплата получена")
    assert not any("Вот ваш курс" in t for t in sent) and messenger.files_to(U) == []


async def test_shipped_upsells_after_purchase(settings, db, messenger, clock, tmp_path):
    """04.12.2026: доп. продажи v2 из боевого products.yaml."""
    cat = load_catalog(ROOT / "products.yaml", ROOT)
    for p in cat.products.values():                 # платные PDF в git не лежат — подкладываем заглушки
        p.paid.path = tmp_path / f"{p.key}.pdf"
        p.paid.path.write_bytes(b"%PDF-1.4")
        p.paid_extra = []
    funnel = Funnel(settings, cat, db, messenger, clock=clock)

    await funnel.show_pay_screen(1, "mama")         # экран оплаты гайда: объяснение «зачем» + кнопка комплекта
    screen = messenger.to(1)[-1]
    assert "не бросишь" in screen["text"]
    assert [b.text for row in screen["kb"] for b in row] == [
        "Только гайд «20 форматов» — 1\xa0990\xa0₽", "Гайд + планер — 2 480 ₽"]

    await buy(funnel, "s", "mama", tg=1)            # гайд → планер за 490
    last = messenger.to(1)[-1]
    assert last["text"].startswith("Гайд у тебя ✅") and "<b>490\xa0₽</b>" in last["text"]
    assert [b.text for row in last["kb"] for b in row] == ["Добавить планер за 490\xa0₽"]

    await buy(funnel, "b", "mama", tg=2)            # комплект — второго предложения нет, своё «спасибо»
    assert texts(messenger, 2)[0].startswith("Готово, гайд и планер твои")
    assert not any("Гайд у тебя ✅" in t for t in texts(messenger, 2))

    await funnel.show_pay_screen(3, "plan2027")     # у планера комплекта нет
    assert [b.text for row in messenger.to(3)[-1]["kb"] for b in row][0] == "Оплатить — 990\xa0₽"
    await buy(funnel, "s", "plan2027", tg=3)        # планер → гайд за 1 290
    assert texts(messenger, 3)[-1].startswith("Планер твой ✅") and "1\xa0490\xa0₽" in texts(messenger, 3)[-1]

    await buy(funnel, "s", "slogi", tg=4)           # «Слоги» → гайд за 1 290
    assert texts(messenger, 4)[-1].startswith("Тренажёр твой ✅") and "1\xa0490\xa0₽" in texts(messenger, 4)[-1]


# ---------------------------------------------------------------- слой aiogram: /start, текст, /files, /stats


async def test_bot_layer_start_text_files_stats(funnel, messenger):
    bot, session = make_bot()
    dp = Dispatcher()
    dp.include_router(build_router(funnel))
    await dp.feed_update(bot, msg_update("/start"))
    assert [(m["text"], m["kb"]) for m in messenger.to(U)] == [(NO_LINK, [])]
    await dp.feed_update(bot, msg_update("привет"))         # сразу после /start — молчим
    await dp.feed_update(bot, msg_update("/unknown_cmd"))
    assert texts(messenger) == [NO_LINK]
    await dp.feed_update(bot, msg_update("/start plan2027"))
    assert messenger.files_to(U) == ["Лид планер.pdf"]
    await dp.feed_update(bot, msg_update("/files"))
    assert texts(messenger)[-2:] == ["Покупок нет", NO_LINK]
    await dp.feed_update(bot, cb_update("prod:mama"))        # кнопка старого меню
    assert messenger.files_to(U)[-1] == "Лид курс.pdf"
    await dp.feed_update(bot, msg_update("/stats", uid=ADMIN))
    stats = [c for c in session.calls if isinstance(c, SendMessage)][-1].text
    assert stats.startswith("Статистика") and "Пришли без ссылки на продукт" in stats
    assert all(not c.startswith("prod:") for c in all_callbacks(messenger))


# ---------------------------------------------------------------- конфиг


def _cat(tmp_path, text):
    p = tmp_path / "p.yaml"
    p.write_text(text, encoding="utf-8")
    return load_catalog(p, tmp_path)


def test_start_mode_config(tmp_path):
    assert _cat(tmp_path, TEST_YAML).start_mode == "link"            # не задано — по ссылке, без меню
    assert _cat(tmp_path, TEST_YAML).reply_cooldown_minutes == 10
    menu = _cat(tmp_path, TEST_YAML.replace('  name: "Тест"', '  name: "Тест"\n  start_mode: menu'))
    assert menu.start_mode == "menu"
    for bad in ('  start_mode: code', '  reply_cooldown_minutes: -1', '  reply_cooldown_minutes: abc'):
        with pytest.raises(ConfigError):
            _cat(tmp_path, TEST_YAML.replace('  name: "Тест"', '  name: "Тест"\n' + bad))


def test_shipped_config_entry_and_slogi():
    cat = load_catalog(ROOT / "products.yaml", ROOT)
    assert cat.start_mode == "link" and cat.reply_cooldown_minutes == 10
    assert cat.products["slogi"].active   # 01.12.2026: включено по просьбе Владимира
    assert "Забрать ходилку" in cat.products["slogi"].texts["consent_text"]
    assert cat.products["plan2027"].active
    assert cat.products["mama"].active   # 02.12.2026: гайд «20 форматов» включён по «да» Владимира
    assert cat.products["mama"].video and cat.products["mama"].texts["btn_get"] == "Посмотрела ✅"
    assert cat.products["mama"].flow == "magnet_first"   # 17.12.2026: бесплатник v2 — подарок сразу после /start
    for name in ("start_no_link", "coming_soon"):
        t = cat.common[name]
        low = t.lower()
        assert t.strip() and len(t.strip().splitlines()) <= 2, name
        assert not re.search(r"\b(вы|вас|вам|ваш\w*)\b", low), t          # на «ты»
        assert "слов" not in low and "введи" not in low, t                  # не просим вводить кодовое слово
    assert "ссылк" in cat.common["start_no_link"].lower()
    assert "слов" not in DEFAULT_NO_LINK.lower()
    assert "{title}" in cat.common["coming_soon"]
