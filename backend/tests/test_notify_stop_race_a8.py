"""A8: причина нестабильности ``test_workers_a8.py::test_stop_releases_every_unsent_lease``
(отчёт ``docs/reviews/flaky-workers-a8.md``; Б-88, АР-49 п.4; ТЗ §10 «надёжность»).

``NotifyWorker.run_forever`` опрашивает очередь каждые ``poll_s``. Если остановка (SIGTERM)
пришла, пока захват уже выполняется, задачи успевают снять свои аренды (Б-88: токен снят, срок
пуст — «свободно сразу»), а выполняющийся захват после этого берёт те же строки снова. Цикл
создаёт по ним задачи, а ``_send`` проверяет остановку только перед повтором (``n > 0``) —
первая отправка идёт уже после остановки. Освобождённая для следующего процесса аренда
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
from sqlalchemy.ext.asyncio import AsyncEngine

from app.repositories import notify_work as nw
from tests.test_couple_functions import SM
from tests.test_notify_worker import FakeTg, _lease, delivered, nworker, tg_error
from tests.test_pipeline_db import P, _msg, _pair, _park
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


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="A8-FLAKY-1: захват, начатый до остановки, перехватывает только что снятые аренды; "
    "первая отправка после остановки не проверяет stop (notify.py run_forever/_send)",
)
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
