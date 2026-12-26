"""Продукт на паузе (26.12.2026, «фокус на гайде»): новых лидов, дожимов и оплат нет, по старой ссылке —
«Продажи … сейчас закрыты»; купившие получают файл как раньше; данные не удаляются; новые метки mama видны в /src."""
from __future__ import annotations

import pytest

from test_funnel import pay

U1, U2, U3 = 111, 222, 333


def events(db, tg):
    return [r["event"] for r in db.q("SELECT event FROM events WHERE tg_id=? ORDER BY id", (tg,))]


async def test_paused_product_old_link_says_closed_and_makes_no_lead(funnel, messenger, db):
    p = funnel.catalog.get("plan2027")
    p.paused = True
    await funnel.start(U1, None, None, "plan2027-r1")
    texts = [m.get("text") or "" for m in messenger.to(U1)]
    assert funnel.common("sale_closed", title=p.title) in texts
    assert not any(m["type"] == "file" for m in messenger.to(U1))
    assert db.one("SELECT COUNT(*) c FROM leads WHERE tg_id=?", (U1,))["c"] == 0
    assert "paused_ask" in events(db, U1)


async def test_paused_product_buyer_still_gets_file_and_followups_skip(funnel, messenger, db, clock):
    p = funnel.catalog.get("plan2027")
    await funnel.start(U2, None, None, "plan2027")          # лид до паузы — дожимы в очереди
    await pay(funnel, "s", "plan2027", U3)                   # покупатель до паузы
    p.paused = True
    pending = db.one("SELECT COUNT(*) c FROM scheduled WHERE tg_id=? AND kind='followup' AND status='pending'",
                     (U2,))["c"]
    assert pending > 0
    clock.advance(10 * 86400)
    await funnel.process_due()
    assert db.one("SELECT COUNT(*) c FROM scheduled WHERE tg_id=? AND kind='followup' AND status='sent'",
                  (U2,))["c"] == 0                           # дожимы на паузе не уходят
    messenger.sent.clear()
    await funnel.start(U3, None, None, "plan2027")
    assert any(m["type"] == "file" for m in messenger.to(U3))   # купившая — снова получает файл


async def test_new_mama_tags_visible_in_src(funnel, db):
    for u, tag in ((U1, "ruka"), (U2, "ak2-gaid"), (U3, "ak2-bio")):
        await funnel.start(u, None, None, f"mama-{tag}")
        assert f"src:{tag}" in events(db, u)
    text = funnel.sources_text()
    for tag in ("ruka", "ak2-gaid", "ak2-bio"):
        assert tag in text


@pytest.mark.keep_paused
def test_shipped_only_guide_on_sale():
    from datetime import date
    from app.config import load_catalog
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    cat = load_catalog(root / "products.yaml", root)
    on = [k for k, p in cat.products.items() if p.is_on_sale(date(2026, 12, 27))]
    assert on == ["mama"]
    assert cat.get("plan2027").paused and cat.get("slogi").paused
