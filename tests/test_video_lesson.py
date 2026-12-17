"""Видео-урок перед лид-магнитом: /start → ролик с кнопкой «Досмотрел» → лид-магнит с оффером → дожим."""
from __future__ import annotations

import pytest

from app.config import ConfigError, load_catalog
from app.funnel import Funnel
from tests.conftest import TEST_YAML

VIDEO_BLOCK = """
    video: {file: files/mama_video.mp4, filename: "Урок.mp4", caption: "Досмотри до конца и получи промпты"}
    texts: {welcome: "Привет, курс", btn_get: "Досмотрел ✓"}
"""


def _yaml_with_video() -> str:
    return TEST_YAML.replace('    texts: {welcome: "Привет, курс"}\n', VIDEO_BLOCK.lstrip("\n"), 1)


@pytest.fixture
def make(tmp_path, settings, db, messenger, clock):
    def build(with_file: bool = True) -> Funnel:
        files = tmp_path / "files"
        files.mkdir(exist_ok=True)
        for name in ("mama_lead", "mama_paid", "plan_lead", "plan_paid", "slogi_lead", "slogi_paid"):
            (files / f"{name}.pdf").write_bytes(b"%PDF-1.4 test")
        if with_file:
            (files / "mama_video.mp4").write_bytes(b"\x00\x00\x00 ftypmp42")
        yml = tmp_path / "products.yaml"
        yml.write_text(_yaml_with_video(), encoding="utf-8")
        return Funnel(settings, load_catalog(yml, tmp_path), db, messenger, clock=clock)
    return build


async def test_start_sends_video_with_watched_button(make, messenger):
    f = make()
    await f.open_product(1, "mama")
    msgs = messenger.to(1)
    assert [m["type"] for m in msgs] == ["video"]
    assert msgs[0]["text"] == "Досмотри до конца и получи промпты"
    assert msgs[0]["kb"][0][0].text == "Досмотрел ✓"
    assert msgs[0]["kb"][0][0].callback == "get:mama"


async def test_watched_gives_lead_magnet_with_offer_and_followups(make, messenger, db, clock):
    f = make()
    await f.open_product(1, "mama")
    messenger.clear()
    await f.consent_given(1, "mama")
    assert messenger.files_to(1) == ["Лид курс.pdf"]
    file_msg = [m for m in messenger.to(1) if m["type"] == "file"][0]
    assert file_msg["kb"][0][0].callback == "buy:mama"
    clock.advance(minutes=25)
    await f.process_due()
    assert any("Дожим 1" in (m.get("text") or "") for m in messenger.to(1))


async def test_second_start_after_watched_shows_video_with_buy_button(make, messenger, db):
    """05.12.2026: пришёл по ссылке снова — урок показываем, под ним кнопка гайда; промпты повторно не шлём."""
    f = make()
    await f.open_product(1, "mama")
    await f.consent_given(1, "mama")
    n_jobs = len(db.q("SELECT 1 FROM scheduled WHERE tg_id=1"))
    messenger.clear()
    await f.open_product(1, "mama")
    msgs = messenger.to(1)
    assert [m["type"] for m in msgs] == ["video"]
    assert msgs[0]["kb"][0][0].callback == "buy:mama"
    assert len(db.q("SELECT 1 FROM scheduled WHERE tg_id=1")) == n_jobs   # дожимы не задвоились


async def test_missing_video_file_falls_back_to_text_button(make, messenger):
    f = make(with_file=False)
    await f.open_product(1, "mama")
    msgs = messenger.to(1)
    assert [m["type"] for m in msgs] == ["text"]
    assert msgs[0]["kb"][0][0].callback == "get:mama"


def test_video_requires_watched_button(tmp_path):
    yml = tmp_path / "products.yaml"
    yml.write_text(_yaml_with_video().replace(', btn_get: "Досмотрел ✓"', ""), encoding="utf-8")
    with pytest.raises(ConfigError, match="btn_get"):
        load_catalog(yml, tmp_path)


def test_video_must_be_mp4(tmp_path):
    yml = tmp_path / "products.yaml"
    yml.write_text(_yaml_with_video().replace("mama_video.mp4", "mama_video.mov"), encoding="utf-8")
    with pytest.raises(ConfigError, match="mp4"):
        load_catalog(yml, tmp_path)


def test_shipped_video_has_size_and_cover():
    """05.12.2026: без width/height iPhone показывал урок квадратом. 17.12.2026: урок v2 вертикальный;
    обложка приходит вместе с роликом от Продакшна и кладётся на сервер."""
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    cat = load_catalog(root / "products.yaml", root)
    v = cat.get("mama").video
    assert v.width and v.height and v.duration and v.thumb   # обложку кладут на сервер вместе с уроком
