"""Устойчивость к недоступности Telegram (30.11.2026: сервер в РФ не достаёт до api.telegram.org)."""
from __future__ import annotations

from app.funnel import ERROR, OK
from conftest import FakeMessenger
from test_qa_fixes import U, open_order, paid_files, result


class DownMessenger(FakeMessenger):
    """Telegram недоступен целиком: ни одно сообщение не уходит (как TelegramNetworkError после 3 попыток)."""

    def __init__(self) -> None:
        super().__init__()
        self.down = True
        self.net_failures = 0
        self.sent_ok = 0

    async def send_text_id(self, tg_id, text, keyboard=None):
        if self.down:
            self.net_failures += 1
            return ERROR, None
        self.sent_ok += 1
        return await super().send_text_id(tg_id, text, keyboard)

    async def send_file(self, tg_id, spec, caption="", keyboard=None):
        if self.down:
            self.net_failures += 1
            return ERROR
        self.sent_ok += 1
        return await super().send_file(tg_id, spec, caption, keyboard)


async def test_paid_order_delivered_after_long_outage(settings, catalog, db, clock):
    """Оплатили, пока Telegram недоступен 3 часа: раньше после 5 попыток (~20 минут) выдача прекращалась
    до тех пор, пока человек сам не напишет боту. Теперь бот повторяет, пока связь не вернётся."""
    from app.funnel import Funnel
    m = DownMessenger()
    f = Funnel(settings, catalog, db, m, clock=clock)
    order = open_order(f)
    f.handle_result(result(order))
    await f.drain()
    assert db.get_order(order.id).delivery_attempts == 0      # сбой связи попыткой не считается
    for _ in range(18):                                       # 3 часа, планировщик каждые 10 минут
        clock.advance(minutes=10)
        await f.process_due()
    assert paid_files(m) == [] and db.get_order(order.id).delivery_attempts == 0
    m.down = False
    clock.advance(minutes=3)
    await f.process_due()
    assert paid_files(m) == ["Планер.pdf"]
    assert db.get_order(order.id).delivered_at is not None
    texts = [x["text"] for x in m.to(U) if x["type"] == "text"]
    assert texts.count("Спасибо") == 1


async def test_outage_retry_not_more_often_than_every_2_minutes(settings, catalog, db, clock):
    from app.funnel import Funnel
    m = DownMessenger()
    f = Funnel(settings, catalog, db, m, clock=clock)
    order = open_order(f)
    f.handle_result(result(order))
    await f.drain()
    tries = m.net_failures
    for _ in range(5):                       # 5 проходов планировщика за 100 секунд
        clock.advance(minutes=20 / 60)
        await f.process_due()
    assert m.net_failures == tries           # раньше чем через 2 минуты не повторяет
    clock.advance(minutes=1)
    await f.process_due()
    assert m.net_failures > tries


async def test_queued_starts_after_outage_answered_once(funnel, messenger, db, clock):
    """4 сообщения /start plan2027 накопились за час простоя — человек получает самотест один раз."""
    sent = clock() - 3600
    for i in range(4):
        await funnel.start(U, "anna", "Анна", "plan2027", sent_at=sent + i * 600)
    starts = [x for x in messenger.to(U) if x["type"] in ("text", "file", "photo")]
    assert len(starts) >= 1
    first_batch = len(starts)
    await funnel.start(U, "anna", "Анна", "plan2027", sent_at=sent + 2400)
    assert len([x for x in messenger.to(U) if x["type"] in ("text", "file", "photo")]) == first_batch
    events = [r["event"] for r in db.q("SELECT event FROM events WHERE tg_id=? ORDER BY id", (U,))]
    assert events.count("start") == 1 and events.count("start_repeat") == 4


async def test_fresh_repeat_start_still_answered(funnel, messenger, clock):
    """Свежий повторный /start (человек сам нажал ещё раз) по-прежнему получает ответ."""
    await funnel.start(U, "anna", "Анна", "plan2027", sent_at=clock())
    n = len(messenger.to(U))
    await funnel.start(U, "anna", "Анна", "plan2027", sent_at=clock())
    assert len(messenger.to(U)) > n
