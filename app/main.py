"""Точка входа: один процесс = Telegram-бот (long polling) + HTTP-сервер + планировщик.

Запуск:  python -m app.main          (из папки проекта, с заполненным .env)
Проверка конфигурации без запуска:  python -m app.main --check
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
import sys
import time
from pathlib import Path

from dotenv import load_dotenv

from .config import PROJECT_ROOT, ConfigError, load_catalog, load_settings, missing_files

log = logging.getLogger("razdatchik")


def check(settings, catalog) -> int:
    problems = settings.check_for_run()
    files = missing_files(catalog)
    print(f"Бот: {catalog.bot_name}; продукты: {', '.join(catalog.products)}")
    if settings.payment_provider == "yookassa":
        print(f"Касса: ЮKassa, {settings.pay_mode_text}; shopId: {settings.yk_shop_id or '—'}; "
              f"уведомления: {settings.public_base_url}/yookassa/notify")
    else:
        print(f"Режим Robokassa: {'ТЕСТОВЫЙ (IsTest=1)' if settings.rk_is_test else 'БОЕВОЙ'}; "
              f"алгоритм подписи: {settings.rk_hash_algo}; Receipt: {'да' if settings.rk_send_receipt else 'нет'}")
    print(f"Вход: {'только по ссылке, без меню' if catalog.start_mode == 'link' else 'меню выбора продукта'} "
          f"(bot.start_mode: {catalog.start_mode})")
    for key, p in catalog.products.items():
        mark = "" if p.active else "  [неактивен — отвечает «скоро будет»]"
        if p.paused:
            mark = "  [на паузе — отвечает «продажи сейчас закрыты», купившим файл и напоминания как раньше]"
        if p.quiz and p.active:
            mark = (f"  [самотест в боте: {p.quiz.total} вопросов, типы: "
                    f"{', '.join(p.type_by_key(b.type_key).button for b in p.quiz.blocks)}]")
        print(f"  deep-link: https://t.me/{settings.bot_username or '<bot>'}?start={key}{mark}")
    for p in problems:
        print(f"[!] {p}")
    for f in files:
        print(f"[файл] {f}")
    if not problems and not files:
        print("Всё заполнено.")
    return 1 if problems else 0


def make_tg_session(settings):
    """Сессия к Telegram API: по умолчанию только IPv4 (на части VPS IPv6 есть, но не работает — запросы висят
    до таймаута), при необходимости — через прокси TG_PROXY."""
    import socket

    from aiogram.client.session.aiohttp import AiohttpSession

    session = AiohttpSession(proxy=settings.tg_proxy or None, timeout=settings.tg_timeout_sec)
    if settings.tg_force_ipv4 and not settings.tg_proxy:
        session._connector_init["family"] = socket.AF_INET
    return session


async def apply_profile(bot, catalog, state_file: Path) -> None:
    """Аватарка и описания бота из products.yaml (bot.avatar / description / short_description).
    Ставим только то, что изменилось с прошлого запуска (Telegram ограничивает частоту смены фото).
    Ошибка здесь не мешает боту работать."""
    import hashlib
    import json

    from aiogram.types import FSInputFile, InputProfilePhotoStatic
    try:
        state = json.loads(state_file.read_text()) if state_file.exists() else {}
    except (OSError, ValueError):
        state = {}
    want = {"description": catalog.description, "short_description": catalog.short_description}
    if catalog.avatar and catalog.avatar.is_file():
        want["avatar"] = hashlib.sha256(catalog.avatar.read_bytes()).hexdigest()
    changed = False
    try:
        if want["description"] and state.get("description") != want["description"]:
            await bot.set_my_description(description=want["description"])
            state["description"] = want["description"]; changed = True
        if want["short_description"] and state.get("short_description") != want["short_description"]:
            await bot.set_my_short_description(short_description=want["short_description"])
            state["short_description"] = want["short_description"]; changed = True
        if want.get("avatar") and state.get("avatar") != want["avatar"]:
            await bot.set_my_profile_photo(photo=InputProfilePhotoStatic(photo=FSInputFile(catalog.avatar)))
            state["avatar"] = want["avatar"]; changed = True
            log.info("Аватарка бота обновлена")
    except Exception as e:  # noqa: BLE001
        log.warning("Не удалось обновить профиль бота: %r", e)
    if changed:
        try:
            state_file.write_text(json.dumps(state, ensure_ascii=False))
        except OSError as e:
            log.warning("Не удалось сохранить %s: %r", state_file, e)


async def get_me_with_retry(bot, attempts: int = 5):
    """getMe с повторами: короткий сбой сети при старте не должен ронять сервис."""
    from aiogram.exceptions import TelegramNetworkError

    delay = 3
    for i in range(1, attempts + 1):
        try:
            return await bot.get_me()
        except TelegramNetworkError as e:
            if i == attempts:
                raise
            log.warning("Telegram API недоступен (%s), попытка %d/%d, жду %d с", e, i, attempts, delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)


async def run(settings, catalog) -> None:
    from aiogram import Bot, Dispatcher
    from aiogram.client.default import DefaultBotProperties
    from aiogram.enums import ParseMode
    from aiohttp import web

    from .bot_handlers import build_router, setup_commands
    from .db import DB
    from .funnel import Funnel
    from .sender import TelegramMessenger
    from .web import build_app

    db = DB(settings.db_path, settings.rk_inv_id_start)
    bot = Bot(settings.bot_token, session=make_tg_session(settings),
              default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    me = await get_me_with_retry(bot)
    if not settings.bot_username:
        settings.bot_username = me.username or ""
    log.info("Бот @%s запущен", me.username)

    messenger = TelegramMessenger(bot, db)
    funnel = Funnel(settings, catalog, db, messenger)
    dp = Dispatcher()
    dp.include_router(build_router(funnel))
    await setup_commands(bot, settings.admin_ids)
    await apply_profile(bot, catalog, Path(settings.db_path).parent / "profile_state.json")

    app = build_app(funnel, settings.public_dir)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, settings.http_host, settings.http_port)
    await site.start()
    log.info("HTTP-сервер на %s:%s, публичный адрес %s", settings.http_host, settings.http_port,
             settings.public_base_url)

    stop = asyncio.Event()

    async def scheduler() -> None:
        while not stop.is_set():
            try:
                await funnel.process_due()
            except Exception:
                log.exception("Ошибка планировщика")
            try:
                await funnel.maybe_send_daily_report()
            except Exception:
                log.exception("Ошибка дневной сводки")
            try:
                await asyncio.wait_for(stop.wait(), timeout=settings.scheduler_interval_sec)
            except asyncio.TimeoutError:
                pass

    heartbeat_file = Path(settings.db_path).parent / "heartbeat"

    async def heartbeat() -> None:
        """Раз в минуту проверяет связь с Telegram и отмечает время в data/heartbeat.
        Сторож на сервере (deploy/watchdog.sh) перезапускает бота, если отметка устарела."""
        while not stop.is_set():
            try:
                await bot.get_me()
                heartbeat_file.write_text(str(int(time.time())))
            except Exception as e:  # noqa: BLE001
                log.warning("Нет связи с Telegram: %r", e)
            try:
                await asyncio.wait_for(stop.wait(), timeout=60)
            except asyncio.TimeoutError:
                pass

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:
            pass

    files = missing_files(catalog)
    if files:
        log.warning("Не найдены файлы: %s", "; ".join(files))
    mode = settings.pay_mode_text
    await funnel.notify_admins(f"Бот запущен. {mode}." + (f"\nНет файлов: {len(files)} (см. журнал)" if files else ""))

    polling = asyncio.create_task(dp.start_polling(bot, handle_signals=False))
    sched = asyncio.create_task(scheduler())
    beat = asyncio.create_task(heartbeat())
    await stop.wait()
    log.info("Останавливаюсь…")
    await dp.stop_polling()
    await asyncio.gather(polling, sched, beat, return_exceptions=True)
    await funnel.drain()
    await runner.cleanup()
    await bot.session.close()
    db.close()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="проверить .env и products.yaml и выйти")
    args = parser.parse_args()

    load_dotenv(os.environ.get("ENV_FILE", PROJECT_ROOT / ".env"))
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        settings = load_settings()
        catalog = load_catalog(settings.products_file)
    except ConfigError as e:
        print(f"Ошибка конфигурации: {e}", file=sys.stderr)
        sys.exit(2)

    if args.check:
        sys.exit(check(settings, catalog))

    problems = settings.check_for_run()
    hard = [p for p in problems if not p.startswith("PUBLIC_BASE_URL") and not p.startswith("ADMIN_IDS")]
    for p in problems:
        log.warning(p)
    if hard:
        print("Не могу запустить: " + "; ".join(hard), file=sys.stderr)
        sys.exit(2)
    asyncio.run(run(settings, catalog))


if __name__ == "__main__":
    main()
