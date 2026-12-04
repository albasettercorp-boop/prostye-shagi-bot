"""Интеграция с ЮKassa (API v3): создание платежа и проверка оплаты.

Сверено с документацией https://yookassa.ru/developers/api :
- POST /v3/payments, Basic-авторизация «shopId:секретный ключ», заголовок Idempotence-Key;
  amount.value — строка с двумя знаками после точки, currency RUB;
  confirmation {type: redirect, return_url} → в ответе confirmation.confirmation_url;
  capture: true — платёж сразу проводится (без двухстадийной оплаты);
  description — до 128 символов; metadata — наши поля (order_id).
- HTTP-уведомления (https://yookassa.ru/developers/using-api/webhooks): ЮKassa шлёт POST с JSON
  {"type":"notification","event":"payment.succeeded","object":{…платёж…}}. Подписи у уведомления нет,
  поэтому мы НЕ верим телу: берём из него только id платежа и запрашиваем платёж через API
  (GET /v3/payments/{id}) — это рекомендованный способ проверки.
- Тестовый магазин: секретный ключ начинается с test_, боевой — с live_.
- Самозанятым ЮKassa сама формирует чек в «Мой налог» (раздел «Чеки для самозанятых»),
  объект receipt передавать не нужно.
"""
from __future__ import annotations

import base64
import json
import logging
from decimal import Decimal, InvalidOperation
from typing import Any

API_URL = "https://api.yookassa.ru/v3"
DESCRIPTION_MAX = 128

log = logging.getLogger(__name__)


class YooKassaError(Exception):
    pass


def format_value(amount: Decimal | int | str) -> str:
    return f"{Decimal(str(amount)):.2f}"


def auth_header(shop_id: str, secret_key: str) -> str:
    token = base64.b64encode(f"{shop_id}:{secret_key}".encode()).decode()
    return f"Basic {token}"


def is_test_key(secret_key: str) -> bool:
    return secret_key.startswith("test_")


def payment_body(*, amount: Decimal | int | str, description: str, order_id: int, tg_id: int,
                 product_key: str, return_url: str) -> dict[str, Any]:
    return {
        "amount": {"value": format_value(amount), "currency": "RUB"},
        "capture": True,
        "confirmation": {"type": "redirect", "return_url": return_url},
        "description": description[:DESCRIPTION_MAX],
        "metadata": {"order_id": str(order_id), "tg_id": str(tg_id), "product": product_key},
    }


def check_succeeded(payment: dict[str, Any], order_id: int, amount: Decimal) -> str | None:
    """Платёж из API действительно оплачен и относится к этому заказу? None — да, иначе причина."""
    if payment.get("status") != "succeeded" or payment.get("paid") is not True:
        return f"статус {payment.get('status')!r}, paid={payment.get('paid')!r}"
    meta = payment.get("metadata") or {}
    if str(meta.get("order_id", "")) != str(order_id):
        return f"metadata.order_id {meta.get('order_id')!r} ≠ {order_id}"
    amt = payment.get("amount") or {}
    if amt.get("currency") != "RUB":
        return f"валюта {amt.get('currency')!r}"
    try:
        got = Decimal(str(amt.get("value")))
    except InvalidOperation:
        return f"сумма {amt.get('value')!r}"
    if got != Decimal(str(amount)):
        return f"сумма {got} ≠ {amount}"
    return None


def fee_of(payment: dict[str, Any]) -> str | None:
    """Комиссия = amount − income_amount (income_amount есть не всегда)."""
    try:
        return format_value(Decimal(str(payment["amount"]["value"])) - Decimal(str(payment["income_amount"]["value"])))
    except (KeyError, TypeError, InvalidOperation):
        return None


class YooKassaClient:
    """Мини-клиент API. Сеть — через aiohttp (уже есть в зависимостях)."""

    def __init__(self, shop_id: str, secret_key: str, timeout_sec: int = 20, proxy: str | None = None):
        self.shop_id = shop_id
        self.secret_key = secret_key
        self.timeout_sec = timeout_sec
        self.proxy = proxy or None

    async def _request(self, method: str, path: str, body: dict | None = None,
                       idempotence_key: str | None = None) -> dict[str, Any]:
        import aiohttp

        headers = {"Authorization": auth_header(self.shop_id, self.secret_key), "Content-Type": "application/json"}
        if idempotence_key:
            headers["Idempotence-Key"] = idempotence_key
        timeout = aiohttp.ClientTimeout(total=self.timeout_sec)
        async with aiohttp.ClientSession(timeout=timeout) as s:
            async with s.request(method, API_URL + path, headers=headers,
                                 data=json.dumps(body, ensure_ascii=False).encode() if body is not None else None,
                                 proxy=self.proxy) as r:
                text = await r.text()
                if r.status >= 300:
                    raise YooKassaError(f"ЮKassa {method} {path}: HTTP {r.status}: {text[:300]}")
                try:
                    return json.loads(text)
                except ValueError as e:
                    raise YooKassaError(f"ЮKassa: не JSON в ответе: {text[:200]}") from e

    async def create_payment(self, body: dict[str, Any], idempotence_key: str) -> dict[str, Any]:
        return await self._request("POST", "/payments", body, idempotence_key)

    async def get_payment(self, payment_id: str) -> dict[str, Any]:
        if not payment_id or "/" in payment_id or len(payment_id) > 64:
            raise YooKassaError(f"плохой id платежа {payment_id!r}")
        return await self._request("GET", f"/payments/{payment_id}")
