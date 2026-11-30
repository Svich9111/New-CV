"""A8: причина нестабильности ``test_workers_a8.py::test_stop_releases_every_unsent_lease``
(отчёт ``docs/reviews/flaky-workers-a8.md``; Б-88, АР-49 п.4; ТЗ §10 «надёжность»).

До Б-108: ``NotifyWorker.run_forever`` опрашивает очередь каждые ``poll_s``. Если остановка (SIGTERM)
пришла, пока захват уже выполняется, задачи успевают снять свои аренды (Б-88: токен снят, срок
пуст — «свободно сразу»), а выполняющийся захват после этого берёт те же строки снова. Цикл
создаёт по ним задачи, а ``_send`` проверяет остановку только перед повтором (``n > 0``) —
первая отправка шла уже после остановки (исправлено в Б-108: остановка проверяется и перед
первой отправкой, и после поиска чата перед ``sendMessage``). Освобождённая для следующего процесса аренда
перехвачена самим останавливающимся процессом: уведомления уходят после SIGTERM, вопреки
«при остановке новые не захватываются» (docstring ``run_forever``, АР-49 п.4).

Здесь гонка воспроизводится детерминированно: второй захват ждёт остановки и снятия аренд и
только потом выполняется. Данные выдуманные."""

from __future__ import annotations

import asyncio
import time
import uuid
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.repositories import notify_work as nw
from tests.test_couple_functions import SM
from tests.test_notify_worker import FakeTg, _lease, chat_of, delivered, nworker, tg_error
from tests.test_pipeline_db import P, _expire, _msg, _pair, _park
from tests.test_worker_health import until


@pytest.fixture
async def pair(sessionmaker: SM, engine: AsyncEngine) -> tuple[P, P, uuid.UUID]:
    await _park(engine)
    return await _pair(sessionmaker, engine)


async def _all_released(engine: AsyncEngine, mids: list[uuid.UUID]) -> bool:
    for mid in mids:
        held, _left, _attempts = await _lease(engine, mid)
        if held:
            return False
    return True


async def test_claim_in_flight_at_stop_does_not_send_released_notifications(
    sessionmaker: SM,
    engine: AsyncEngine,
    pair: tuple[P, P, uuid.UUID],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Б-88, АР-49 п.4: остановка пришла во время захвата (цикл опрашивает очередь каждые
    ``poll_s``) — ни одного уведомления после остановки: запросов к Telegram столько же, сколько
    первых отправок (все 502), отправленных нет; аренда каждого снята, попытка не израсходована,
    отметки нет — следующий процесс отправит их сам."""
    anna, igor, _ = pair
    mids = [await delivered(sessionmaker, engine, who) for who in (anna, igor, anna)]
    tg = FakeTg(*[tg_error(502) for _ in mids])
    w = nworker(engine, tg, retry_pause_s=30.0, sleep=asyncio.sleep)
    stop = asyncio.Event()
    real_claim = nw.claim
    calls = 0
    late: list[int] = []

    async def claim(*a: Any, **k: Any) -> Any:
        """Первый захват — как есть. Следующий «начат» до остановки, а его запрос доходит до
        БД после того, как задачи сняли аренды (так бывает под нагрузкой)."""
        nonlocal calls
        calls += 1
        if calls == 1:
            return await real_claim(*a, **k)
        end = time.monotonic() + 20
        while not (stop.is_set() and await _all_released(engine, mids)):
            assert time.monotonic() < end, "остановка и снятие аренд не наступили"
            await asyncio.sleep(0.02)
        got = await real_claim(*a, **k)
        late.append(len(got))
        return got

    monkeypatch.setattr(nw, "claim", claim)
    task = asyncio.create_task(w.run_forever(poll_s=0.05, stop=stop))
    try:
        await until(lambda: len(tg.requests) >= len(mids))
        await asyncio.sleep(0.2)
        stop.set()
        await asyncio.wait_for(task, 20)
    finally:
        if not task.done():
            task.cancel()
        await w.api.aclose()
    assert late, "захват в момент остановки не смоделирован"
    # Факт: в 2 из 4 известных падений полного прогона — (5, 2) и (6, 3) вместо (3, 0).
    assert (len(tg.requests), len(tg.sent)) == (len(mids), 0), (late, len(tg.requests))
    for mid in mids:
        held, left_s, attempts = await _lease(engine, mid)
        row = await _msg(engine, mid)
        assert row is not None and row["notify_done_at"] is None, mid
        assert not held and attempts == 0 and (left_s is None or left_s <= 1.0), mid


# --------------------------------------------------------------------------- Б-108: окна остановки
# Проверка правки Б-108 (``docs/reviews/b108-test.md``): остановка в каждом окне ``_send``/
# ``_attempt``. Данные выдуманные; Telegram — ``FakeTg`` без сети.


def _gate_lookup(
    monkeypatch: pytest.MonkeyPatch, *, hold: set[uuid.UUID], release: asyncio.Event,
    gone: set[uuid.UUID] | None = None,
) -> list[uuid.UUID]:  # fmt: skip
    """Поиск чата получателя (``users.notification_chat_id``) для ``hold`` ждёт ``release``
    («медленная БД»); для ``gone`` — «получатель удалён» (None). Возвращает журнал вызовов."""
    from app.repositories import users

    original = users.notification_chat_id
    calls: list[uuid.UUID] = []

    async def lookup(sm: Any, uid: uuid.UUID) -> int | None:
        calls.append(uid)
        if uid in hold:
            await asyncio.wait_for(release.wait(), 20)
        if gone and uid in gone:
            return None
        return await original(sm, uid)

    monkeypatch.setattr(users, "notification_chat_id", lookup)
    return calls


async def _stop_when(task: asyncio.Task[None], stop: asyncio.Event, release: asyncio.Event) -> None:
    """Остановка, затем — «ответ БД» на поиск чата; процесс должен выйти сам."""
    stop.set()
    await asyncio.sleep(0.05)
    release.set()
    await asyncio.wait_for(task, 20)


async def test_stop_during_chat_lookup_does_not_call_send_message(
    sessionmaker: SM,
    engine: AsyncEngine,
    pair: tuple[P, P, uuid.UUID],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Б-108 (новое окно в ``_attempt``), АР-49 п.4, Б-88; ТЗ §4.4 п.3, §10: остановка пришла,
    пока искался чат получателя, — ``sendMessage`` не вызывается; аренда снята сразу без
    расхода попытки, отметки нет; следующий процесс (без ``_expire``) отправляет ровно одно."""
    anna, igor, _ = pair
    mid = await delivered(sessionmaker, engine, anna)  # получатель — Игорь
    release = asyncio.Event()
    calls = _gate_lookup(monkeypatch, hold={igor.user_id}, release=release)
    tg = FakeTg()
    w = nworker(engine, tg, sleep=asyncio.sleep)
    stop = asyncio.Event()
    task = asyncio.create_task(w.run_forever(poll_s=0.05, stop=stop))
    try:
        await until(lambda: len(calls) >= 1)
        await _stop_when(task, stop, release)
    finally:
        if not task.done():
            task.cancel()
        await w.api.aclose()
    assert tg.requests == [], "sendMessage после остановки"
    row = await _msg(engine, mid)
    assert row is not None and row["notify_done_at"] is None
    held, left_s, attempts = await _lease(engine, mid)
    assert not held and attempts == 0 and (left_s is None or left_s <= 1.0), (held, left_s)
    # Следующий процесс — сразу, без ожидания конца аренды; ровно одно уведомление.
    monkeypatch.undo()
    fresh_tg = FakeTg()
    fresh = nworker(engine, fresh_tg)
    out = await fresh.run_once()
    assert [(o.status, o.attempts) for o in out] == [("sent", 1)]
    assert await fresh.run_once() == []
    await _expire(engine, mid)
    assert await fresh.run_once() == [], "повторная отправка после отметки"
    await fresh.api.aclose()
    assert len(fresh_tg.requests) == 1 and len(fresh_tg.sent) == 1
    assert fresh_tg.sent[0]["chat_id"] == await chat_of(engine, igor.user_id)


async def test_stop_during_chat_lookup_under_429_pause_keeps_remaining_retry_after(
    sessionmaker: SM,
    engine: AsyncEngine,
    pair: tuple[P, P, uuid.UUID],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Б-108 + Б-88: идёт пауза 429 (``retry_after=60`` от соседнего уведомления), остановка
    пришла во время поиска чата — ``sendMessage`` не вызывается, аренда снята без расхода
    попытки с отсрочкой на остаток паузы (лимит бота общий для всех процессов): следующий
    процесс не бьёт в Telegram до конца ``retry_after``."""
    anna, igor, _ = pair
    held_mid = await delivered(sessionmaker, engine, anna)  # получатель Игорь — поиск ждёт
    first = await delivered(sessionmaker, engine, igor)  # получатель Анна — 429
    release = asyncio.Event()
    _gate_lookup(monkeypatch, hold={igor.user_id}, release=release)
    tg = FakeTg(tg_error(429, retry_after=60))
    w = nworker(engine, tg, sleep=asyncio.sleep)
    stop = asyncio.Event()
    task = asyncio.create_task(w.run_forever(poll_s=0.05, stop=stop))
    try:
        await until(lambda: len(tg.requests) >= 1)
        await asyncio.sleep(0.2)
        assert w.paused
        await _stop_when(task, stop, release)
    finally:
        if not task.done():
            task.cancel()
        await w.api.aclose()
    assert len(tg.requests) == 1 and tg.sent == [], "sendMessage после остановки"
    assert tg.requests[0]["chat_id"] == await chat_of(engine, anna.user_id)
    for mid in (held_mid, first):
        row = await _msg(engine, mid)
        assert row is not None and row["notify_done_at"] is None, mid
        held, left_s, attempts = await _lease(engine, mid)
        assert not held and attempts == 0, (mid, held, attempts)
        assert left_s is not None and 50 < left_s <= 60, (mid, left_s)


async def test_stop_while_send_message_in_flight_finishes_and_marks_once(
    sessionmaker: SM,
    engine: AsyncEngine,
    pair: tuple[P, P, uuid.UUID],
) -> None:
    """АР-49 п.4, ТЗ §4.4 п.3 («ровно одно»): ``sendMessage`` уже начат, пришла остановка —
    запрос дорабатывается и отмечается (``sent``); второе сообщение, захваченное вместе с ним,
    но ещё не отправленное, — не отправляется. Следующий процесс (и после истечения аренды)
    первое не повторяет, второе отправляет ровно один раз."""
    anna, igor, _ = pair
    mids = [await delivered(sessionmaker, engine, who) for who in (anna, igor)]
    tg = FakeTg(delay_s=0.6)
    w = nworker(engine, tg, batch=1, sleep=asyncio.sleep)
    stop = asyncio.Event()
    task = asyncio.create_task(w.run_forever(poll_s=0.05, stop=stop))
    try:
        await until(lambda: len(tg.requests) == 1)
        stop.set()
        await asyncio.wait_for(task, 20)
    finally:
        if not task.done():
            task.cancel()
        await w.api.aclose()
    assert len(tg.requests) == 1 and len(tg.sent) == 1
    rows = {mid: await _msg(engine, mid) for mid in mids}
    done = [mid for mid, r in rows.items() if r is not None and r["notify_done_at"] is not None]
    assert len(done) == 1, "начатый запрос не отмечен"
    (rest,) = [mid for mid in mids if mid not in done]
    held, _left, attempts = await _lease(engine, rest)
    assert not held and attempts == 0
    fresh_tg = FakeTg()
    fresh = nworker(engine, fresh_tg)
    for mid in mids:
        await _expire(engine, mid)
    out = await fresh.run_once()
    assert [o.status for o in out] == ["sent"]
    assert await fresh.run_once() == []
    await fresh.api.aclose()
    assert len(fresh_tg.sent) == 1
    assert {tg.sent[0]["chat_id"], fresh_tg.sent[0]["chat_id"]} == {
        await chat_of(engine, anna.user_id),
        await chat_of(engine, igor.user_id),
    }, "повторная отправка одному получателю"


async def test_stop_during_lookup_recipient_gone_nothing_sent(
    sessionmaker: SM,
    engine: AsyncEngine,
    pair: tuple[P, P, uuid.UUID],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Б-47 + Б-108: остановка во время поиска чата, а получатель удалён (``no_chat``) — запроса
    к Telegram нет; исход окончательный (отметка ``no_chat`` без отправки, как и без
    остановки), следующий процесс ничего не отправляет. Процесс выходит, ошибок нет."""
    anna, igor, _ = pair
    mid = await delivered(sessionmaker, engine, anna)
    release = asyncio.Event()
    calls = _gate_lookup(monkeypatch, hold={igor.user_id}, release=release, gone={igor.user_id})
    tg = FakeTg()
    w = nworker(engine, tg, sleep=asyncio.sleep)
    stop = asyncio.Event()
    task = asyncio.create_task(w.run_forever(poll_s=0.05, stop=stop))
    try:
        await until(lambda: len(calls) >= 1)
        await _stop_when(task, stop, release)
    finally:
        if not task.done():
            task.cancel()
        await w.api.aclose()
    assert tg.requests == []
    row = await _msg(engine, mid)
    assert row is not None and row["notify_done_at"] is not None
    held, _left, _attempts = await _lease(engine, mid)
    assert not held
    monkeypatch.undo()
    fresh_tg = FakeTg()
    fresh = nworker(engine, fresh_tg)
    await _expire(engine, mid)
    assert await fresh.run_once() == []
    await fresh.api.aclose()
    assert fresh_tg.requests == []


async def test_late_claim_at_stop_recipient_gone_nothing_sent_nothing_lost(
    sessionmaker: SM,
    engine: AsyncEngine,
    pair: tuple[P, P, uuid.UUID],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Б-108 (проверка в начале ``_send``) + Б-47: захват завершился уже после остановки, а
    получатель тем временем удалён — задача ничего не ищет и не отправляет, снимает аренду без
    расхода попытки; следующий процесс сразу закрывает его без запроса к Telegram (отметку без
    выдачи ставит БД при захвате)."""
    anna, igor, _ = pair
    mid = await delivered(sessionmaker, engine, anna)
    tg = FakeTg()
    w = nworker(engine, tg, sleep=asyncio.sleep)
    stop = asyncio.Event()
    real_claim = nw.claim

    async def claim(*a: Any, **k: Any) -> Any:
        # Захват «начат» до остановки, а ответ БД пришёл после неё.
        await asyncio.wait_for(stop.wait(), 20)
        return await real_claim(*a, **k)

    monkeypatch.setattr(nw, "claim", claim)
    calls = _gate_lookup(monkeypatch, hold=set(), release=asyncio.Event(), gone={igor.user_id})
    task = asyncio.create_task(w.run_forever(poll_s=0.05, stop=stop))
    try:
        await asyncio.sleep(0.1)
        stop.set()
        await asyncio.wait_for(task, 20)
    finally:
        if not task.done():
            task.cancel()
        await w.api.aclose()
    assert tg.requests == [] and calls == [], "после остановки начата отправка"
    row = await _msg(engine, mid)
    assert row is not None and row["notify_done_at"] is None
    held, left_s, attempts = await _lease(engine, mid)
    assert not held and attempts == 0 and (left_s is None or left_s <= 1.0)
    monkeypatch.undo()
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE users SET deleted_at = now() WHERE id = :u"), {"u": igor.user_id}
        )
    fresh_tg = FakeTg()
    fresh = nworker(engine, fresh_tg)
    out = await fresh.run_once()
    await fresh.api.aclose()
    # Получатель удалён до захвата — отметку без выдачи ставит БД (``pipeline_claim_notify``).
    assert out == [] and fresh_tg.requests == []
    row = await _msg(engine, mid)
    assert row is not None and row["notify_done_at"] is not None
