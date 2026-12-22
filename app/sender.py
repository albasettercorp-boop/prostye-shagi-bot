"""Отправка сообщений через aiogram (реализация интерфейса Messenger)."""
from __future__ import annotations

import asyncio
import logging

from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.types import CopyTextButton, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto, WebAppInfo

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
            elif b.web_app:
                btns.append(InlineKeyboardButton(text=b.text, web_app=WebAppInfo(url=b.web_app)))
            elif b.copy:
                btns.append(InlineKeyboardButton(text=b.text, copy_text=CopyTextButton(text=b.copy)))
            else:
                btns.append(InlineKeyboardButton(text=b.text, callback_data=b.callback or "noop"))
        rows.append(btns)
    return InlineKeyboardMarkup(inline_keyboard=rows)


class TelegramMessenger:
    def __init__(self, bot: Bot, db: DB):
        self.bot = bot
        self.db = db
        # сколько раз отправка не удалась из-за сети (Telegram недоступен) — по этому выдача
        # оплаченного заказа понимает, что виновата связь, и повторяет без ограничения попыток
        self.net_failures = 0
        self.sent_ok = 0

    async def _call(self, tg_id: int, fn, *args, **kwargs) -> tuple[str, object]:
        net_error = False
        for attempt in range(3):
            try:
                res = await fn(*args, **kwargs)
                self.sent_ok += 1
                return OK, res
            except TelegramForbiddenError:
                log.info("Пользователь %s заблокировал бота", tg_id)
                return BLOCKED, None
            except TelegramRetryAfter as e:
                await asyncio.sleep(min(e.retry_after, 30) + 1)
            except (TelegramNetworkError, TelegramServerError) as e:  # сеть или 5xx у Telegram — подождать и повторить
                net_error = isinstance(e, TelegramNetworkError)
                await asyncio.sleep(2 * (attempt + 1))
            except TelegramBadRequest as e:
                if "chat not found" in str(e).lower():
                    return BLOCKED, None
                if "message is not modified" in str(e).lower():  # правка тем же текстом — уже так и есть
                    return OK, None
                log.error("Telegram BadRequest для %s: %s", tg_id, e)
                return ERROR, e
            except (TelegramAPIError, OSError) as e:
                # Прочие ответы Telegram и нечитаемый файл раньше вылетали исключением: выдача оплаченного
                # заказа повторялась каждый проход планировщика («Спасибо» каждые 20 с), админ не узнавал.
                log.error("Ошибка отправки для %s: %r", tg_id, e)
                return ERROR, e
        if net_error:
            self.net_failures += 1
            log.warning("Telegram недоступен: не удалось отправить %s после 3 попыток", tg_id)
        return ERROR, None

    async def send_text(self, tg_id: int, text: str, keyboard: Keyboard | None = None) -> str:
        status, _ = await self.send_text_id(tg_id, text, keyboard)
        return status

    async def send_text_id(self, tg_id: int, text: str, keyboard: Keyboard | None = None) -> tuple[str, int | None]:
        """Как send_text, но ещё и message_id отправленного сообщения (вопрос самотеста потом меняем на месте)."""
        status, msg = await self._call(
            tg_id, self.bot.send_message, chat_id=tg_id, text=text, reply_markup=to_markup(keyboard),
            disable_web_page_preview=True,
        )
        return status, getattr(msg, "message_id", None) if status == OK else None

    async def edit_text(self, tg_id: int, message_id: int, text: str, keyboard: Keyboard | None = None) -> str:
        """editMessageText: следующий вопрос самотеста в том же сообщении, чат не засоряется.
        https://core.telegram.org/bots/api#editmessagetext . Без keyboard кнопки у сообщения убираются.
        ERROR (сообщение удалено, слишком старое) — вызывающий шлёт новое сообщение."""
        status, _ = await self._call(
            tg_id, self.bot.edit_message_text, chat_id=tg_id, message_id=message_id, text=text,
            reply_markup=to_markup(keyboard), disable_web_page_preview=True,
        )
        return status

    async def remove_keyboard(self, tg_id: int, message_id: int) -> str:
        """Убрать кнопки у старого сообщения с вопросом (editMessageReplyMarkup без reply_markup)."""
        status, _ = await self._call(tg_id, self.bot.edit_message_reply_markup, chat_id=tg_id, message_id=message_id)
        return status

    async def delete_message(self, tg_id: int, message_id: int) -> str:
        """Убрать сообщение бота (deleteMessage): последний вопрос самотеста, когда итог пришёл картинкой.
        Telegram даёт удалить своё сообщение в течение 48 часов; не вышло — ERROR, вызывающий снимет кнопки."""
        status, _ = await self._call(tg_id, self.bot.delete_message, chat_id=tg_id, message_id=message_id)
        return status

    async def send_file(self, tg_id: int, spec: FileSpec, caption: str = "",
                        keyboard: Keyboard | None = None) -> str:
        try:
            st = spec.path.stat()
        except OSError as e:  # файл удалили или заменяют прямо сейчас
            log.error("Файл %s недоступен: %r", spec.path, e)
            return ERROR
        key = str(spec.path)
        thumb = spec.thumb if spec.thumb and spec.thumb.is_file() else None
        if thumb:   # обложка входит в загруженный файл: сменилась обложка — грузим файл заново
            key += f"|thumb:{thumb.stat().st_mtime:.0f}"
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
            thumbnail=FSInputFile(thumb, filename=thumb.name) if thumb else None,
            caption=caption or None, reply_markup=markup,
        )
        if status == OK and msg is not None and getattr(msg, "document", None):
            self.db.put_file_id(key, st.st_size, st.st_mtime, msg.document.file_id)
        return status

    async def send_video(self, tg_id: int, spec: FileSpec, caption: str = "",
                         keyboard: Keyboard | None = None) -> str:
        """Видео-урок с подписью и кнопкой. Загрузка через Bot API — до 50 МБ, поэтому ролик кладём сжатым.
        file_id кэшируем отдельно от документов (ключ «video:<путь>»)."""
        try:
            st = spec.path.stat()
        except OSError as e:
            log.error("Видео %s недоступно: %r", spec.path, e)
            return ERROR
        key = f"video:{spec.path}"
        thumb = spec.thumb if spec.thumb and spec.thumb.is_file() else None
        dims = {k: v for k, v in (("width", spec.width), ("height", spec.height), ("duration", spec.duration)) if v}
        if dims or thumb:   # размеры и обложка хранятся с загруженным файлом: сменились — грузим заново
            key += f"|{spec.width}x{spec.height}x{spec.duration}"
            if thumb:
                key += f"|thumb:{thumb.stat().st_mtime:.0f}"
        markup = to_markup(keyboard)
        cached = self.db.get_file_id(key, st.st_size, st.st_mtime)
        if cached:
            status, _ = await self._call(tg_id, self.bot.send_video, chat_id=tg_id, video=cached,
                                         caption=caption or None, reply_markup=markup, supports_streaming=True)
            if status != ERROR:
                return status
            self.db.drop_file_id(key)
        status, msg = await self._call(tg_id, self.bot.send_video, chat_id=tg_id,
                                       video=FSInputFile(spec.path, filename=spec.filename),
                                       thumbnail=FSInputFile(thumb, filename=thumb.name) if thumb else None,
                                       caption=caption or None, reply_markup=markup, supports_streaming=True,
                                       request_timeout=600, **dims)
        if status == OK and msg is not None and getattr(msg, "video", None):
            self.db.put_file_id(key, st.st_size, st.st_mtime, msg.video.file_id)
        return status

    # ------------------------------------------------------------ фото и альбом превью
    # file_id фото кэшируем отдельно от документов (ключ «photo:<путь>»): file_id документа для sendPhoto не годится.

    @staticmethod
    def _photo_key(spec: FileSpec) -> str:
        return f"photo:{spec.path}"

    async def send_photo(self, tg_id: int, spec: FileSpec, caption: str = "",
                         keyboard: Keyboard | None = None) -> str:
        """Фото с подписью (дожим через 24 часа). Подпись — до 1024 знаков, разметка HTML (как у текста)."""
        try:
            st = spec.path.stat()
        except OSError as e:
            log.error("Фото %s недоступно: %r", spec.path, e)
            return ERROR
        key = self._photo_key(spec)
        markup = to_markup(keyboard)
        cached = self.db.get_file_id(key, st.st_size, st.st_mtime)
        if cached:
            status, _ = await self._call(tg_id, self.bot.send_photo, chat_id=tg_id, photo=cached,
                                         caption=caption or None, reply_markup=markup)
            if status != ERROR:
                return status
            self.db.drop_file_id(key)
        status, msg = await self._call(tg_id, self.bot.send_photo, chat_id=tg_id,
                                       photo=FSInputFile(spec.path, filename=spec.filename),
                                       caption=caption or None, reply_markup=markup)
        if status == OK and msg is not None and getattr(msg, "photo", None):
            self.db.put_file_id(key, st.st_size, st.st_mtime, msg.photo[-1].file_id)
        return status

    async def send_album(self, tg_id: int, specs: list[FileSpec], caption: str = "") -> str:
        """Альбом из 2-10 фото (sendMediaGroup). Подпись — у первого фото; кнопок у альбома не бывает."""
        try:
            stats = [(spec, spec.path.stat()) for spec in specs]
        except OSError as e:
            log.error("Фото альбома недоступно: %r", e)
            return ERROR

        def media(use_cache: bool) -> list[InputMediaPhoto]:
            items = []
            for i, (spec, st) in enumerate(stats):
                cached = self.db.get_file_id(self._photo_key(spec), st.st_size, st.st_mtime) if use_cache else None
                items.append(InputMediaPhoto(media=cached or FSInputFile(spec.path, filename=spec.filename),
                                             caption=(caption or None) if i == 0 else None))
            return items

        any_cached = any(self.db.get_file_id(self._photo_key(sp), st.st_size, st.st_mtime) for sp, st in stats)
        status, msgs = await self._call(tg_id, self.bot.send_media_group, chat_id=tg_id, media=media(True))
        if status == ERROR and any_cached:  # file_id устарел — загрузим фото заново
            for spec, _ in stats:
                self.db.drop_file_id(self._photo_key(spec))
            status, msgs = await self._call(tg_id, self.bot.send_media_group, chat_id=tg_id, media=media(False))
        if status == OK and msgs:
            for (spec, st), m in zip(stats, msgs):
                if getattr(m, "photo", None):
                    self.db.put_file_id(self._photo_key(spec), st.st_size, st.st_mtime, m.photo[-1].file_id)
        return status
