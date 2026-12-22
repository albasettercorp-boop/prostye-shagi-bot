"""HTTP-сервер (aiohttp): ResultURL / SuccessURL / FailURL Robokassa, уведомления ЮKassa и короткие ссылки /pay/.

Сервер слушает 127.0.0.1:8080, наружу его публикует Caddy по HTTPS.
"""
from __future__ import annotations

import html
import logging
from pathlib import Path

from aiohttp import web

from . import robokassa as rk
from .funnel import Funnel

log = logging.getLogger(__name__)

FUNNEL_KEY = web.AppKey("funnel", Funnel)

PAGE = """<!doctype html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
body{{font-family:-apple-system,Segoe UI,Roboto,Arial,sans-serif;background:#f6f4f1;color:#222;margin:0;
display:flex;min-height:100vh;align-items:center;justify-content:center}}
.card{{background:#fff;max-width:440px;margin:16px;padding:28px 24px;border-radius:16px;
box-shadow:0 2px 16px rgba(0,0,0,.06);text-align:center}}
h1{{font-size:22px;margin:0 0 12px}} p{{font-size:16px;line-height:1.5;margin:0 0 20px}}
a.btn{{display:inline-block;background:#2a8bf2;color:#fff;text-decoration:none;padding:12px 22px;
border-radius:10px;font-size:16px}}
</style></head>
<body><div class="card"><h1>{title}</h1><p>{text}</p>
<a class="btn" href="{link}">Вернуться в Telegram-бот</a></div></body></html>"""


def page(funnel: Funnel, title: str, text: str, status: int = 200) -> web.Response:
    body = PAGE.format(title=html.escape(title), text=html.escape(text), link=html.escape(funnel.s.bot_link))
    return web.Response(text=body, content_type="text/html", status=status)


async def _params(request: web.Request) -> dict[str, str]:
    params = {k: v for k, v in request.query.items()}
    if request.method == "POST":
        try:
            form = await request.post()
            params.update({k: str(v) for k, v in form.items()})
        except Exception:
            log.warning("Не удалось разобрать тело POST от %s", request.remote)
    return params


async def result_url(request: web.Request) -> web.Response:
    funnel = request.app[FUNNEL_KEY]
    params = await _params(request)
    peer = request.headers.get("X-Forwarded-For", request.remote)
    log.info("ResultURL от %s: InvId=%s OutSum=%s", peer, params.get("InvId"), params.get("OutSum"))
    status, text = funnel.handle_result(params)
    return web.Response(text=text, status=status, content_type="text/plain")


async def success_url(request: web.Request) -> web.Response:
    funnel = request.app[FUNNEL_KEY]
    params = await _params(request)
    verified = False
    try:
        order = funnel.db.get_order(int(params.get("InvId", "0")))
        if order:
            p1, _ = funnel.s.rk_passwords(order.is_test)
            verified = rk.verify_success(params, p1, funnel.s.rk_hash_algo)
    except (ValueError, rk.RobokassaError):
        pass
    if verified:
        return page(funnel, "Оплата прошла", "Спасибо! Файлы уже в Telegram-боте. "
                    "Если их нет — напиши боту /files.")
    return page(funnel, "Спасибо!", "Если оплата прошла, файлы придут в Telegram-бот в течение пары минут. "
                "Не пришли — напиши боту /files.")


async def fail_url(request: web.Request) -> web.Response:
    funnel = request.app[FUNNEL_KEY]
    return page(funnel, "Оплата не завершена", "Деньги не списаны. Можно вернуться в бот и попробовать ещё раз.")


PAY_PAGES = {
    "invalid": ("Ссылка не работает", "Похоже, ссылка повреждена. Вернись в бот и нажми кнопку оплаты ещё раз."),
    "closed": ("Продажи закрыты", "Этот материал сейчас не продаётся."),
    "owned": ("Уже оплачено", "Этот материал у тебя уже есть. Напиши боту /files — пришлём файлы ещё раз."),
    "expired": ("Срок предложения закончился", "Специальная цена больше не действует. В боте можно купить по обычной цене."),
    "error": ("Временная ошибка", "Не получилось открыть оплату. Попробуй через минуту или напиши в поддержку."),
}


async def pay_redirect(request: web.Request) -> web.Response:
    funnel = request.app[FUNNEL_KEY]
    decision = await funnel.open_pay_link_async(request.match_info["token"])
    if decision.action == "redirect":
        raise web.HTTPFound(decision.url)
    title, text = PAY_PAGES.get(decision.page, PAY_PAGES["error"])
    return page(funnel, title, text, status=200 if decision.page != "invalid" else 404)


PROMPT_PAGE = """<!DOCTYPE html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{title}</title>
<style>
body{{margin:0;font:16px/1.45 -apple-system,"Segoe UI",Roboto,sans-serif;background:#f6f1e7;color:#222}}
.w{{max-width:640px;margin:0 auto;padding:16px 16px 120px}}
h1{{font-size:19px;margin:4px 0 12px}}
.p{{background:#fff;border:1px dashed #c9b89a;border-radius:12px;padding:14px;white-space:pre-wrap;font-size:14px;
user-select:text;-webkit-user-select:text}}
.bar{{position:fixed;left:0;right:0;bottom:0;padding:12px 16px calc(12px + env(safe-area-inset-bottom));background:#f6f1e7}}
button{{display:block;width:100%;max-width:640px;margin:0 auto;border:0;border-radius:14px;padding:16px;
font:600 18px -apple-system,"Segoe UI",Roboto,sans-serif;background:#e2553f;color:#fff}}
button.ok{{background:#3a9d5d}}
.h{{color:#7a6a55;font-size:14px;margin:10px 0}}
</style></head><body><div class="w"><h1>{title}</h1>
<div class="h">Нажми большую кнопку внизу — промпт скопируется целиком. Потом открой ChatGPT, DeepSeek или Qwen, новый чат, вставь и отправь.</div>
<div class="p" id="t">{text}</div></div>
<div class="bar"><button id="b">📋 Скопировать промпт</button></div>
<script>
var b=document.getElementById("b"),t=document.getElementById("t");
function done(ok){{b.textContent=ok?"✅ Скопировано — вставь в чат нейросети":"Не вышло — выдели текст пальцем и скопируй";
b.className=ok?"ok":"";}}
function legacy(){{var a=document.createElement("textarea");a.value=t.innerText;a.setAttribute("readonly","");
a.style.position="fixed";a.style.opacity="0";document.body.appendChild(a);a.select();a.setSelectionRange(0,a.value.length);
var ok=false;try{{ok=document.execCommand("copy")}}catch(e){{}}document.body.removeChild(a);return ok;}}
b.onclick=function(){{if(navigator.clipboard&&window.isSecureContext){{navigator.clipboard.writeText(t.innerText)
.then(function(){{done(true)}},function(){{done(legacy())}});}}else{{done(legacy())}}}};
</script></body></html>"""


async def prompt_page(request: web.Request) -> web.Response:
    """/p/<ключ продукта> — промпт подарка с большой кнопкой «Скопировать» (открывается из бота как мини-приложение)."""
    funnel = request.app[FUNNEL_KEY]
    p = funnel.catalog.products.get(request.match_info["key"])
    pq = p.pre_question if p else None
    if not (pq and pq.gift_prompt):
        raise web.HTTPNotFound()
    body = PROMPT_PAGE.format(title=html.escape(pq.prompt_page_title or "Промпт 1"),
                              text=html.escape(pq.gift_prompt.strip()))
    return web.Response(text=body, content_type="text/html", headers={"Cache-Control": "no-store"})


async def yk_notify(request: web.Request) -> web.Response:
    funnel = request.app[FUNNEL_KEY]
    peer = request.headers.get("X-Forwarded-For", request.remote)
    try:
        data = await request.json()
    except Exception:  # noqa: BLE001
        log.warning("ЮKassa-уведомление от %s: не JSON", peer)
        return web.Response(text="bad json", status=400)
    log.info("ЮKassa-уведомление от %s: %s", peer, data.get("event") if isinstance(data, dict) else "?")
    status, text = await funnel.handle_yk_notification(data)
    return web.Response(text=text, status=status, content_type="text/plain")


async def yk_return(request: web.Request) -> web.Response:
    funnel = request.app[FUNNEL_KEY]
    paid = False
    try:
        order = funnel.db.get_order(int(request.query.get("order", "0")))
        paid = bool(order and order.status == "paid")
    except ValueError:
        pass
    if paid:
        return page(funnel, "Оплата прошла", "Спасибо! Файлы уже в Telegram-боте. Если их нет — напиши боту /files.")
    return page(funnel, "Спасибо!", "Если оплата прошла, файлы придут в Telegram-бот в течение пары минут. "
                "Не пришли — напиши боту /files. Если оплату отменили — деньги не списаны, можно вернуться в бот.")


async def health(request: web.Request) -> web.Response:
    return web.Response(text="ok")


def build_app(funnel: Funnel, public_dir: Path | None = None) -> web.Application:
    app = web.Application(client_max_size=256 * 1024)
    app[FUNNEL_KEY] = funnel
    for path, handler in (
        ("/robokassa/result", result_url),
        ("/robokassa/success", success_url),
        ("/robokassa/fail", fail_url),
    ):
        app.router.add_get(path, handler)
        app.router.add_post(path, handler)
    app.router.add_post("/yookassa/notify", yk_notify)
    app.router.add_get("/yookassa/return", yk_return)
    app.router.add_get("/pay/{token}", pay_redirect)
    app.router.add_get("/health", health)
    app.router.add_get("/p/{key}", prompt_page)

    # Папка public/ — для страницы-витрины, оферты и политики (их готовит агент Robokassa).
    if public_dir and public_dir.is_dir():
        index = public_dir / "index.html"

        async def root(request: web.Request) -> web.StreamResponse:
            if index.is_file():
                return web.FileResponse(index)
            raise web.HTTPNotFound()

        app.router.add_get("/", root)
        app.router.add_static("/", public_dir, show_index=False, follow_symlinks=False)
    return app
