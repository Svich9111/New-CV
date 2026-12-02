"""Дневные лимиты (ТЗ §10 «лимит запросов на пользователя в сутки»; контракт ``RateLimited``,
АР-32 п.5): реплики агенту в личном чате, а также черновики и отправка партнёру (ревью 5.3
MAJOR-1, отдельные счётчики — свой префикс ключа). Плюс счётчик неудачных входов администратора
(``FailureWindow``, предложение A7 к ревью 5.3 MINOR-2).

Окно — календарные сутки UTC: счётчик сбрасывается в 00:00 UTC, ``Retry-After`` — целые секунды
до этого момента (не меньше 1). Засчитываются реплики, принятые к ответу (200), включая
кризисные; реплика, получившая 429, не засчитывается. Кризисная реплика (``force=True``)
засчитывается и при исчерпанном лимите, но не отклоняется (ТЗ §9.3, §11 п.5).

Хранилище — Redis (есть в стеке, ``FEELINGS_REDIS_URL``): проверка и увеличение — один скрипт
Lua, атомарно для нескольких процессов сервера; ключ живёт до конца окна (+ запас). В тестах —
``MemoryDailyLimit`` с тем же интерфейсом (один процесс). В ключе — только id пользователя и
дата, текстов нет."""

from __future__ import annotations

import asyncio
import logging
import math
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

logger = logging.getLogger(__name__)

KEY_PREFIX = "feelings:chat:daily"
DRAFTS_KEY_PREFIX = "feelings:drafts:daily"  # POST /drafts и /drafts/{id}/regenerate
SENDS_KEY_PREFIX = "feelings:sends:daily"  # /drafts/{id}/send и /couple/messages/{id}/resend
KEY_TTL_EXTRA_S = 3600  # ключ переживает окно на час: часы узлов могут немного расходиться


@dataclass(frozen=True)
class LimitDecision:
    allowed: bool
    count: int  # реплик в окне после решения (при отказе — сколько уже было)
    retry_after_s: int  # секунды до следующего окна (≥ 1)


def window(now: datetime) -> tuple[str, int]:
    """(метка окна, секунды до его конца ≥ 1) для момента ``now`` (с часовым поясом)."""
    utc = now.astimezone(UTC)
    start = utc.replace(hour=0, minute=0, second=0, microsecond=0)
    left = (start + timedelta(days=1) - utc).total_seconds()
    return start.strftime("%Y%m%d"), max(1, math.ceil(left))


class DailyLimit(Protocol):
    async def acquire(
        self, user_id: uuid.UUID, limit: int, *, force: bool, now: datetime | None = None
    ) -> LimitDecision:
        """Засчитать реплику, если в окне меньше ``limit`` (или ``force``); иначе — отказ без
        увеличения счётчика."""
        ...


class RefundableLimit(DailyLimit, Protocol):
    async def release(self, user_id: uuid.UUID, *, now: datetime | None = None) -> None:
        """Вернуть одно засчитанное в окне ``now`` (не ниже 0): действие не состоялось."""
        ...


class MemoryDailyLimit:
    """Счётчик в памяти процесса — для тестов и локального запуска без Redis."""

    def __init__(self) -> None:
        self._counts: dict[tuple[uuid.UUID, str], int] = {}
        self._lock = asyncio.Lock()

    async def acquire(
        self, user_id: uuid.UUID, limit: int, *, force: bool, now: datetime | None = None
    ) -> LimitDecision:
        label, left = window(now or datetime.now(UTC))
        async with self._lock:
            key = (user_id, label)
            count = self._counts.get(key, 0)
            if not force and count >= limit:
                return LimitDecision(False, count, left)
            self._counts[key] = count + 1
            return LimitDecision(True, count + 1, left)

    async def release(self, user_id: uuid.UUID, *, now: datetime | None = None) -> None:
        label, _ = window(now or datetime.now(UTC))
        async with self._lock:
            key = (user_id, label)
            if self._counts.get(key, 0) > 0:
                self._counts[key] -= 1


# KEYS[1] — ключ окна; ARGV: лимит, force (0/1), TTL. → новый счётчик или -(текущий + 1) при
# отказе (0 при отказе неотличим от «принят первым», поэтому со сдвигом).
_ACQUIRE_LUA = """
local c = tonumber(redis.call('GET', KEYS[1]) or '0')
if ARGV[2] == '0' and c >= tonumber(ARGV[1]) then
  return -(c + 1)
end
c = redis.call('INCR', KEYS[1])
redis.call('EXPIRE', KEYS[1], tonumber(ARGV[3]))
return c
"""


# KEYS[1] — ключ окна. Уменьшить, только если счётчик есть и больше 0.
_RELEASE_LUA = """
local c = tonumber(redis.call('GET', KEYS[1]) or '0')
if c > 0 then
  return redis.call('DECR', KEYS[1])
end
return 0
"""


class RedisDailyLimit:
    """Счётчик в Redis (продуктив). ``client`` — ``redis.asyncio.Redis``; ``prefix`` — вид
    лимита (чат, черновики, отправка — разные ключи одного клиента, ``scoped``)."""

    def __init__(self, client: Any, prefix: str = KEY_PREFIX) -> None:
        self._client = client
        self._prefix = prefix
        self._script = client.register_script(_ACQUIRE_LUA)
        self._release = client.register_script(_RELEASE_LUA)

    @property
    def client(self) -> Any:
        return self._client

    def scoped(self, prefix: str) -> RedisDailyLimit:
        """Тот же клиент Redis, другой вид счётчика (закрывает клиент исходный объект)."""
        return RedisDailyLimit(self._client, prefix)

    @classmethod
    def from_url(cls, url: str) -> RedisDailyLimit:
        from redis.asyncio import Redis

        return cls(Redis.from_url(url, socket_timeout=2.0, socket_connect_timeout=2.0))

    async def acquire(
        self, user_id: uuid.UUID, limit: int, *, force: bool, now: datetime | None = None
    ) -> LimitDecision:
        label, left = window(now or datetime.now(UTC))
        key = f"{self._prefix}:{user_id}:{label}"
        result = int(
            await self._script(keys=[key], args=[limit, 1 if force else 0, left + KEY_TTL_EXTRA_S])
        )
        if result < 0:
            return LimitDecision(False, -result - 1, left)
        return LimitDecision(True, result, left)

    async def release(self, user_id: uuid.UUID, *, now: datetime | None = None) -> None:
        label, _ = window(now or datetime.now(UTC))
        await self._release(keys=[f"{self._prefix}:{user_id}:{label}"], args=[])

    async def aclose(self) -> None:
        await self._client.aclose()


# --------------------------------------------------------------------------- «выключатель»

GATE_TIMEOUT_S = 0.5  # Redis отвечает за миллисекунды; дольше — считаем недоступным
GATE_COOLDOWN_S = 30.0  # после сбоя столько не ходим в Redis (как у чата, АР-34)


class LimitGate:
    """Дневной лимит с «выключателем» (АР-34, как ``ChatRuntime.acquire``): хранилище
    недоступно (ошибка или дольше ``timeout_s``) — ``cooldown_s`` его не опрашиваем, считает
    запасной счётчик процесса; в журнал — ``error`` с видом лимита, без id и текстов. Лимит
    защищает расходы, не безопасность: сбой хранилища ответ не отменяет и лимит не снимает.
    ``release`` — вернуть засчитанное (действие не состоялось), без гарантий: ошибка хранилища
    только пишется в журнал (счёт — в безопасную сторону)."""

    def __init__(
        self,
        name: str,
        store: RefundableLimit | None = None,
        *,
        timeout_s: float = GATE_TIMEOUT_S,
        cooldown_s: float = GATE_COOLDOWN_S,
    ) -> None:
        self.name = name
        self.store: RefundableLimit = store if store is not None else MemoryDailyLimit()
        self.fallback = MemoryDailyLimit()
        self.timeout_s = timeout_s
        self.cooldown_s = cooldown_s
        self._down_until: float | None = None

    def _store_up(self) -> bool:
        now = asyncio.get_running_loop().time()
        return self._down_until is None or now >= self._down_until

    def _trip(self, exc: BaseException) -> None:
        self._down_until = asyncio.get_running_loop().time() + self.cooldown_s
        logger.error(
            "limits: %s store unavailable (%s); process counter for %ss",
            self.name,
            type(exc).__name__,
            self.cooldown_s,
        )

    async def acquire(
        self, user_id: uuid.UUID, limit: int, *, force: bool, now: datetime | None = None
    ) -> LimitDecision:
        if self._store_up():
            try:
                return await asyncio.wait_for(
                    self.store.acquire(user_id, limit, force=force, now=now), self.timeout_s
                )
            except Exception as exc:
                self._trip(exc)
        return await self.fallback.acquire(user_id, limit, force=force, now=now)

    async def release(self, user_id: uuid.UUID, *, now: datetime | None = None) -> None:
        if self._store_up():
            try:
                await asyncio.wait_for(self.store.release(user_id, now=now), self.timeout_s)
                return
            except Exception as exc:
                self._trip(exc)
                return
        await self.fallback.release(user_id, now=now)


# --------------------------------------------------------------------------- неудачные входы


@dataclass(frozen=True)
class WindowState:
    count: int
    retry_after_s: int  # секунды до конца окна (≥ 1)


def fixed_window(now: float, window_s: int) -> tuple[int, int]:
    """(номер окна, секунды до его конца ≥ 1) для момента ``now`` (секунды эпохи)."""
    index = int(now // window_s)
    return index, max(1, math.ceil((index + 1) * window_s - now))


class FailureWindow(Protocol):
    async def count(self, key: str, window_s: int, *, now: float | None = None) -> WindowState:
        """Сколько неудач по ``key`` в текущем окне длиной ``window_s``."""
        ...

    async def add(self, key: str, window_s: int, *, now: float | None = None) -> WindowState:
        """Засчитать неудачу по ``key`` в текущем окне; вернуть новое состояние."""
        ...


class MemoryFailureWindow:
    """Счётчик неудач в памяти процесса — тесты и запуск без Redis."""

    def __init__(self) -> None:
        self._counts: dict[tuple[str, int, int], int] = {}

    async def count(self, key: str, window_s: int, *, now: float | None = None) -> WindowState:
        index, left = fixed_window(time.time() if now is None else now, window_s)
        return WindowState(self._counts.get((key, window_s, index), 0), left)

    async def add(self, key: str, window_s: int, *, now: float | None = None) -> WindowState:
        index, left = fixed_window(time.time() if now is None else now, window_s)
        k = (key, window_s, index)
        # старые окна не нужны: держим только текущие
        for old in [o for o in self._counts if o[0] == key and o[1] == window_s and o[2] != index]:
            del self._counts[old]
        self._counts[k] = self._counts.get(k, 0) + 1
        return WindowState(self._counts[k], left)


_ADD_LUA = """
local c = redis.call('INCR', KEYS[1])
if c == 1 then
  redis.call('EXPIRE', KEYS[1], tonumber(ARGV[1]))
end
return c
"""


class RedisFailureWindow:
    """Счётчик неудач в Redis: ключ ``feelings:admin:fail:<key>:<окно>:<номер>``, живёт до конца
    окна (+ запас). ``key`` — без секретов и без адреса целиком (вызывающий передаёт хеш)."""

    PREFIX = "feelings:admin:fail"

    def __init__(self, client: Any) -> None:
        self._client = client
        self._add = client.register_script(_ADD_LUA)

    def _key(self, key: str, window_s: int, index: int) -> str:
        return f"{self.PREFIX}:{key}:{window_s}:{index}"

    async def count(self, key: str, window_s: int, *, now: float | None = None) -> WindowState:
        index, left = fixed_window(time.time() if now is None else now, window_s)
        raw = await self._client.get(self._key(key, window_s, index))
        return WindowState(int(raw or 0), left)

    async def add(self, key: str, window_s: int, *, now: float | None = None) -> WindowState:
        index, left = fixed_window(time.time() if now is None else now, window_s)
        c = int(await self._add(keys=[self._key(key, window_s, index)], args=[left + 60]))
        return WindowState(c, left)
