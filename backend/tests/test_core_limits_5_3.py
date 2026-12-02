"""Ревью безопасности 5.3 (A2): счётчики ``app.core.limits`` для черновиков и отправки —
``LimitGate`` («выключатель» АР-34 и возврат засчитанного), ``RedisDailyLimit.scoped``/``release``
(отдельные ключи у чата, черновиков и отправки; возврат не уводит счётчик ниже нуля и не трогает
другое окно)."""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.core.limits import (
    DRAFTS_KEY_PREFIX,
    SENDS_KEY_PREFIX,
    LimitGate,
    MemoryDailyLimit,
    RedisDailyLimit,
)
from tests.test_chat_api_a8 import redis_url

__all__ = ["redis_url"]

NOON = datetime(2026, 12, 2, 12, tzinfo=UTC)


async def test_memory_release_floor_and_window() -> None:
    lim, uid = MemoryDailyLimit(), uuid.uuid4()
    assert (await lim.acquire(uid, 1, force=False, now=NOON)).allowed
    assert not (await lim.acquire(uid, 1, force=False, now=NOON)).allowed
    await lim.release(uid, now=NOON + timedelta(days=1))  # другое окно — не трогает
    assert not (await lim.acquire(uid, 1, force=False, now=NOON)).allowed
    await lim.release(uid, now=NOON)
    await lim.release(uid, now=NOON)  # ниже нуля не уходит
    assert (await lim.acquire(uid, 1, force=False, now=NOON)).count == 1


async def test_gate_trips_to_process_counter_and_back(caplog: pytest.LogCaptureFixture) -> None:
    class Broken(MemoryDailyLimit):
        down = True

        async def acquire(self, *a: Any, **k: Any) -> Any:
            if self.down:
                raise ConnectionError("redis down")
            return await super().acquire(*a, **k)

    caplog.set_level(logging.DEBUG)
    store = Broken()
    gate, uid = LimitGate("drafts", store, cooldown_s=0.2), uuid.uuid4()
    first = await gate.acquire(uid, 2, force=False)
    assert first.allowed  # сбой хранилища ответ не отменяет
    assert (await gate.acquire(uid, 2, force=False)).allowed
    assert not (await gate.acquire(uid, 2, force=False)).allowed  # лимит не снят
    assert (await gate.acquire(uid, 2, force=True)).allowed  # кризис — всегда
    assert "limits: drafts store unavailable (ConnectionError)" in caplog.text
    assert str(uid) not in caplog.text
    store.down = False
    await asyncio.sleep(0.25)
    assert (await gate.acquire(uid, 2, force=False)).count == 1  # снова хранилище


async def test_gate_timeout_does_not_hang() -> None:
    class Hanging(MemoryDailyLimit):
        async def acquire(self, *a: Any, **k: Any) -> Any:
            await asyncio.sleep(30)

        async def release(self, *a: Any, **k: Any) -> None:
            await asyncio.sleep(30)

    gate = LimitGate("sends", Hanging(), timeout_s=0.1, cooldown_s=60)
    uid = uuid.uuid4()
    loop = asyncio.get_running_loop()
    started = loop.time()
    assert (await gate.acquire(uid, 1, force=False)).allowed
    await gate.release(uid)
    assert (await gate.acquire(uid, 1, force=False)).allowed  # возврат — в запасной счётчик
    assert loop.time() - started < 1.0


async def test_redis_scoped_keys_and_release(redis_url: str) -> None:
    chat = RedisDailyLimit.from_url(redis_url)
    drafts, sends = chat.scoped(DRAFTS_KEY_PREFIX), chat.scoped(SENDS_KEY_PREFIX)
    uid = uuid.uuid4()
    try:
        assert (await chat.acquire(uid, 1, force=False, now=NOON)).allowed
        assert (await drafts.acquire(uid, 1, force=False, now=NOON)).allowed
        assert not (await drafts.acquire(uid, 1, force=False, now=NOON)).allowed
        assert (await sends.acquire(uid, 1, force=False, now=NOON)).allowed  # свой счётчик
        await sends.release(uid, now=NOON)
        await sends.release(uid, now=NOON)  # ниже нуля не уходит
        assert (await sends.acquire(uid, 1, force=False, now=NOON)).count == 1
        await drafts.release(uid, now=NOON + timedelta(days=1))  # другое окно — нет ключа
        assert not (await drafts.acquire(uid, 1, force=False, now=NOON)).allowed
        keys = sorted(k.decode() for k in await chat.client.keys("*"))
        assert len(keys) == 3
        for prefix in ("feelings:chat:daily", DRAFTS_KEY_PREFIX, SENDS_KEY_PREFIX):
            assert any(re.fullmatch(rf"{prefix}:{uid}:20261202", k) for k in keys), keys
    finally:
        await chat.aclose()
