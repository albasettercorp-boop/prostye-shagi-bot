"""Профиль бота (аватарка и описания) ставится сам и только при изменениях."""
from __future__ import annotations

from types import SimpleNamespace

from app.main import apply_profile


class FakeBot:
    def __init__(self):
        self.calls = []

    async def set_my_description(self, description):
        self.calls.append(("description", description))

    async def set_my_short_description(self, short_description):
        self.calls.append(("short", short_description))

    async def set_my_profile_photo(self, photo):
        self.calls.append(("photo", photo.photo.path))


async def test_profile_applied_once_and_on_change(tmp_path):
    av = tmp_path / "avatar.jpg"
    av.write_bytes(b"\xff\xd8 jpg 1")
    cat = SimpleNamespace(avatar=av, description="Описание", short_description="Коротко")
    state = tmp_path / "profile_state.json"
    bot = FakeBot()
    await apply_profile(bot, cat, state)
    assert [c[0] for c in bot.calls] == ["description", "short", "photo"]
    bot.calls.clear()
    await apply_profile(bot, cat, state)            # перезапуск без изменений — ничего не трогаем
    assert bot.calls == []
    av.write_bytes(b"\xff\xd8 jpg 2")               # новая аватарка — ставим только её
    await apply_profile(bot, cat, state)
    assert [c[0] for c in bot.calls] == ["photo"]


async def test_profile_errors_do_not_stop_bot(tmp_path):
    class Broken(FakeBot):
        async def set_my_description(self, description):
            raise RuntimeError("Telegram недоступен")
    cat = SimpleNamespace(avatar=None, description="Описание", short_description="")
    await apply_profile(Broken(), cat, tmp_path / "s.json")   # не падает
