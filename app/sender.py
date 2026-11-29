"""Отправка сообщений через aiogram (реализация интерфейса Messenger)."""
from __future__ import annotations

import asyncio
import logging

from aiogram import Bot
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
)
from aiogram.types import FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup

from .config import FileSpec
from .db import DB
from .funnel import BLOCKED, ERROR, OK, Keyboard

log = logging.getLogger(__name__)


def to_markup(keyboard: Keyboard | None) -> InlineKeyboardMarkup | None:
    if not keyboard:
        return None
    rows = []
    for row in keyboard:
        btns = []
        for b in row:
            if b.url:
                btns.append(InlineKeyboardButton(text=b.text, url=b.url))
            else:
                btns.append(InlineKeyboardButton(text=b.text, callback_data=b.callback or "noop"))
        rows.append(btns)
    return InlineKeyboardMarkup(inline_keyboard=rows)


class TelegramMessenger:
    def __init__(self, bot: Bot, db: DB):
        self.bot = bot
        self.db = db

    async def _call(self, tg_id: int, fn, *args, **kwargs) -> tuple[str, object]:
        for attempt in range(3):
            try:
                return OK, await fn(*args, **kwargs)
            except TelegramForbiddenError:
                log.info("Пользователь %s заблокировал бота", tg_id)
                return BLOCKED, None
            except TelegramRetryAfter as e:
                await asyncio.sleep(min(e.retry_after, 30) + 1)
            except TelegramNetworkError:
                await asyncio.sleep(2 * (attempt + 1))
            except TelegramBadRequest as e:
                if "chat not found" in str(e).lower():
                    return BLOCKED, None
                log.error("Telegram BadRequest для %s: %s", tg_id, e)
                return ERROR, e
        return ERROR, None

    async def send_text(self, tg_id: int, text: str, keyboard: Keyboard | None = None) -> str:
        status, _ = await self._call(
            tg_id, self.bot.send_message, chat_id=tg_id, text=text, reply_markup=to_markup(keyboard),
            disable_web_page_preview=True,
        )
        return status

    async def send_file(self, tg_id: int, spec: FileSpec, caption: str = "",
                        keyboard: Keyboard | None = None) -> str:
        st = spec.path.stat()
        key = str(spec.path)
        cached = self.db.get_file_id(key, st.st_size, st.st_mtime)
        markup = to_markup(keyboard)
        if cached:
            status, res = await self._call(
                tg_id, self.bot.send_document, chat_id=tg_id, document=cached,
                caption=caption or None, reply_markup=markup,
            )
            if status != ERROR:
                return status
            self.db.drop_file_id(key)  # file_id устарел — загрузим файл заново
        status, msg = await self._call(
            tg_id, self.bot.send_document, chat_id=tg_id,
            document=FSInputFile(spec.path, filename=spec.filename),
            caption=caption or None, reply_markup=markup,
        )
        if status == OK and msg is not None and getattr(msg, "document", None):
            self.db.put_file_id(key, st.st_size, st.st_mtime, msg.document.file_id)
        return status
