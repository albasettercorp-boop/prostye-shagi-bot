"""ЮKassa: создание платежа по ссылке /pay/, уведомление → проверка через API → выдача файла."""
from __future__ import annotations

import dataclasses
from decimal import Decimal
from urllib.parse import urlparse

import pytest
from aiohttp.test_utils import TestClient, TestServer

from app import yookassa as yk
from app.funnel import Funnel
from app.web import build_app
from conftest import ADMIN

U = 111


class FakeYK:
    """Подмена API ЮKassa: помнит созданные платежи, отдаёт их по id."""

    def __init__(self):
        self.created: list[tuple[dict, str]] = []
        self.payments: dict[str, dict] = {}
        self.fail_create = False
        self.fail_get = False

    async def create_payment(self, body, idempotence_key):
        if self.fail_create:
            raise yk.YooKassaError("HTTP 401")
        self.created.append((body, idempotence_key))
        pid = f"pay-{len(self.created)}"
        self.payments[pid] = {"id": pid, "status": "pending", "paid": False, "amount": body["amount"],
                              "metadata": body["metadata"]}
        return {"id": pid, "status": "pending",
                "confirmation": {"type": "redirect", "confirmation_url": f"https://yoomoney.ru/checkout/{pid}"}}

    async def get_payment(self, pid):
        if self.fail_get:
            raise yk.YooKassaError("HTTP 500")
        if pid not in self.payments:
            raise yk.YooKassaError("HTTP 404")
        return self.payments[pid]

    def succeed(self, pid, value=None):
        p = self.payments[pid]
        if value is not None:
            p["amount"] = {"value": value, "currency": "RUB"}
        income = Decimal(p["amount"]["value"]) - Decimal("52.15")
        p.update(status="succeeded", paid=True, payment_method={"type": "sbp"},
                 income_amount={"value": f"{income:.2f}", "currency": "RUB"})


@pytest.fixture
def yk_funnel(settings, catalog, db, messenger, clock):
    s = dataclasses.replace(settings, payment_provider="yookassa", yk_shop_id="123456",
                            yk_secret_key="live_secret")
    f = Funnel(s, catalog, db, messenger, clock=clock)
    f.yk_client = FakeYK()
    return f


def note(pid, event="payment.succeeded"):
    return {"type": "notification", "event": event, "object": {"id": pid, "status": "succeeded"}}


def test_payment_body_and_checks():
    b = yk.payment_body(amount=Decimal("1990"), description="x" * 200, order_id=7, tg_id=1,
                        product_key="mama", return_url="https://s/r")
    assert b["amount"] == {"value": "1990.00", "currency": "RUB"}
    assert b["capture"] is True and len(b["description"]) == 128
    assert b["metadata"]["order_id"] == "7"
    ok = {"status": "succeeded", "paid": True, "metadata": {"order_id": "7"},
          "amount": {"value": "1990.00", "currency": "RUB"}}
    assert yk.check_succeeded(ok, 7, Decimal("1990")) is None
    assert yk.check_succeeded({**ok, "amount": {"value": "1.00", "currency": "RUB"}}, 7, Decimal("1990"))
    assert yk.check_succeeded({**ok, "metadata": {"order_id": "8"}}, 7, Decimal("1990"))
    assert yk.check_succeeded({**ok, "status": "pending", "paid": False}, 7, Decimal("1990"))
    assert yk.auth_header("1", "k") == "Basic MTpr"
    assert yk.is_test_key("test_abc") and not yk.is_test_key("live_abc")


async def test_full_flow_over_http(yk_funnel, messenger, db):
    f = yk_funnel
    async with TestClient(TestServer(build_app(f))) as c:
        path = urlparse(f.pay_link("s", "mama", U)).path
        r = await c.get(path, allow_redirects=False)
        assert r.status == 302
        assert r.headers["Location"] == "https://yoomoney.ru/checkout/pay-1"
        body, idem = f.yk_client.created[0]
        order = db.get_order(int(body["metadata"]["order_id"]))
        assert idem == f"order-{order.id}" and order.status == "new" and not order.is_test
        assert body["confirmation"]["return_url"] == f"https://pay.example.ru/yookassa/return?order={order.id}"

        # уведомление до оплаты (или поддельное) — файл не выдаём
        r = await c.post("/yookassa/notify", json=note("pay-1"))
        assert r.status == 200 and db.get_order(order.id).status == "new"

        f.yk_client.succeed("pay-1")
        r = await c.post("/yookassa/notify", json=note("pay-1"))
        assert r.status == 200 and await r.text() == "ok"
        await f.drain()
        o = db.get_order(order.id)
        assert o.status == "paid" and o.delivered_at
        row = db.ex("SELECT payment_method, fee FROM orders WHERE id=?", (order.id,)).fetchone()
        assert tuple(row) == ("yookassa:sbp:pay-1", "52.15")
        assert messenger.files_to(U)
        assert any("Оплата" in m["text"] for m in messenger.to(ADMIN))

        # повтор уведомления — второй раз не выдаём
        n_files = len(messenger.files_to(U))
        r = await c.post("/yookassa/notify", json=note("pay-1"))
        await f.drain()
        assert r.status == 200 and len(messenger.files_to(U)) == n_files

        r = await c.get(f"/yookassa/return?order={order.id}")
        assert "Оплата прошла" in await r.text()


async def test_amount_mismatch_not_delivered(yk_funnel, messenger, db):
    f = yk_funnel
    d = await f.open_pay_link_async(urlparse(f.pay_link("s", "mama", U)).path.rsplit("/", 1)[1])
    f.yk_client.succeed("pay-1", value="1.00")
    status, _ = await f.handle_yk_notification(note("pay-1"))
    await f.drain()
    assert status == 200 and db.get_order(d.order.id).status == "new"
    assert any("ВНИМАНИЕ" in m["text"] for m in messenger.to(ADMIN))


async def test_api_errors(yk_funnel, db):
    f = yk_funnel
    token = urlparse(f.pay_link("s", "mama", U)).path.rsplit("/", 1)[1]
    f.yk_client.fail_create = True
    d = await f.open_pay_link_async(token)
    assert d.action == "page" and d.page == "error"
    f.yk_client.fail_create = False
    d = await f.open_pay_link_async(token)
    f.yk_client.succeed("pay-1")
    f.yk_client.fail_get = True
    assert (await f.handle_yk_notification(note("pay-1")))[0] == 502   # ЮKassa повторит позже
    assert (await f.handle_yk_notification({"bad": 1}))[0] == 400
    assert (await f.handle_yk_notification(note("x", "payment.canceled")))[0] == 200


def test_settings_check(settings):
    s = dataclasses.replace(settings, payment_provider="yookassa")
    assert any("YK_SHOP_ID" in p for p in s.check_for_run())
    s = dataclasses.replace(s, yk_shop_id="123", yk_secret_key="test_x")
    assert s.check_for_run() == [] and s.pay_is_test and "ТЕСТОВЫЙ" in s.pay_mode_text
    s = dataclasses.replace(s, yk_secret_key="live_x")
    assert not s.pay_is_test and s.pay_mode_text == "БОЕВОЙ режим ЮKassa"
