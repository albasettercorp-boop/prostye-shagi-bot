"""Слой aiogram без сети: маршрутизация апдейтов, setMyCommands со scope, отправка файлов с кэшем file_id."""
from __future__ import annotations

from datetime import datetime

from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.methods import AnswerCallbackQuery, SendDocument, SendMessage, SetMyCommands
from aiogram.types import (
    BotCommandScopeChat,
    BotCommandScopeDefault,
    CallbackQuery,
    Chat,
    Document,
    Message,
    Update,
    User,
)

from app.bot_handlers import build_router, setup_commands
from app.sender import TelegramMessenger
from conftest import ADMIN

U = 111


class FakeSession(BaseSession):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list = []

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        chat = Chat(id=getattr(method, "chat_id", 1) or 1, type="private")
        if isinstance(method, SendMessage):
            return Message(message_id=len(self.calls), date=datetime.now(), chat=chat, text=method.text)
        if isinstance(method, SendDocument):
            return Message(message_id=len(self.calls), date=datetime.now(), chat=chat,
                           document=Document(file_id=f"FILEID{len(self.calls)}", file_unique_id="u"))
        return True

    async def stream_content(self, *a, **kw):  # pragma: no cover
        yield b""

    async def close(self) -> None:
        pass


def make_bot() -> tuple[Bot, FakeSession]:
    session = FakeSession()
    return Bot("123456:TEST-TOKEN", session=session), session


def msg_update(text: str, uid: int = U) -> Update:
    user = User(id=uid, is_bot=False, first_name="Анна", username="anna")
    return Update(update_id=1, message=Message(
        message_id=1, date=datetime.now(), chat=Chat(id=uid, type="private"), from_user=user, text=text))


def cb_update(data: str, uid: int = U) -> Update:
    user = User(id=uid, is_bot=False, first_name="Анна")
    msg = Message(message_id=1, date=datetime.now(), chat=Chat(id=uid, type="private"), text="x")
    return Update(update_id=2, callback_query=CallbackQuery(
        id="cb1", from_user=user, chat_instance="ci", data=data, message=msg))


async def test_deeplink_routed_to_funnel(funnel, messenger):
    bot, _ = make_bot()
    dp = Dispatcher()
    dp.include_router(build_router(funnel))
    await dp.feed_update(bot, msg_update("/start plan2027"))
    assert messenger.files_to(U) == ["Лид планер.pdf"]


async def test_callbacks_and_files(funnel, messenger):
    bot, session = make_bot()
    dp = Dispatcher()
    dp.include_router(build_router(funnel))
    await dp.feed_update(bot, cb_update("buy:plan2027"))
    assert any(isinstance(c, AnswerCallbackQuery) for c in session.calls)
    pay_msg = messenger.to(U)[-1]
    assert len(pay_msg["kb"]) == 2  # продукт и пакет
    await dp.feed_update(bot, msg_update("/files"))
    assert messenger.to(U)[-2]["text"] == "Покупок нет"


async def test_stats_only_for_admin(funnel, messenger):
    bot, session = make_bot()
    dp = Dispatcher()
    dp.include_router(build_router(funnel))
    await dp.feed_update(bot, msg_update("/stats", uid=U))
    assert not any(isinstance(c, SendMessage) for c in session.calls)
    await dp.feed_update(bot, msg_update("/stats", uid=ADMIN))
    sent = [c for c in session.calls if isinstance(c, SendMessage)]
    assert sent and sent[-1].text.startswith("Статистика")


async def test_set_my_commands_scopes():
    bot, session = make_bot()
    await setup_commands(bot, (ADMIN,))
    calls = [c for c in session.calls if isinstance(c, SetMyCommands)]
    assert isinstance(calls[0].scope, BotCommandScopeDefault)
    assert [c.command for c in calls[0].commands] == ["start", "files", "help"]
    assert isinstance(calls[1].scope, BotCommandScopeChat) and calls[1].scope.chat_id == ADMIN
    assert [c.command for c in calls[1].commands] == ["start", "files", "help", "stats", "day", "src", "notify_release", "reply"]


async def test_notify_release_admin_only_and_carestop_and_code_word(funnel, messenger):
    bot, session = make_bot()
    dp = Dispatcher()
    dp.include_router(build_router(funnel))
    await dp.feed_update(bot, msg_update("/notify_release mama", uid=U))
    assert not any(isinstance(c, SendMessage) for c in session.calls)
    await dp.feed_update(bot, msg_update("/notify_release mama", uid=ADMIN))
    sent = [c for c in session.calls if isinstance(c, SendMessage)]
    assert sent and sent[-1].text.startswith("Рассылка «Курс»: в очереди 0")
    # кодовое слово, написанное прямо в бот
    await dp.feed_update(bot, msg_update("Старт!"))
    assert messenger.files_to(U) == ["Лид курс.pdf"]
    # кнопка «Не напоминать» под напоминанием покупателю
    await dp.feed_update(bot, cb_update("carestop:plan2027"))
    assert funnel.db.is_care_optout(U, "plan2027")
    assert messenger.to(U)[-1]["text"] == "Больше не напоминаю про Планер"


async def test_send_file_caches_file_id(funnel, db, catalog):
    bot, session = make_bot()
    m = TelegramMessenger(bot, db)
    spec = catalog.get("mama").paid
    assert await m.send_file(U, spec, "c") == "ok"
    assert await m.send_file(U, spec, "c") == "ok"
    docs = [c for c in session.calls if isinstance(c, SendDocument)]
    assert not isinstance(docs[0].document, str)        # первый раз — загрузка файла
    assert docs[1].document == "FILEID1"                 # дальше — по file_id


async def test_day_command_admin_only(funnel, messenger):
    bot, session = make_bot()
    dp = Dispatcher()
    dp.include_router(build_router(funnel))
    await dp.feed_update(bot, msg_update("/day", uid=U))
    assert not any(isinstance(c, SendMessage) for c in session.calls)
    await dp.feed_update(bot, msg_update("/day сегодня", uid=ADMIN))
    sent = [c for c in session.calls if isinstance(c, SendMessage)]
    assert sent and sent[-1].text.startswith("📊 Сводка за 29.11")
    await dp.feed_update(bot, msg_update("/day 28.11", uid=ADMIN))
    sent = [c for c in session.calls if isinstance(c, SendMessage)]
    assert sent[-1].text.startswith("📊 Сводка за 28.11")
    await dp.feed_update(bot, msg_update("/day ерунда", uid=ADMIN))
    sent = [c for c in session.calls if isinstance(c, SendMessage)]
    assert sent[-1].text.startswith("Формат:")


async def test_src_command_admin_only(funnel, messenger):
    await funnel.start(777, None, None, "plan2027-r1")
    bot, session = make_bot()
    dp = Dispatcher()
    dp.include_router(build_router(funnel))
    await dp.feed_update(bot, msg_update("/src", uid=U))
    assert not any(isinstance(c, SendMessage) for c in session.calls)
    await dp.feed_update(bot, msg_update("/src", uid=ADMIN))
    sent = [c for c in session.calls if isinstance(c, SendMessage)]
    assert sent and sent[-1].text.startswith("🔗 Откуда пришли")
    assert "r1 — пришли 1, оплат 0" in sent[-1].text


async def test_buyer_pdf_forwarded_to_admin(funnel, messenger, db):
    """20.12.2026: купивший прислал PDF — бот пересылает файл админу и пишет подпись с id и /reply."""
    from aiogram.methods import ForwardMessage
    funnel.catalog.get("mama").forward_buyer_messages = True
    o = db.create_order(tg_id=U, product_key="mama", items=["mama"], kind="single", amount=1, base_amount=1,
                        is_test=True, now=funnel.now())
    db.mark_paid(o.id, funnel.now(), "1.00", "0", "test")
    bot, session = make_bot()
    dp = Dispatcher()
    dp.include_router(build_router(funnel))
    user = User(id=U, is_bot=False, first_name="Анна", username="anna")
    upd = Update(update_id=5, message=Message(
        message_id=7, date=datetime.now(), chat=Chat(id=U, type="private"), from_user=user,
        document=Document(file_id="F", file_unique_id="u", file_name="мой_файл.pdf"), caption="проверь"))
    await dp.feed_update(bot, upd)
    fw = [c for c in session.calls if isinstance(c, ForwardMessage)]
    assert [(c.chat_id, c.from_chat_id, c.message_id) for c in fw] == [(ADMIN, U, 7)]
    [a] = messenger.to(ADMIN)
    assert "Файл на проверку" in a["text"] and f"/reply {U}" in a["text"] and "проверь" in a["text"]
