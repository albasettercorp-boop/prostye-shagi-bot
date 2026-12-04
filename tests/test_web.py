"""Локальная эмуляция Robokassa по HTTP: /pay → редирект, ResultURL (POST и GET), Success/Fail."""
from __future__ import annotations

from urllib.parse import parse_qs, urlparse

from aiohttp.test_utils import TestClient, TestServer

from app import robokassa as rk
from app.web import build_app
from conftest import ADMIN

U = 111


def signed_result(order, password2="live_p2") -> dict:
    params = {
        "OutSum": f"{order.amount:.6f}",
        "InvId": str(order.id),
        "Fee": "37.25",
        "EMail": "buyer@example.ru",
        "PaymentMethod": "BankCard",
        "IncCurrLabel": "BankCardPSR",
        "Shp_kind": order.kind,
        "Shp_product": order.product_key,
        "Shp_tg": str(order.tg_id),
    }
    params["SignatureValue"] = rk.sign_result_for_tests(params, password2)
    return params


async def client_for(funnel, public_dir=None):
    return TestClient(TestServer(build_app(funnel, public_dir)))


async def test_full_flow_over_http(funnel, messenger, db):
    async with await client_for(funnel) as c:
        # 1. человек нажал кнопку «Оплатить» в боте → наш сервер → 302 на Robokassa
        path = urlparse(funnel.pay_link("s", "mama", U)).path
        r = await c.get(path, allow_redirects=False)
        assert r.status == 302
        loc = r.headers["Location"]
        assert loc.startswith("https://auth.robokassa.ru/Merchant/Index.aspx?")
        q = {k: v[0] for k, v in parse_qs(urlparse(loc).query).items()}
        order = db.get_order(int(q["InvId"]))
        assert order.status == "new"

        # 2. Robokassa шлёт POST на ResultURL (application/x-www-form-urlencoded)
        r = await c.post("/robokassa/result", data=signed_result(order))
        assert r.status == 200
        assert r.headers["Content-Type"].startswith("text/plain")
        assert await r.text() == f"OK{order.id}"
        await funnel.drain()
        assert db.get_order(order.id).status == "paid"
        assert messenger.files_to(U) == ["Курс.pdf"]
        assert any("Оплата" in m["text"] for m in messenger.to(ADMIN))

        # 3. Повтор уведомления — снова OK, без повторной выдачи
        r = await c.post("/robokassa/result", data=signed_result(order))
        assert await r.text() == f"OK{order.id}"
        await funnel.drain()
        assert messenger.files_to(U) == ["Курс.pdf"]

        # 4. Покупатель вернулся на SuccessURL (подпись паролем №1)
        sp = {"OutSum": f"{order.amount:.6f}", "InvId": str(order.id), "Culture": "ru",
              "Shp_kind": "single", "Shp_product": "mama", "Shp_tg": str(U)}
        sp["SignatureValue"] = rk.hash_hex(rk.success_signature_base(sp["OutSum"], sp["InvId"], "live_p1", sp))
        r = await c.get("/robokassa/success", params=sp)
        body = await r.text()
        assert r.status == 200 and "Оплата прошла" in body and "t.me/prostye_shagi_bot" in body


async def test_result_get_method(funnel, db):
    d = funnel.open_pay_link(funnel.pay_link("s", "plan2027", U).rsplit("/", 1)[1])
    async with await client_for(funnel) as c:
        r = await c.get("/robokassa/result", params=signed_result(d.order))
        assert r.status == 200 and await r.text() == f"OK{d.order.id}"
        await funnel.drain()


async def test_result_bad_signature_http(funnel, db):
    d = funnel.open_pay_link(funnel.pay_link("s", "mama", U).rsplit("/", 1)[1])
    params = signed_result(d.order, password2="wrong")
    async with await client_for(funnel) as c:
        r = await c.post("/robokassa/result", data=params)
        assert r.status == 400 and await r.text() == "bad sign"
    assert db.get_order(d.order.id).status == "new"


async def test_success_without_valid_signature_is_neutral(funnel):
    async with await client_for(funnel) as c:
        r = await c.get("/robokassa/success", params={"InvId": "100000", "OutSum": "1", "SignatureValue": "x"})
        assert r.status == 200 and "Если оплата прошла" in await r.text()


async def test_fail_and_health(funnel):
    async with await client_for(funnel) as c:
        r = await c.post("/robokassa/fail", data={"InvId": "1", "OutSum": "1"})
        assert r.status == 200 and "Оплата не завершена" in await r.text()
        r = await c.get("/health")
        assert await r.text() == "ok"


async def test_pay_pages(funnel):
    async with await client_for(funnel) as c:
        r = await c.get("/pay/broken.token", allow_redirects=False)
        assert r.status == 404 and "Ссылка не работает" in await r.text()


async def test_public_dir_served(funnel, tmp_path):
    pub = tmp_path / "public"
    pub.mkdir()
    (pub / "index.html").write_text("<h1>Витрина</h1>", encoding="utf-8")
    (pub / "offer.html").write_text("<h1>Оферта</h1>", encoding="utf-8")
    async with await client_for(funnel, pub) as c:
        assert "Витрина" in await (await c.get("/")).text()
        assert "Оферта" in await (await c.get("/offer.html")).text()
        # служебные маршруты не перекрыты статикой
        assert await (await c.get("/health")).text() == "ok"


async def test_health_telegram_heartbeat(funnel, tmp_path):
    import dataclasses
    import time
    funnel.s = dataclasses.replace(funnel.s, db_path=tmp_path / "bot.sqlite3")
    hb = tmp_path / "heartbeat"
    async with await client_for(funnel) as c:
        hb.unlink(missing_ok=True)
        assert (await c.get("/health/telegram")).status == 503
        hb.write_text(str(int(time.time())))
        r = await c.get("/health/telegram")
        assert r.status == 200 and await r.text() == "ok"
        hb.write_text(str(int(time.time()) - 600))
        assert (await c.get("/health/telegram")).status == 503
