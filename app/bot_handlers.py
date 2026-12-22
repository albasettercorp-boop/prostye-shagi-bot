"""Обработчики Telegram (aiogram 3). Тонкий слой: вся логика — в Funnel."""
from __future__ import annotations

from datetime import date, timedelta

import logging

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    BotCommand,
    BotCommandScopeChat,
    BotCommandScopeDefault,
    CallbackQuery,
    Message,
)

from .funnel import Funnel

log = logging.getLogger(__name__)

USER_COMMANDS = [
    BotCommand(command="start", description="Начать"),
    BotCommand(command="files", description="Получить купленные файлы ещё раз"),
    BotCommand(command="help", description="Помощь, оферта и контакты"),
]
ADMIN_COMMANDS = USER_COMMANDS + [
    BotCommand(command="stats", description="Статистика: лиды, оплаты, выручка"),
    BotCommand(command="day", description="Сводка за день по продуктам: /day, /day сегодня, /day 05.12"),
    BotCommand(command="src", description="Откуда пришли: заявки и оплаты по меткам ссылок (роликам)"),
    BotCommand(command="notify_release", description="Разослать покупателям: вышли новые материалы"),
    BotCommand(command="reply", description="Ответить человеку от имени бота: /reply <id> текст"),
]


async def setup_commands(bot: Bot, admin_ids: tuple[int, ...]) -> None:
    """setMyCommands: общие команды для всех + /stats только в чате админа.
    https://core.telegram.org/bots/api#setmycommands , BotCommandScopeChat."""
    await bot.set_my_commands(USER_COMMANDS, scope=BotCommandScopeDefault())
    for admin in admin_ids:
        try:
            await bot.set_my_commands(ADMIN_COMMANDS, scope=BotCommandScopeChat(chat_id=admin))
        except Exception as e:  # админ ещё не нажимал /start у бота — Telegram не знает чат
            log.warning("Не удалось поставить админ-команды для %s: %s (нажмите /start в боте)", admin, e)


def build_router(funnel: Funnel) -> Router:
    r = Router(name="main")
    admins = set(funnel.s.admin_ids)

    async def seen(handler, event, data):
        """Любое сообщение или нажатие от человека снимает флаг «заблокировал бота»."""
        if event.from_user:
            funnel.user_seen(event.from_user.id)
        return await handler(event, data)

    r.message.outer_middleware(seen)
    r.callback_query.outer_middleware(seen)

    @r.message(CommandStart())
    async def on_start(message: Message, command: CommandObject) -> None:
        u = message.from_user
        if not u:
            return
        sent_at = message.date.timestamp() if message.date else None
        await funnel.start(u.id, u.username, u.first_name, command.args, sent_at=sent_at)

    @r.message(Command("files"))
    async def on_files(message: Message) -> None:
        if message.from_user:
            await funnel.resend_files(message.from_user.id)

    @r.message(Command("help"))
    async def on_help(message: Message) -> None:
        if message.from_user:
            await funnel.help(message.from_user.id)

    @r.message(Command("stats"))
    async def on_stats(message: Message, command: CommandObject) -> None:
        if not message.from_user or message.from_user.id not in admins:
            return  # для остальных команды как будто нет
        include_test = (command.args or "").strip().lower() in ("test", "тест")
        await message.answer(funnel.stats_text(include_test=include_test))

    @r.message(Command("day"))
    async def on_day(message: Message, command: CommandObject) -> None:
        if not message.from_user or message.from_user.id not in admins:
            return
        arg = (command.args or "").strip().lower()
        include_test = "тест" in arg or "test" in arg
        arg = arg.replace("тест", "").replace("test", "").strip()
        today = funnel.today()
        if arg in ("", "вчера"):
            day = today - timedelta(days=1)
        elif arg == "сегодня":
            day = today
        else:
            try:
                dd, mm = (int(x) for x in arg.split(".")[:2])
                day = date(today.year, mm, dd)
                if day > today:
                    day = date(today.year - 1, mm, dd)
            except (ValueError, TypeError):
                await message.answer("Формат: /day, /day сегодня или /day ДД.ММ")
                return
        await message.answer(funnel.daily_report_text(day, include_test=include_test))

    @r.message(Command("src"))
    async def on_src(message: Message, command: CommandObject) -> None:
        if not message.from_user or message.from_user.id not in admins:
            return
        include_test = (command.args or "").strip().lower() in ("test", "тест")
        await message.answer(funnel.sources_text(include_test=include_test))

    @r.message(Command("notify_release"))
    async def on_notify_release(message: Message, command: CommandObject) -> None:
        if not message.from_user or message.from_user.id not in admins:
            return
        await message.answer(funnel.notify_release_text(command.args))

    @r.message(Command("reply"))
    async def on_reply(message: Message, command: CommandObject) -> None:
        if not message.from_user or message.from_user.id not in admins:
            return  # для остальных команды как будто нет
        await message.answer(await funnel.admin_reply(command.args))

    @r.message(Command("reset"))
    async def on_reset(message: Message, command: CommandObject) -> None:
        if not message.from_user or message.from_user.id not in admins:
            return  # для остальных команды как будто нет
        await message.answer(funnel.reset_self_text(message.from_user.id, command.args))

    @r.callback_query(F.data.startswith("prod:"))
    async def on_product(cb: CallbackQuery) -> None:
        await cb.answer()
        await funnel.open_product(cb.from_user.id, cb.data.split(":", 1)[1])

    @r.callback_query(F.data.startswith("buy:"))
    async def on_buy(cb: CallbackQuery) -> None:
        await cb.answer()
        await funnel.show_pay_screen(cb.from_user.id, cb.data.split(":", 1)[1])

    @r.callback_query(F.data.startswith("look:"))
    async def on_look(cb: CallbackQuery) -> None:
        await cb.answer()
        await funnel.show_pay_screen(cb.from_user.id, cb.data.split(":", 1)[1], via="look")

    @r.callback_query(F.data.startswith("faq:"))
    async def on_faq(cb: CallbackQuery) -> None:
        await cb.answer()
        await funnel.show_faq(cb.from_user.id, cb.data.split(":", 1)[1])

    @r.callback_query(F.data.startswith("type:"))
    async def on_type(cb: CallbackQuery) -> None:
        await cb.answer()
        parts = cb.data.split(":")
        if len(parts) == 3:
            await funnel.show_type(cb.from_user.id, parts[1], parts[2])

    @r.callback_query(F.data.startswith("get:"))
    async def on_consent(cb: CallbackQuery) -> None:
        await cb.answer()
        await funnel.consent_given(cb.from_user.id, cb.data.split(":", 1)[1])

    # ---- самотест: ответ на кнопку — после работы, чтобы показать подсказку («этот вопрос уже позади»)
    def msg_id(cb: CallbackQuery) -> int | None:
        return cb.message.message_id if cb.message else None

    @r.callback_query(F.data.startswith("qs:"))
    async def on_quiz_start(cb: CallbackQuery) -> None:
        toast = None
        try:
            toast = await funnel.quiz_start(cb.from_user.id, cb.data.split(":", 1)[1], msg_id(cb))
        finally:
            await cb.answer(toast)

    @r.callback_query(F.data.startswith("q:"))
    async def on_quiz_answer(cb: CallbackQuery) -> None:
        toast = None
        try:
            parts = cb.data.split(":")
            if len(parts) == 4 and parts[2].isdigit() and parts[3].isdigit():
                toast = await funnel.quiz_answer(cb.from_user.id, parts[1], int(parts[2]), int(parts[3]), msg_id(cb))
        finally:
            await cb.answer(toast)

    @r.callback_query(F.data.startswith("qt:"))
    async def on_quiz_pick(cb: CallbackQuery) -> None:
        toast = None
        try:
            parts = cb.data.split(":")
            if len(parts) == 3:
                toast = await funnel.quiz_pick(cb.from_user.id, parts[1], parts[2], msg_id(cb))
        finally:
            await cb.answer(toast)

    @r.callback_query(F.data.startswith("qo:"))
    async def on_quiz_offer(cb: CallbackQuery) -> None:
        toast = None
        try:
            toast = await funnel.quiz_offer(cb.from_user.id, cb.data.split(":", 1)[1], msg_id(cb))
        finally:
            await cb.answer(toast)

    @r.callback_query(F.data.startswith("mo:"))
    async def on_magnet_offer(cb: CallbackQuery) -> None:
        toast = None
        try:
            toast = await funnel.magnet_offer(cb.from_user.id, cb.data.split(":", 1)[1], msg_id(cb))
        finally:
            await cb.answer(toast)

    @r.callback_query(F.data.startswith("pq:"))
    async def on_pre_question(cb: CallbackQuery) -> None:
        toast = None
        try:
            parts = cb.data.split(":")
            if len(parts) == 3 and parts[2].isdigit():
                toast = await funnel.pre_answer(cb.from_user.id, parts[1], int(parts[2]), msg_id(cb))
        finally:
            await cb.answer(toast)

    @r.callback_query(F.data.startswith("pqp:"))
    async def on_prompt_fallback(cb: CallbackQuery) -> None:
        toast = None
        try:
            toast = await funnel.send_prompt_block(cb.from_user.id, cb.data.split(":", 1)[1])
        finally:
            await cb.answer(toast)

    @r.callback_query(F.data.startswith("stop:"))
    async def on_stop(cb: CallbackQuery) -> None:
        await cb.answer()
        await funnel.stop_reminders(cb.from_user.id, cb.data.split(":", 1)[1])

    @r.callback_query(F.data.startswith("carestop:"))
    async def on_care_stop(cb: CallbackQuery) -> None:
        await cb.answer()
        await funnel.care_stop(cb.from_user.id, cb.data.split(":", 1)[1])

    @r.callback_query()
    async def on_other_cb(cb: CallbackQuery) -> None:
        await cb.answer()

    @r.message()
    async def on_any(message: Message) -> None:
        u = message.from_user
        if not u:
            return
        if message.text is None and (message.document or message.photo) and funnel.buyer_forward_products(u.id):
            # Купивший прислал файл (проверка файла, 20.12.2026): сам файл — админам, подпись с id — следом
            for admin in admins:
                try:
                    await message.forward(admin)
                except Exception:  # noqa: BLE001 — пересылка админу не должна ронять бота
                    log.exception("Не удалось переслать файл покупателя %s админу %s", u.id, admin)
            is_pdf = bool(message.document and (message.document.file_name or "").lower().endswith(".pdf"))
            await funnel.buyer_file(u.id, u.username, u.first_name, message.caption, is_pdf or bool(message.document))
            return
        await funnel.handle_text(u.id, u.username, u.first_name, message.text)

    return r
