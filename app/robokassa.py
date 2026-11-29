"""Интеграция с Robokassa: ссылка на оплату и проверка подписей.

Всё сверено с официальной документацией:
- форма оплаты и подпись: https://docs.robokassa.ru/ru/pay-interface
  «MerchantLogin:OutSum:InvId:<модификаторы>:Пароль#1:<Shp_параметры>»,
  модификатор Receipt идёт сразу после InvId; Shp_* сортируются по названию.
- уведомления: https://docs.robokassa.ru/ru/notifications-and-redirects
  ResultURL:  «OutSum:InvId:Пароль#2[:Shp_*]», ответ — «OK{InvId}»;
  SuccessURL: «OutSum:InvId:Пароль#1[:Shp_*]».
  OutSum в уведомлении приходит в своём формате (например 100.000000) —
  подпись считаем по строке ровно как пришла.
- тестовый режим: https://docs.robokassa.ru/ru/testing-mode
  IsTest=1 + отдельные тестовые пароли №1 и №2.
- алгоритм хэша выбирается в технических настройках магазина, по умолчанию MD5.
- OpenAPI: https://docs.robokassa.ru/openapi/robokassa.yaml — «Receipt
  URL-кодируется перед включением в подпись; при сборке form-тела кодируется ещё раз».

Модуль без внешних зависимостей и без сети — удобно тестировать.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
from decimal import Decimal
from typing import Mapping
from urllib.parse import quote, urlencode

PAYMENT_URL = "https://auth.robokassa.ru/Merchant/Index.aspx"
# «Добавляйте только латинские буквы, цифры и подчёркивания после префикса Shp_»
SHP_NAME_RE = re.compile(r"^Shp_[A-Za-z0-9_]+$")


class RobokassaError(Exception):
    pass


def hash_hex(text: str, algo: str = "md5") -> str:
    """Хэш строки (UTF-8) в hex, нижний регистр."""
    try:
        h = hashlib.new(algo.lower())
    except ValueError as e:  # например, ripemd160 отключён в OpenSSL 3
        raise RobokassaError(
            f"Алгоритм {algo!r} недоступен в этой сборке Python/OpenSSL. "
            f"Выберите в кабинете Robokassa MD5 или SHA256 и укажите его в RK_HASH_ALGO."
        ) from e
    h.update(text.encode("utf-8"))
    return h.hexdigest()


def format_out_sum(amount: Decimal | int | str) -> str:
    """Сумма «числом через точку, например 123.45»."""
    return f"{Decimal(str(amount)):.2f}"


def _is_shp(name: str) -> bool:
    # Мы сами отправляем строго «Shp_»; при приёме принимаем любой регистр
    # префикса, а сортируем по имени ровно как пришло.
    return name[:4].lower() == "shp_"


def shp_items(params: Mapping[str, str]) -> list[str]:
    """Shp_-параметры в виде ['Shp_a=1', 'Shp_b=2'], отсортированные по названию."""
    return [f"{k}={params[k]}" for k in sorted(k for k in params if _is_shp(k))]


def encode_receipt(receipt: dict) -> str:
    """Receipt: минимизированный JSON в UTF-8, затем URL-кодирование.

    Результат совпадает с примером из документации:
    {"items":[{"name":"product","quantity":1,"sum":8.96,"tax":"none"}]} ->
    %7B%22items%22%3A%5B%7B%22name%22%3A%22product%22%2C%22quantity%22%3A1%2C%22sum%22%3A8.96%2C%22tax%22%3A%22none%22%7D%5D%7D
    """
    raw = json.dumps(receipt, ensure_ascii=False, separators=(",", ":"))
    return quote(raw, safe="")


def payment_signature_base(
    merchant_login: str,
    out_sum: str,
    inv_id: int | str | None,
    password1: str,
    shp: Mapping[str, str] | None = None,
    receipt_encoded: str | None = None,
) -> str:
    parts = [merchant_login, out_sum, str(inv_id) if inv_id else ""]
    if receipt_encoded:
        parts.append(receipt_encoded)
    parts.append(password1)
    parts.extend(shp_items(shp or {}))
    return ":".join(parts)


def build_payment_url(
    *,
    merchant_login: str,
    password1: str,
    out_sum: Decimal | int | str,
    inv_id: int,
    description: str,
    shp: Mapping[str, str] | None = None,
    is_test: bool = False,
    algo: str = "md5",
    receipt: dict | None = None,
    culture: str | None = "ru",
    email: str | None = None,
) -> str:
    """Ссылка на платёжную страницу Robokassa (GET на Index.aspx)."""
    if not merchant_login or not password1:
        raise RobokassaError("Не заданы MerchantLogin или Пароль №1")
    shp = dict(shp or {})
    for k, v in shp.items():
        if not SHP_NAME_RE.match(k):
            raise RobokassaError(f"Имя пользовательского параметра {k!r}: Shp_ + латиница/цифры/_")
        if ":" in str(v) or "=" in str(v):
            raise RobokassaError(f"Значение {k} не должно содержать ':' и '=' (ломает подпись)")
    s_out = format_out_sum(out_sum)
    receipt_enc = encode_receipt(receipt) if receipt else None
    base = payment_signature_base(merchant_login, s_out, inv_id, password1, shp, receipt_enc)
    params: list[tuple[str, str]] = [
        ("MerchantLogin", merchant_login),
        ("OutSum", s_out),
        ("InvId", str(inv_id)),
        ("Description", description),
        ("SignatureValue", hash_hex(base, algo)),
    ]
    if culture:
        params.append(("Culture", culture))
    if email:
        params.append(("Email", email))
    if receipt_enc:
        # значение уже URL-кодировано; urlencode закодирует его ещё раз — так и
        # должно быть по документации (подпись считается от закодированной строки)
        params.append(("Receipt", receipt_enc))
    if is_test:
        params.append(("IsTest", "1"))
    params.extend(sorted(shp.items()))
    return f"{PAYMENT_URL}?{urlencode(params)}"


def make_receipt(name: str, amount: Decimal, tax: str = "none", sno: str = "") -> dict:
    """Минимальная номенклатура на одну позицию (используется, только если RK_SEND_RECEIPT=1)."""
    d = Decimal(str(amount))
    num: int | float = int(d) if d == d.to_integral_value() else float(d)
    item = {"name": name[:128], "quantity": 1, "sum": num, "tax": tax}
    receipt: dict = {"items": [item]}
    if sno:
        receipt = {"sno": sno, **receipt}
    return receipt


def result_signature_base(out_sum_raw: str, inv_id_raw: str, password2: str, params: Mapping[str, str]) -> str:
    return ":".join([out_sum_raw, inv_id_raw, password2, *shp_items(params)])


def success_signature_base(out_sum_raw: str, inv_id_raw: str, password1: str, params: Mapping[str, str]) -> str:
    return ":".join([out_sum_raw, inv_id_raw, password1, *shp_items(params)])


def _check(expected_base: str, got: str, algo: str) -> bool:
    if not got:
        return False
    expected = hash_hex(expected_base, algo)
    return hmac.compare_digest(expected.lower(), got.strip().lower())


def verify_result(params: Mapping[str, str], password2: str, algo: str = "md5") -> bool:
    """Проверка подписи уведомления на ResultURL (Пароль №2)."""
    if not password2:
        return False
    out_sum = params.get("OutSum", "")
    inv_id = params.get("InvId", "")
    if not out_sum or not inv_id:
        return False
    base = result_signature_base(out_sum, inv_id, password2, params)
    return _check(base, params.get("SignatureValue", ""), algo)


def verify_success(params: Mapping[str, str], password1: str, algo: str = "md5") -> bool:
    """Проверка подписи на SuccessURL (Пароль №1). Только для красивой страницы,
    НЕ для выдачи товара: факт оплаты подтверждает только ResultURL."""
    if not password1:
        return False
    out_sum = params.get("OutSum", "")
    inv_id = params.get("InvId", "")
    if not out_sum or not inv_id:
        return False
    base = success_signature_base(out_sum, inv_id, password1, params)
    return _check(base, params.get("SignatureValue", ""), algo)


def sign_result_for_tests(params: Mapping[str, str], password2: str, algo: str = "md5") -> str:
    """Подпись ResultURL так, как её считает Robokassa (для эмуляции и тестов)."""
    return hash_hex(
        result_signature_base(params["OutSum"], params["InvId"], password2, params), algo
    ).upper()
