"""Регрессия на баги, найденные сквозной проверкой «Анти-слив планер 2027» (docs/e2e_report.md)."""
from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

from aiogram.exceptions import TelegramServerError
from aiogram.methods import SendDocument

from app import robokassa as rk
from app import sender as sender_mod
from app.config import FileSpec
from app.funnel import ERROR, Funnel
from app.sender import TelegramMessenger
from conftest import ADMIN, FakeMessenger
from test_bot_layer import FakeSession, cb_update, make_bot, msg_update

U = 111


class SlowMessenger(FakeMessenger):
    """Как настоящий Telegram: отправка файла занимает время и уступает цикл другим апдейтам."""

    async def send_file(self, tg_id, spec, caption="", keyboard=None):
        await asyncio.sleep(0.01)
        return await super().send_file(tg_id, spec, caption, keyboard)


def paid_files(messenger, tg=U):
    return [f for f in messenger.files_to(tg) if not f.startswith("Лид")]


def open_order(funnel, key="plan2027", tg=U):
    d = funnel.open_pay_link(funnel.pay_link("s", key, tg).rsplit("/", 1)[1])
    assert d.action == "redirect", d.page
    return d.order


def result(order, password2="live_p2"):
    p = {"OutSum": f"{order.amount:.6f}", "InvId": str(order.id), "Shp_kind": order.kind,
         "Shp_product": order.product_key, "Shp_tg": str(order.tg_id)}
    p["SignatureValue"] = rk.sign_result_for_tests(p, password2)
    return p


# ---------------------------------------------------------------- drain


def test_drain_returns_when_task_already_finished(settings, catalog, db, messenger, clock):
    """Python 3.12+: gather по уже завершённой задаче не уступает цикл — drain() крутился вечно
    (так зависала остановка бота в main.py, если выдача только что закончилась)."""
    f = Funnel(settings, catalog, db, messenger, clock=clock)

    async def scenario():
        async def quick():
            return 1
        f.spawn(quick())
        await asyncio.sleep(0)   # задача завершилась, а её done-callback (discard) ещё в очереди
        await f.drain()

    t = threading.Thread(target=lambda: asyncio.run(scenario()), daemon=True)
    t.start()
    t.join(5)
    assert not t.is_alive(), "drain() завис"


# ---------------------------------------------------------------- двойные отправки


async def test_double_tap_consent_sends_magnet_once(settings, catalog, db, clock):
    m = SlowMessenger()
    settings.consent_mode = "click"
    f = Funnel(settings, catalog, db, m, clock=clock)
    await f.start(U, None, None, "plan2027")
    await asyncio.gather(f.consent_given(U, "plan2027"), f.consent_given(U, "plan2027"))
    assert m.files_to(U) == ["Лид планер.pdf"]
    clock.advance(minutes=2)                      # позже минуты — человек просит файл снова: присылаем
    await f.consent_given(U, "plan2027")
    assert m.files_to(U) == ["Лид планер.pdf", "Лид планер.pdf"]
    assert db.one("SELECT COUNT(*) c FROM scheduled WHERE kind='followup'")["c"] == 1   # дожимы не задвоены


async def test_files_during_delivery_not_duplicated(settings, catalog, db, clock):
    m = SlowMessenger()
    f = Funnel(settings, catalog, db, m, clock=clock)
    order = open_order(f)
    assert f.handle_result(result(order))[0] == 200     # выдача ушла в фон и грузит файл
    await asyncio.sleep(0)
    await f.resend_files(U)                             # человек жмёт /files, пока файл грузится
    await f.drain()
    assert paid_files(m) == ["Планер.pdf"]
    assert [x["text"] for x in m.to(U) if x["type"] == "text"].count("Спасибо") == 1


async def test_unblocked_user_files_delivers_pending_order_once(funnel, messenger, db, clock):
    """Заблокировал бота до выдачи, разблокировал и написал /files: раньше файлы приходили, но заказ так и
    оставался «не выдан» (напоминания не ставились, /stats показывал «оплачено, но не выдано»)."""
    messenger.blocked.add(U)
    order = open_order(funnel)
    funnel.handle_result(result(order))
    await funnel.drain()
    assert db.get_order(order.id).delivery_attempts == 1 and db.is_blocked(U)
    messenger.blocked.clear()
    funnel.user_seen(U)
    await funnel.resend_files(U)
    assert paid_files(messenger) == ["Планер.pdf"]
    assert db.get_order(order.id).delivered_at is not None
    assert db.one("SELECT COUNT(*) c FROM scheduled WHERE kind='care'")["c"] > 0
    clock.advance(minutes=30)
    await funnel.process_due()
    assert paid_files(messenger) == ["Планер.pdf"]      # планировщик не выдаёт второй раз


async def test_unblocked_user_link_delivers_pending_order_once(funnel, messenger, db, clock):
    """То же, но человек вернулся по ссылке ?start=plan2027: раньше файлы приходили дважды
    (сразу по ссылке и ещё раз от планировщика, уже со «Спасибо»)."""
    messenger.blocked.add(U)
    order = open_order(funnel)
    funnel.handle_result(result(order))
    await funnel.drain()
    messenger.blocked.clear()
    await funnel.start(U, "anna", "Анна", "plan2027")
    clock.advance(minutes=30)
    await funnel.process_due()
    assert paid_files(messenger) == ["Планер.pdf"]
    assert [x["text"] for x in messenger.to(U) if x["type"] == "text"].count("Спасибо") == 1


async def test_any_update_clears_blocked_flag(funnel, messenger, db):
    from aiogram import Dispatcher

    from app.bot_handlers import build_router
    bot, _ = make_bot()
    dp = Dispatcher()
    dp.include_router(build_router(funnel))
    db.set_blocked(U, True)
    await dp.feed_update(bot, cb_update("buy:plan2027"))   # нажал кнопку, не /start
    assert not db.is_blocked(U)
    db.set_blocked(U, True)
    await dp.feed_update(bot, msg_update("/files"))
    assert not db.is_blocked(U)


# ---------------------------------------------------------------- нет файла / сбои отправки


async def test_missing_extra_file_reported_to_admin(funnel, messenger, tmp_path):
    p = funnel.catalog.get("plan2027")
    phone = tmp_path / "files" / "plan_phone.pdf"
    phone.write_bytes(b"%PDF-1.4 test")
    p.paid_extra = [FileSpec(phone, "Телефон.pdf"), FileSpec(tmp_path / "files" / "нет_обоев.png", "Обои.png")]
    order = open_order(funnel)
    funnel.handle_result(result(order))
    await funnel.drain()
    assert paid_files(messenger) == ["Планер.pdf", "Телефон.pdf"]
    admin = [x["text"] for x in messenger.to(ADMIN) if x["text"].startswith("Оплата")]
    assert len(admin) == 1 and "НЕТ ДОП. ФАЙЛА" in admin[0] and "нет_обоев.png" in admin[0]


class BrokenFileMessenger(FakeMessenger):
    async def send_file(self, tg_id, spec, caption="", keyboard=None):
        raise RuntimeError("неожиданная ошибка")


async def test_unexpected_send_error_counts_attempt_and_alerts_admin(settings, catalog, db, clock):
    """Исключение при выдаче раньше вылетало из deliver_order: попытка не считалась, админ не знал,
    и каждый проход планировщика (20 с) снова слал «Спасибо»."""
    m = BrokenFileMessenger()
    f = Funnel(settings, catalog, db, m, clock=clock)
    order = open_order(f)
    f.handle_result(result(order))
    await f.drain()
    o = db.get_order(order.id)
    assert o.delivery_attempts == 1 and o.delivered_at is None
    assert any("ФАЙЛ НЕ ВЫДАН" in x["text"] for x in m.to(ADMIN))
    for _ in range(5):                                  # 5 проходов по 20 с — повтора ещё нет (пауза 2 мин)
        clock.advance(minutes=1 / 3)
        await f.process_due()
    assert [x["text"] for x in m.to(U)].count("Спасибо") == 1
    clock.advance(minutes=60)
    for _ in range(10):
        clock.advance(minutes=10)
        await f.process_due()
    assert db.get_order(order.id).delivery_attempts == 5     # не больше MAX_DELIVERY_ATTEMPTS


async def test_sender_server_error_and_missing_file_return_error(db, monkeypatch, tmp_path):
    async def no_sleep(_s):
        return None
    monkeypatch.setattr(sender_mod, "asyncio", SimpleNamespace(sleep=no_sleep))

    class ServerErrorSession(FakeSession):
        async def make_request(self, bot, method, timeout=None):
            self.calls.append(method)
            if isinstance(method, SendDocument):
                raise TelegramServerError(method=method, message="Internal Server Error")
            return await super().make_request(bot, method, timeout)

    from aiogram import Bot
    session = ServerErrorSession()
    tm = TelegramMessenger(Bot("123456:TEST-TOKEN", session=session), db)
    f = tmp_path / "a.pdf"
    f.write_bytes(b"%PDF-1.4 test")
    assert await tm.send_file(U, FileSpec(f, "А.pdf")) == ERROR
    assert sum(isinstance(c, SendDocument) for c in session.calls) == 3      # 5xx — три попытки, потом ERROR
    assert await tm.send_file(U, FileSpec(tmp_path / "нет.pdf", "Нет.pdf")) == ERROR


# ---------------------------------------------------------------- переменные в текстах продукта


async def test_product_texts_get_common_variables(funnel, messenger):
    p = funnel.catalog.get("plan2027")
    p.texts["pay_screen"] = '{title}: {price}. <a href="{offer_url}">Оферта</a>. Поддержка: {support}'
    p.texts["welcome"] = "Привет из {bot_name}"
    await funnel.show_pay_screen(U, "plan2027")
    assert messenger.to(U)[-1]["text"] == ('Планер: 990 ₽. <a href="https://pay.example.ru/offer.html">Оферта</a>. '
                                           'Поддержка: support@test.ru, +7 000')
    await funnel.start(U, None, None, "plan2027")
    assert messenger.to(U)[-2]["text"].startswith("Привет из Тест\n")   # дальше — строка об оферте (notice)
