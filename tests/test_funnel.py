"""Воронка: лид-магнит, дожимы, оплата, выдача, пакет, разовое предложение, /stats."""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from urllib.parse import parse_qs, urlparse

from app import robokassa as rk
from app.funnel import shift_out_of_quiet
from conftest import ADMIN, MSK

U = 111  # пользователь


def token_of(url: str) -> str:
    assert url.startswith("https://pay.example.ru/pay/")
    return url.rsplit("/", 1)[1]


def rk_query(url: str) -> dict:
    return {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}


def pay_buttons(msg) -> list:
    return [b for row in msg["kb"] for b in row if b.url]


def result_params(funnel, order, password2=None, out_sum=None) -> dict:
    """Параметры уведомления так, как их пришлёт Robokassa."""
    params = {
        "OutSum": out_sum or f"{order.amount:.6f}",  # в бою OutSum приходит с 6 знаками
        "InvId": str(order.id),
        "Fee": "10.00",
        "EMail": "buyer@example.ru",
        "PaymentMethod": "BankCard",
        "Shp_kind": order.kind,
        "Shp_product": order.product_key,
        "Shp_tg": str(order.tg_id),
    }
    params["SignatureValue"] = rk.sign_result_for_tests(
        params, password2 or ("test_p2" if order.is_test else "live_p2"))
    return params


async def pay(funnel, kind_code: str, key: str, tg: int = U, offer_id: int = 0):
    d = funnel.open_pay_link(token_of(funnel.pay_link(kind_code, key, tg, offer_id)))
    assert d.action == "redirect", d.page
    code, body = funnel.handle_result(result_params(funnel, d.order))
    assert (code, body) == (200, f"OK{d.order.id}")
    await funnel.drain()
    return d.order


# ---------------------------------------------------------------- вход и лид-магнит


async def test_start_without_payload_shows_menu_in_menu_mode(funnel, messenger):
    funnel.catalog.start_mode = "menu"          # старый режим, выключен настройкой bot.start_mode
    await funnel.start(U, "anna", "Анна", None)
    msg = messenger.to(U)[-1]
    assert msg["text"] == "Меню"
    assert [b.callback for row in msg["kb"] for b in row] == ["prod:mama", "prod:plan2027", "prod:slogi"]


async def test_start_unknown_payload_shows_menu_in_menu_mode(funnel, messenger):
    funnel.catalog.start_mode = "menu"
    await funnel.start(U, None, None, "zzz")
    assert messenger.to(U)[-1]["text"] == "Меню"


async def test_deeplink_sends_magnet_and_schedules_followups(funnel, messenger, db, clock):
    await funnel.start(U, "anna", "Анна", "mama")
    msgs = messenger.to(U)
    assert msgs[0]["type"] == "text" and msgs[0]["text"].startswith("Привет, курс")
    assert "Оферта" in msgs[0]["text"]  # строка со ссылками (CONSENT_MODE=notice)
    assert msgs[1]["type"] == "file" and msgs[1]["file"] == "Лид курс.pdf"
    assert msgs[1]["kb"][0][0].callback == "buy:mama"
    jobs = db.q("SELECT step, due_at FROM scheduled WHERE tg_id=? ORDER BY step", (U,))
    assert [(j["step"], round(j["due_at"] - clock.ts)) for j in jobs] == [(0, 20 * 60), (1, 1440 * 60)]


async def test_repeat_start_resends_file_without_duplicate_followups(funnel, messenger, db):
    await funnel.start(U, None, None, "mama")
    await funnel.start(U, None, None, "mama")
    assert messenger.files_to(U) == ["Лид курс.pdf", "Лид курс.pdf"]
    assert db.one("SELECT COUNT(*) c FROM scheduled")["c"] == 2
    assert db.one("SELECT COUNT(*) c FROM leads")["c"] == 1


async def test_consent_click_mode(funnel, messenger):
    funnel.s.consent_mode = "click"
    await funnel.start(U, None, None, "mama")
    assert messenger.files_to(U) == []
    assert messenger.to(U)[-1]["kb"][0][0].callback == "get:mama"
    await funnel.start(U, None, None, "mama")          # повторный /start без согласия — снова кнопка
    assert messenger.files_to(U) == []
    await funnel.consent_given(U, "mama")
    assert messenger.files_to(U) == ["Лид курс.pdf"]
    assert funnel.db.one("SELECT COUNT(*) c FROM scheduled")["c"] == 2  # дожимы запланированы после согласия


async def test_product_btn_get_gates_magnet_in_notice_mode(funnel, messenger):
    """texts.btn_get продукта (слоги): даже в режиме notice сначала боль + своя кнопка, файл — после нажатия;
    texts.btn_more продукта заменяет общую подпись кнопки под файлом."""
    p = funnel.catalog.get("mama")
    p.texts["btn_get"] = "🎲 Забрать ходилку"
    p.texts["btn_more"] = "Купить — {price}"
    await funnel.start(U, None, None, "mama")
    assert messenger.files_to(U) == []
    first = messenger.to(U)[-1]
    assert first["text"].startswith("Привет, курс") and "Нажимая" not in first["text"]
    assert first["kb"][0][0].text == "🎲 Забрать ходилку" and first["kb"][0][0].callback == "get:mama"
    await funnel.consent_given(U, "mama")
    assert messenger.files_to(U) == ["Лид курс.pdf"]
    f = [m for m in messenger.to(U) if m["type"] == "file"][-1]
    assert f["kb"][0][0].text.startswith("Купить — 1") and f["kb"][0][0].callback == "buy:mama"
    assert funnel.db.one("SELECT COUNT(*) c FROM scheduled")["c"] == 2
    await funnel.start(U, None, None, "mama")          # файл уже выдан — повторный /start присылает его сразу
    assert messenger.files_to(U) == ["Лид курс.pdf", "Лид курс.pdf"]


async def test_reset_self_starts_product_from_scratch(funnel, messenger):
    """/reset <продукт> (админ): свой путь обнуляется — снова кнопка перед файлом, дожимы ставятся заново."""
    p = funnel.catalog.get("mama")
    p.texts["btn_get"] = "🎲 Забрать ходилку"
    await funnel.start(U, None, None, "mama")
    await funnel.consent_given(U, "mama")
    assert messenger.files_to(U) == ["Лид курс.pdf"]
    out = funnel.reset_self_text(U, "mama")
    assert out.startswith("Готово") and "?start=mama" in out
    assert funnel.db.one("SELECT COUNT(*) c FROM leads WHERE tg_id=?", (U,))["c"] == 0
    assert funnel.db.one("SELECT COUNT(*) c FROM scheduled WHERE tg_id=?", (U,))["c"] == 0
    await funnel.start(U, None, None, "mama")
    assert messenger.files_to(U) == ["Лид курс.pdf"]            # файл не пришёл сразу — снова кнопка
    assert messenger.to(U)[-1]["kb"][0][0].text == "🎲 Забрать ходилку"
    assert "Использование" in funnel.reset_self_text(U, "nope")


# ---------------------------------------------------------------- дожимы


async def test_followup_sent_with_pay_buttons(funnel, messenger, clock):
    await funnel.start(U, None, None, "plan2027")
    messenger.clear()
    clock.advance(minutes=21)
    assert await funnel.process_due() == 1
    msg = messenger.to(U)[-1]
    assert msg["text"] == "Дожим планер"
    btns = pay_buttons(msg)
    assert [b.text for b in btns] == ["Оплатить — 990 ₽"]   # комплект — только на экране оплаты
    assert msg["kb"][-1][0].callback == "stop:plan2027"


async def test_pay_screen_shows_bundle_with_pitch(funnel, messenger):
    funnel.catalog.get("plan2027").bundle.pitch = "Зачем курс к планеру: объяснение"
    await funnel.show_pay_screen(U, "plan2027")
    msg = messenger.to(U)[-1]
    assert [b.text for row in msg["kb"] for b in row][:2] == ["Только планер — 990 ₽", "планер + курс — 1 990 ₽"]
    assert msg["text"].endswith("\n\nЗачем курс к планеру: объяснение")


async def test_pay_screen_no_pitch_when_bundle_hidden(funnel, messenger):
    funnel.catalog.get("plan2027").bundle.pitch = "Зачем курс к планеру: объяснение"
    await pay(funnel, "s", "mama")
    messenger.clear()
    await funnel.show_pay_screen(U, "plan2027")
    msg = messenger.to(U)[-1]
    assert "объяснение" not in msg["text"]
    assert [b.text for row in msg["kb"] for b in row][0] == "Оплатить — 990 ₽"


async def test_followup_not_sent_to_buyer(funnel, messenger, clock):
    await funnel.start(U, None, None, "mama")
    await pay(funnel, "s", "mama")
    messenger.clear()
    clock.advance(hours=25)
    await funnel.process_due()
    assert messenger.to(U) == []


async def test_stop_reminders(funnel, messenger, clock):
    await funnel.start(U, None, None, "mama")
    await funnel.stop_reminders(U, "mama")
    messenger.clear()
    clock.advance(hours=25)
    await funnel.process_due()
    assert messenger.to(U) == []


async def test_blocked_user_followup_failed(funnel, messenger, db, clock):
    await funnel.start(U, None, None, "mama")
    messenger.blocked.add(U)
    clock.advance(minutes=21)
    await funnel.process_due()
    assert db.is_blocked(U)


def test_quiet_hours_shift():
    late = datetime(2026, 11, 29, 23, 30, tzinfo=MSK).timestamp()
    shifted = datetime.fromtimestamp(shift_out_of_quiet(late, MSK, (23, 9)), MSK)
    assert (shifted.day, shifted.hour, shifted.minute) == (30, 9, 0)
    early = datetime(2026, 11, 30, 3, 0, tzinfo=MSK).timestamp()
    assert datetime.fromtimestamp(shift_out_of_quiet(early, MSK, (23, 9)), MSK).hour == 9
    day = datetime(2026, 11, 30, 14, 0, tzinfo=MSK).timestamp()
    assert shift_out_of_quiet(day, MSK, (23, 9)) == day


async def test_followup_respects_quiet_hours(funnel, db, clock):
    funnel.s.quiet_hours = (23, 9)
    clock.ts = datetime(2026, 11, 29, 22, 50, tzinfo=MSK).timestamp()
    await funnel.start(U, None, None, "mama")
    due = db.one("SELECT due_at FROM scheduled WHERE step=0")["due_at"]
    assert datetime.fromtimestamp(due, MSK).strftime("%d %H:%M") == "30 09:00"


# ---------------------------------------------------------------- ссылки оплаты


async def test_pay_link_creates_order_and_rk_url(funnel, db):
    d = funnel.open_pay_link(token_of(funnel.pay_link("s", "mama", U)))
    assert d.action == "redirect"
    assert d.order.id == 100000 and d.order.amount == Decimal("1490")
    q = rk_query(d.url)
    assert q["OutSum"] == "1490.00" and q["InvId"] == "100000"
    assert q["Shp_tg"] == str(U) and q["Shp_product"] == "mama" and q["Shp_kind"] == "single"
    assert q["Description"] == "PDF-курс"
    assert "IsTest" not in q
    expected = rk.hash_hex(f"demo:1490.00:100000:live_p1:Shp_kind=single:Shp_product=mama:Shp_tg={U}")
    assert q["SignatureValue"] == expected
    # каждый переход — новый InvId
    d2 = funnel.open_pay_link(token_of(funnel.pay_link("s", "mama", U)))
    assert d2.order.id == 100001


async def test_test_mode_uses_test_password_and_istest(funnel):
    funnel.s.rk_is_test = True
    d = funnel.open_pay_link(token_of(funnel.pay_link("s", "mama", U)))
    q = rk_query(d.url)
    assert q["IsTest"] == "1"
    assert q["SignatureValue"] == rk.hash_hex(
        f"demo:1490.00:{d.order.id}:test_p1:Shp_kind=single:Shp_product=mama:Shp_tg={U}")
    # уведомление по тестовому заказу проверяется тестовым паролем №2
    assert funnel.handle_result(result_params(funnel, d.order, "live_p2"))[0] == 400
    assert funnel.handle_result(result_params(funnel, d.order, "test_p2")) == (200, f"OK{d.order.id}")


async def test_receipt_option(funnel):
    funnel.s.rk_send_receipt = True
    d = funnel.open_pay_link(token_of(funnel.pay_link("s", "mama", U)))
    q = rk_query(d.url)
    assert q["Receipt"] == rk.encode_receipt(
        {"items": [{"name": "PDF-курс", "quantity": 1, "sum": 1490, "tax": "none"}]})
    assert q["SignatureValue"] == rk.hash_hex(
        f"demo:1490.00:{d.order.id}:{q['Receipt']}:live_p1:Shp_kind=single:Shp_product=mama:Shp_tg={U}")


async def test_tampered_token_rejected(funnel):
    link = funnel.pay_link("s", "mama", U)
    bad = token_of(link).replace(f".{U}.", ".222.")
    assert funnel.open_pay_link(bad).page == "invalid"
    assert funnel.open_pay_link("garbage").page == "invalid"


async def test_sale_closed(funnel):
    funnel.catalog.products["plan2027"].active = False
    assert funnel.open_pay_link(token_of(funnel.pay_link("s", "plan2027", U))).page == "closed"


# ---------------------------------------------------------------- ResultURL и выдача


async def test_payment_delivers_file_and_notifies_admin(funnel, messenger, db):
    order = await pay(funnel, "s", "mama")
    assert db.get_order(order.id).status == "paid"
    assert db.get_order(order.id).delivered_at is not None
    user_msgs = messenger.to(U)
    assert user_msgs[0]["text"] == "Спасибо"
    assert messenger.files_to(U) == ["Курс.pdf"]
    admin = messenger.to(ADMIN)[-1]["text"]
    assert "Оплата" in admin and "1 490" in admin and f"#{order.id}" in admin


async def test_result_idempotent(funnel, messenger, db):
    order = await pay(funnel, "s", "mama")
    n = len(messenger.sent)
    code, body = funnel.handle_result(result_params(funnel, db.get_order(order.id)))
    await funnel.drain()
    assert (code, body) == (200, f"OK{order.id}")
    assert len(messenger.sent) == n  # повторное уведомление не выдаёт файл второй раз


async def test_result_bad_signature(funnel, db):
    d = funnel.open_pay_link(token_of(funnel.pay_link("s", "mama", U)))
    params = result_params(funnel, d.order)
    params["SignatureValue"] = "0" * 32
    assert funnel.handle_result(params) == (400, "bad sign")
    assert db.get_order(d.order.id).status == "new"


async def test_result_amount_mismatch(funnel, messenger, db):
    d = funnel.open_pay_link(token_of(funnel.pay_link("s", "mama", U)))
    code, _ = funnel.handle_result(result_params(funnel, d.order, out_sum="1.000000"))
    await funnel.drain()
    assert code == 400 and db.get_order(d.order.id).status == "new"
    assert "ВНИМАНИЕ" in messenger.to(ADMIN)[-1]["text"]


async def test_result_unknown_order(funnel):
    params = {"OutSum": "1.00", "InvId": "5", "SignatureValue": "x"}
    assert funnel.handle_result(params) == (400, "unknown order")
    assert funnel.handle_result({"InvId": "abc"})[0] == 400


async def test_owned_product_link_shows_page(funnel):
    await pay(funnel, "s", "mama")
    assert funnel.open_pay_link(token_of(funnel.pay_link("s", "mama", U))).page == "owned"


async def test_resend_files(funnel, messenger):
    await funnel.resend_files(U)
    assert messenger.to(U)[0]["text"] == "Покупок нет"
    await pay(funnel, "b", "plan2027")
    messenger.clear()
    await funnel.resend_files(U)
    assert messenger.files_to(U) == ["Планер.pdf", "Курс.pdf"]


async def test_blocked_user_delivery_retried(funnel, messenger, db, clock):
    messenger.blocked.add(U)
    d = funnel.open_pay_link(token_of(funnel.pay_link("s", "mama", U)))
    assert funnel.handle_result(result_params(funnel, d.order))[0] == 200
    await funnel.drain()
    o = db.get_order(d.order.id)
    assert o.status == "paid" and o.delivered_at is None and o.delivery_attempts == 1
    assert "НЕ ВЫДАН" in messenger.to(ADMIN)[-1]["text"]
    # человек разблокировал бота и написал /start
    messenger.blocked.clear()
    await funnel.start(U, None, None, None)
    clock.advance(minutes=3)
    await funnel.process_due()
    assert db.get_order(d.order.id).delivered_at is not None
    assert "Курс.pdf" in messenger.files_to(U)


# ---------------------------------------------------------------- пакет


async def test_bundle_delivers_both_files_and_no_upsell(funnel, messenger, db):
    order = await pay(funnel, "b", "plan2027")
    o = db.get_order(order.id)
    assert o.kind == "bundle" and o.amount == Decimal("1990") and o.items == ["plan2027", "mama"]
    assert messenger.to(U)[0]["text"] == "Спасибо за пакет"
    assert messenger.files_to(U) == ["Планер.pdf", "Курс.pdf"]
    assert db.one("SELECT COUNT(*) c FROM offers")["c"] == 0  # курс уже есть — разовое не показываем
    assert "ПАКЕТ" in messenger.to(ADMIN)[-1]["text"]


async def test_bundle_button_hidden_if_second_product_owned(funnel):
    await pay(funnel, "s", "mama")
    kb = funnel.pay_keyboard(U, funnel.catalog.get("plan2027"), with_bundle=True)
    assert len(kb) == 1 and kb[0][0].text == "Оплатить — 990 ₽"
    # старая ссылка на пакет превращается в покупку одного продукта
    d = funnel.open_pay_link(token_of(funnel.pay_link("b", "plan2027", U)))
    assert d.order.kind == "single" and d.order.amount == Decimal("990")


async def test_mama_has_no_bundle_button(funnel):
    kb = funnel.pay_keyboard(U, funnel.catalog.get("mama"))
    assert [b.text for row in kb for b in row] == ["Оплатить — 1 490 ₽"]


# ---------------------------------------------------------------- разовое предложение


async def test_upsell_after_single_purchase(funnel, messenger, db, clock):
    await pay(funnel, "s", "plan2027")
    offer_msg = messenger.to(U)[-1]
    assert offer_msg["text"].startswith("Курс за 1 090 ₽ вместо 1 490 ₽ до 30.11 в 12:00")
    btn = pay_buttons(offer_msg)[0]
    assert btn.text == "Забрать за 1 090 ₽"
    offer = db.q("SELECT * FROM offers")[0]
    # покупка по сниженной цене
    d = funnel.open_pay_link(token_of(btn.url))
    assert d.order.kind == "upsell" and d.order.amount == Decimal("1090") and d.order.items == ["mama"]
    assert funnel.handle_result(result_params(funnel, d.order))[0] == 200
    await funnel.drain()
    assert "Курс.pdf" in messenger.files_to(U)
    assert db.get_offer(offer["id"]).status == "accepted"
    # напоминание уже не уйдёт
    messenger.clear()
    clock.advance(hours=22)
    await funnel.process_due()
    assert messenger.to(U) == []


async def test_upsell_expires_and_reminder_once(funnel, messenger, db, clock):
    await pay(funnel, "s", "plan2027")
    url = pay_buttons(messenger.to(U)[-1])[0].url
    messenger.clear()
    clock.advance(hours=21, minutes=1)  # за 3 ч до конца — напоминание
    await funnel.process_due()
    assert [m["text"] for m in messenger.to(U)] == ["Напоминаю: 1 090 ₽ до 30.11 в 12:00 (МСК)"]
    clock.advance(hours=1)
    await funnel.process_due()
    assert len(messenger.to(U)) == 1  # не больше одного напоминания
    clock.advance(hours=3)  # срок вышел
    assert funnel.open_pay_link(token_of(url)).page == "expired"


async def test_upsell_shown_only_once(funnel, messenger, db):
    await pay(funnel, "s", "plan2027")
    await pay(funnel, "s", "slogi")
    assert db.one("SELECT COUNT(*) c FROM offers")["c"] == 1
    assert db.one("SELECT COUNT(*) c FROM events WHERE event='upsell_shown'")["c"] == 1


async def test_no_upsell_if_already_owned(funnel, db):
    await pay(funnel, "s", "mama")
    await pay(funnel, "s", "slogi")
    assert db.one("SELECT COUNT(*) c FROM offers")["c"] == 0


async def test_no_upsell_after_mama(funnel, db):
    await pay(funnel, "s", "mama")
    assert db.one("SELECT COUNT(*) c FROM offers")["c"] == 0


async def test_upsell_link_of_other_user_rejected(funnel, messenger, db):
    await pay(funnel, "s", "plan2027")
    offer = db.q("SELECT * FROM offers")[0]
    stolen = funnel.pay_link("u", "mama", 222, offer["id"])
    assert funnel.open_pay_link(token_of(stolen)).page == "invalid"


# ---------------------------------------------------------------- /stats


async def test_stats(funnel, messenger, db):
    await funnel.start(U, None, None, "plan2027")
    await funnel.start(222, None, None, "plan2027")
    await funnel.start(333, None, None, "slogi")
    await pay(funnel, "s", "plan2027", U)                  # 990 + разовое предложение показано
    offer = db.q("SELECT * FROM offers WHERE tg_id=?", (U,))[0]
    await pay(funnel, "u", "mama", U, offer["id"])          # принято: 1090
    await pay(funnel, "b", "plan2027", 222)                 # пакет: 1990 (доплата 1000)
    funnel.s.rk_is_test = True
    await pay(funnel, "s", "slogi", 333)                    # тестовая оплата не в выручке
    text = funnel.stats_text()
    assert "Пакеты: 1 / 1, выручка 1 990 ₽, из неё доплата за второй продукт 1 000 ₽" in text
    assert "Разовое предложение: показано 1, принято 1 / 1 (100.0%), выручка 1 090 ₽" in text
    assert "Итого с доп. продаж: 2 090 ₽" in text
    assert "Вся выручка: 4 070 ₽" in text
    assert "Тестовых оплат IsTest=1 не учтено: 1" in text
    assert "Лиды: 2 / 2" in text  # планер
    with_test = funnel.stats_text(include_test=True)
    assert "Вся выручка: 5 060 ₽" in with_test
