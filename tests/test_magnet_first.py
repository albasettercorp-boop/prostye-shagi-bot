"""Бесплатник v2 (flow: magnet_first, 17.12.2026): /start → сразу подарок → урок с кнопками «Посмотрела» и
«Хочу гайд» → по «Посмотрела» ещё 2 файла → альбом страниц гайда + оффер с одной кнопкой → дожимы 24 ч и 72 ч."""
from __future__ import annotations

import pytest

from app.config import ConfigError, load_catalog
from app.funnel import Funnel
from tests.conftest import TEST_YAML

BLOCK = """    flow: magnet_first
    lesson_delay_sec: 0
    video: {file: files/mama_video.mp4, filename: "Урок.mp4", caption: "Посмотри и нажми «Посмотрела»"}
    bonus_files:
      - {file: files/check.pdf, filename: "Чек-лист.pdf"}
      - {file: files/shpora.pdf, filename: "Шпаргалка.pdf"}
    preview_album: {caption: "Страницы", photos: [files/p1.jpg, files/p2.jpg, files/p3.jpg]}
    texts: {welcome: "Привет", magnet_caption: "Держи, как обещала", btn_get: "Посмотрела ✅",
            btn_more: "Хочу гайд — {price}", bonus_caption: "Лови ещё два файла", magnet_offer: "Оффер {price}"}
    followups:
      - {delay_minutes: 1440, text: "Ты успела сделать Вскрытие?"}
      - {delay_minutes: 4320, text: "Последнее от меня", photo: files/glava.jpg}
"""
OLD = """    texts: {welcome: "Привет, курс"}
    followups:
      - {delay_minutes: 20, text: "Дожим 1 {title} {price}"}
      - {delay_minutes: 1440, text: "Дожим 2"}
"""


def _yaml(block: str = BLOCK) -> str:
    assert OLD in TEST_YAML
    return TEST_YAML.replace(OLD, block, 1)


@pytest.fixture
def make(tmp_path, settings, db, messenger, clock):
    def build(block: str = BLOCK) -> Funnel:
        files = tmp_path / "files"
        files.mkdir(exist_ok=True)
        for name in ("mama_lead", "mama_paid", "plan_lead", "plan_paid", "slogi_lead", "slogi_paid", "check", "shpora"):
            (files / f"{name}.pdf").write_bytes(b"%PDF-1.4 test")
        for name in ("p1", "p2", "p3", "glava"):
            (files / f"{name}.jpg").write_bytes(b"\xff\xd8\xff")
        (files / "mama_video.mp4").write_bytes(b"\x00\x00\x00 ftypmp42")
        yml = tmp_path / "products.yaml"
        yml.write_text(_yaml(block), encoding="utf-8")
        return Funnel(settings, load_catalog(yml, tmp_path), db, messenger, clock=clock)
    return build


async def test_start_gives_gift_first_then_lesson_with_two_buttons(make, messenger):
    f = make()
    await f.open_product(1, "mama")
    msgs = messenger.to(1)
    assert [m["type"] for m in msgs] == ["file", "video"]
    assert msgs[0]["file"] == "Лид курс.pdf" and msgs[0]["caption"] == "Держи, как обещала"
    assert msgs[0]["kb"] == []                                   # подарок без условий и без кнопок продажи
    kb = msgs[1]["kb"]
    assert [b.text for row in kb for b in row] == ["Посмотрела ✅", "Хочу гайд — 1\xa0490\xa0₽"]
    assert [b.callback for row in kb for b in row] == ["get:mama", "buy:mama"]


async def test_watched_sends_two_files_then_album_and_offer(make, messenger):
    f = make()
    await f.open_product(1, "mama")
    messenger.clear()
    await f.consent_given(1, "mama")
    msgs = messenger.to(1)
    assert [m["type"] for m in msgs] == ["file", "file", "album", "text"]
    assert msgs[0]["caption"] == "Лови ещё два файла" and msgs[1]["caption"] == ""
    assert msgs[2]["files"] == ["p1.jpg", "p2.jpg", "p3.jpg"]
    assert msgs[3]["text"] == "Оффер 1\xa0490\xa0₽"
    assert [b.callback for row in msgs[3]["kb"] for b in row] == ["buy:mama"]


async def test_double_tap_watched_does_not_repeat(make, messenger):
    f = make()
    await f.open_product(1, "mama")
    await f.consent_given(1, "mama")
    messenger.clear()
    await f.consent_given(1, "mama")
    assert messenger.to(1) == []


async def test_buy_after_offer_skips_album(make, messenger):
    f = make()
    await f.open_product(1, "mama")
    await f.consent_given(1, "mama")
    messenger.clear()
    await f.show_pay_screen(1, "mama")
    assert [m["type"] for m in messenger.to(1)] == ["text"]       # альбом уже был — только экран оплаты


async def test_repeat_start_goes_straight_to_offer(make, messenger, db):
    f = make()
    await f.open_product(1, "mama")
    n_jobs = len(db.q("SELECT 1 FROM scheduled WHERE tg_id=1"))
    messenger.clear()
    await f.open_product(1, "mama")
    assert [m["type"] for m in messenger.to(1)] == ["album", "text"]
    assert len(db.q("SELECT 1 FROM scheduled WHERE tg_id=1")) == n_jobs   # дожимы не задвоились


async def test_followups_24h_text_and_72h_photo(make, messenger, clock):
    f = make()
    await f.open_product(1, "mama")
    messenger.clear()
    clock.advance(hours=25)
    await f.process_due()
    assert any("успела" in (m.get("text") or "") for m in messenger.to(1))
    messenger.clear()
    clock.advance(hours=48)
    await f.process_due()
    photos = [m for m in messenger.to(1) if m["type"] == "photo"]
    assert photos and "Последнее" in photos[0]["text"]


async def test_old_button_without_gift_sends_gift_first(make, messenger, db):
    """Кнопка из старого сообщения (подарка ещё не было) — сначала подарок, потом файлы и оффер."""
    f = make()
    await f.consent_given(1, "mama")
    assert [m["type"] for m in messenger.to(1)] == ["file", "file", "file", "album", "text"]
    assert len(db.q("SELECT 1 FROM scheduled WHERE tg_id=1")) == 2


def test_magnet_first_requires_video_and_texts(tmp_path):
    bad = BLOCK.replace('    video: {file: files/mama_video.mp4, filename: "Урок.mp4", caption: "Посмотри и нажми «Посмотрела»"}\n', "")
    yml = tmp_path / "products.yaml"
    yml.write_text(_yaml(bad), encoding="utf-8")
    with pytest.raises(ConfigError, match="magnet_first"):
        load_catalog(yml, tmp_path)
    yml.write_text(_yaml(BLOCK.replace(' magnet_offer: "Оффер {price}"', ' magnet_offer: ""')), encoding="utf-8")
    with pytest.raises(ConfigError, match="magnet_offer"):
        load_catalog(yml, tmp_path)


def test_bonus_files_only_with_flow(tmp_path):
    yml = tmp_path / "products.yaml"
    yml.write_text(_yaml(BLOCK.replace("    flow: magnet_first\n", "")), encoding="utf-8")
    with pytest.raises(ConfigError, match="bonus_files"):
        load_catalog(yml, tmp_path)
