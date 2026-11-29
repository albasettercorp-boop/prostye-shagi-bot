"""Формирование ссылки и проверка подписей — на примерах из документации Robokassa.

Источники:
- https://docs.robokassa.ru/ru/pay-interface (подпись формы, Receipt, Shp_)
- https://docs.robokassa.ru/ru/notifications-and-redirects (ResultURL, SuccessURL)
В документации приведены строки для подписи, но не готовые хэши, поэтому
проверяем (1) точное совпадение строк с документацией и (2) хэш — по
известным тест-векторам MD5/SHA (RFC 1321, FIPS 180).
"""
from __future__ import annotations

import hashlib
from decimal import Decimal
from urllib.parse import parse_qs, urlparse

import pytest

from app import robokassa as rk

# Пример из документации (расширенный PHP-пример, «товарная номенклатура в url encode»)
DOC_RECEIPT_ENCODED = (
    "%7B%22items%22%3A%5B%7B%22name%22%3A%22product%22%2C%22quantity%22%3A1%2C"
    "%22sum%22%3A8.96%2C%22tax%22%3A%22none%22%7D%5D%7D"
)


def md5(s: str) -> str:
    return hashlib.md5(s.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- хэши


@pytest.mark.parametrize("algo,expected", [
    ("md5", "900150983cd24fb0d6963f7d28e17f72"),           # RFC 1321
    ("sha1", "a9993e364706816aba3e25717850c26c9cd0d89d"),  # FIPS 180
    ("sha256", "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"),
])
def test_hash_vectors(algo, expected):
    assert rk.hash_hex("abc", algo) == expected


def test_unknown_algo_raises():
    with pytest.raises(rk.RobokassaError):
        rk.hash_hex("abc", "nope")


# ---------------------------------------------------------------- форма оплаты


def test_out_sum_format():
    assert rk.format_out_sum(1490) == "1490.00"
    assert rk.format_out_sum(Decimal("8.96")) == "8.96"
    assert rk.format_out_sum("990") == "990.00"


def test_signature_base_simple_doc_example():
    # docs: md5("$merchantLogin:$outSum:$invId:$password1") с demo, "990.00", 12, password_1
    assert rk.payment_signature_base("demo", "990.00", 12, "password_1") == "demo:990.00:12:password_1"


def test_signature_base_without_invid_keeps_empty_slot():
    # docs: «Если InvId не передаётся, оставьте пустой слот (OutSum::...)»
    assert rk.payment_signature_base("demo", "10", None, "password_1") == "demo:10::password_1"


def test_encode_receipt_matches_doc():
    receipt = {"items": [{"name": "product", "quantity": 1, "sum": 8.96, "tax": "none"}]}
    assert rk.encode_receipt(receipt) == DOC_RECEIPT_ENCODED


def test_signature_base_with_receipt_and_shp_doc_example():
    # docs: md5("$merchant_login:$out_sum:$invid:$receipt:$password_1:Shp_item=$Shp_item")
    base = rk.payment_signature_base("demo", "8.96", 12345, "password_1", {"Shp_item": "digital"},
                                     DOC_RECEIPT_ENCODED)
    assert base == f"demo:8.96:12345:{DOC_RECEIPT_ENCODED}:password_1:Shp_item=digital"


def test_shp_sorted_by_name():
    base = rk.payment_signature_base("demo", "990.00", 5, "p1",
                                     {"Shp_tg": "42", "Shp_kind": "single", "Shp_product": "mama"})
    assert base == "demo:990.00:5:p1:Shp_kind=single:Shp_product=mama:Shp_tg=42"


def test_build_payment_url_params_and_signature():
    url = rk.build_payment_url(
        merchant_login="demo", password1="password_1", out_sum=1490, inv_id=100001,
        description="PDF-курс Первый мини-продукт из декрета (5 вечеров)",
        shp={"Shp_tg": "123456", "Shp_product": "mama", "Shp_kind": "single"},
        is_test=True,
    )
    u = urlparse(url)
    assert f"{u.scheme}://{u.netloc}{u.path}" == "https://auth.robokassa.ru/Merchant/Index.aspx"
    q = {k: v[0] for k, v in parse_qs(u.query).items()}
    assert q["MerchantLogin"] == "demo"
    assert q["OutSum"] == "1490.00"
    assert q["InvId"] == "100001"
    assert q["Description"] == "PDF-курс Первый мини-продукт из декрета (5 вечеров)"
    assert q["IsTest"] == "1"
    assert q["Shp_tg"] == "123456" and q["Shp_product"] == "mama" and q["Shp_kind"] == "single"
    expected = md5("demo:1490.00:100001:password_1:Shp_kind=single:Shp_product=mama:Shp_tg=123456")
    assert q["SignatureValue"] == expected


def test_build_payment_url_live_has_no_istest():
    url = rk.build_payment_url(merchant_login="demo", password1="p", out_sum=990, inv_id=7,
                               description="x", is_test=False)
    assert "IsTest" not in parse_qs(urlparse(url).query)


def test_build_payment_url_with_receipt_double_encoded():
    receipt = {"items": [{"name": "product", "quantity": 1, "sum": 8.96, "tax": "none"}]}
    url = rk.build_payment_url(merchant_login="demo", password1="password_1", out_sum=Decimal("8.96"),
                               inv_id=12345, description="x", shp={"Shp_item": "digital"}, receipt=receipt)
    q = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
    # после одного декодирования строки запроса получаем URL-кодированный JSON — как в документации
    assert q["Receipt"] == DOC_RECEIPT_ENCODED
    assert q["SignatureValue"] == md5(f"demo:8.96:12345:{DOC_RECEIPT_ENCODED}:password_1:Shp_item=digital")


def test_sha256_algorithm_used():
    url = rk.build_payment_url(merchant_login="demo", password1="p1", out_sum=990, inv_id=7,
                               description="x", algo="sha256")
    q = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
    assert q["SignatureValue"] == hashlib.sha256(b"demo:990.00:7:p1").hexdigest()


@pytest.mark.parametrize("shp", [{"tg": "1"}, {"Shp_тест": "1"}, {"Shp_a": "x:y"}, {"Shp_": "1"}])
def test_bad_shp_rejected(shp):
    with pytest.raises(rk.RobokassaError):
        rk.build_payment_url(merchant_login="demo", password1="p", out_sum=1, inv_id=1, description="x", shp=shp)


def test_make_receipt():
    assert rk.make_receipt("Курс", Decimal("1490")) == {
        "items": [{"name": "Курс", "quantity": 1, "sum": 1490, "tax": "none"}]}
    assert rk.make_receipt("Курс", Decimal("8.96"), sno="usn_income")["sno"] == "usn_income"


# ---------------------------------------------------------------- ResultURL / SuccessURL

DOC_RESULT = {"OutSum": "100.000000", "InvId": "450009", "Shp_login": "Vasya", "Shp_oplata": "1"}


def test_result_signature_base_doc_example():
    # docs: «100.000000:450009:Пароль#2:Shp_login=Vasya:Shp_oplata=1»
    assert rk.result_signature_base("100.000000", "450009", "Пароль#2", DOC_RESULT) == \
        "100.000000:450009:Пароль#2:Shp_login=Vasya:Shp_oplata=1"


@pytest.mark.parametrize("case", ["upper", "lower"])
def test_verify_result_ok(case):
    sig = md5("100.000000:450009:Пароль#2:Shp_login=Vasya:Shp_oplata=1")
    params = {**DOC_RESULT, "SignatureValue": sig.upper() if case == "upper" else sig}
    assert rk.verify_result(params, "Пароль#2")


def test_verify_result_shp_order_does_not_matter():
    sig = md5("100.000000:450009:Пароль#2:Shp_login=Vasya:Shp_oplata=1")
    params = {"Shp_oplata": "1", "SignatureValue": sig, "InvId": "450009", "Shp_login": "Vasya",
              "OutSum": "100.000000", "EMail": "a@b.ru", "Fee": "3.5"}
    assert rk.verify_result(params, "Пароль#2")


def test_verify_result_uses_outsum_exactly_as_received():
    sig = md5("100.000000:450009:Пароль#2:Shp_login=Vasya:Shp_oplata=1")
    assert not rk.verify_result({**DOC_RESULT, "OutSum": "100.00", "SignatureValue": sig}, "Пароль#2")


@pytest.mark.parametrize("tamper", [
    {"Shp_login": "Petya"}, {"InvId": "450010"}, {"Shp_extra": "1"}, {"SignatureValue": ""},
])
def test_verify_result_tampered(tamper):
    sig = md5("100.000000:450009:Пароль#2:Shp_login=Vasya:Shp_oplata=1")
    params = {**DOC_RESULT, "SignatureValue": sig, **tamper}
    assert not rk.verify_result(params, "Пароль#2")


def test_verify_result_wrong_password_and_password1():
    sig = md5("100.000000:450009:Пароль#2:Shp_login=Vasya:Shp_oplata=1")
    params = {**DOC_RESULT, "SignatureValue": sig}
    assert not rk.verify_result(params, "Пароль#1")
    assert not rk.verify_result(params, "")


def test_verify_success_uses_password1():
    # docs: SuccessURL «OutSum:InvId:Пароль#1:Shp_*»
    sig = md5("100.000000:450009:Пароль#1:Shp_login=Vasya:Shp_oplata=1")
    assert rk.verify_success({**DOC_RESULT, "SignatureValue": sig}, "Пароль#1")
    assert not rk.verify_result({**DOC_RESULT, "SignatureValue": sig}, "Пароль#1".replace("1", "2"))


def test_sign_result_for_tests_roundtrip():
    sig = rk.sign_result_for_tests(DOC_RESULT, "p2", "sha256")
    assert rk.verify_result({**DOC_RESULT, "SignatureValue": sig}, "p2", "sha256")
    assert not rk.verify_result({**DOC_RESULT, "SignatureValue": sig}, "p2", "md5")
