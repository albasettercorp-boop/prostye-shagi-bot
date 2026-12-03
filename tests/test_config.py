from __future__ import annotations

import pytest

from app.config import (
    PRODUCT_KEY_RE,
    ConfigError,
    _parse_quiet_hours,
    load_catalog,
)
from conftest import ROOT, TEST_YAML


def test_shipped_products_yaml_is_valid():
    cat = load_catalog(ROOT / "products.yaml", ROOT)
    assert set(cat.products) >= {"mama", "plan2027", "slogi"}
    for key, p in cat.products.items():
        assert PRODUCT_KEY_RE.match(key)
        assert len(p.rk_description) <= 100
        assert p.price > 0
    mama, plan, slogi = cat.products["mama"], cat.products["plan2027"], cat.products["slogi"]
    assert mama.price == 1990   # гайд «20 форматов» (Владимир поднял 03.12.2026)
    assert slogi.price == 990
    # 29.11: допродажи выключены, пока курс не утверждён (архив — docs/upsell_archive.md)
    for p in (mama, plan, slogi):
        assert p.bundle is None and p.upsell is None


def _yaml(tmp_path, text):
    p = tmp_path / "p.yaml"
    p.write_text(text, encoding="utf-8")
    return p


def test_bad_key(tmp_path):
    y = _yaml(tmp_path, TEST_YAML.replace("  slogi:", "  'slogi!':"))
    with pytest.raises(ConfigError):
        load_catalog(y, tmp_path)


def test_long_description(tmp_path):
    y = _yaml(tmp_path, TEST_YAML.replace('rk_description: "PDF-курс"', 'rk_description: "' + "а" * 101 + '"'))
    with pytest.raises(ConfigError):
        load_catalog(y, tmp_path)


def test_special_chars_in_description(tmp_path):
    y = _yaml(tmp_path, TEST_YAML.replace('rk_description: "PDF-курс"', 'rk_description: "Курс & «кавычки»"'))
    with pytest.raises(ConfigError):
        load_catalog(y, tmp_path)


def test_bundle_to_missing_product(tmp_path):
    y = _yaml(tmp_path, TEST_YAML.replace("bundle: {with: mama, price: 1990}\n    upsell:\n      product: mama",
                                          "bundle: {with: nope, price: 1990}\n    upsell:\n      product: mama"))
    with pytest.raises(ConfigError):
        load_catalog(y, tmp_path)


def test_upsell_to_self(tmp_path):
    y = _yaml(tmp_path, TEST_YAML.replace("upsell: {product: mama,", "upsell: {product: slogi,"))
    with pytest.raises(ConfigError):
        load_catalog(y, tmp_path)


def test_quiet_hours_parse():
    assert _parse_quiet_hours("23-9") == (23, 9)
    assert _parse_quiet_hours("off") is None
    assert _parse_quiet_hours("") is None
    with pytest.raises(ConfigError):
        _parse_quiet_hours("25-9")
