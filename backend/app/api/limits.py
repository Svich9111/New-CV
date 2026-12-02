"""Дневные лимиты черновиков и отправки партнёру — общее для `/drafts*` и «Отправить снова»
(ревью 5.3 MAJOR-1, ТЗ §10; счётчики — ``ChatRuntime.draft_gate``/``send_gate``, окно и хранилище
— ``app.core.limits``). Ответ — 429 ``rate_limited`` с ``Retry-After``, как у чата (контракт
``RateLimited``). Включаются ``FEELINGS_DRAFT_LIMITS_ENABLED`` — после того как A1 добавит 429
этим путям в контракт. В журнал — только событие, без id и текстов."""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import UTC, datetime

from fastapi import Request
from fastapi.responses import JSONResponse

from app.api.chat import help_hint, runtime
from app.config import Settings
from app.core.limits import LimitDecision, LimitGate

logger = logging.getLogger(__name__)

SENDS_LIMITED_MESSAGE = (
    "На сегодня лимит отправок партнёру исчерпан — черновик сохранён, продолжим завтра."
)


class RateLimited(Exception):
    """Дневной лимит исчерпан — 429 ``rate_limited`` с ``Retry-After``."""

    def __init__(self, decision: LimitDecision, message: str) -> None:
        super().__init__("rate_limited")
        self.decision = decision
        self.message = message


def rate_limited_response(exc: RateLimited, what: str) -> JSONResponse:
    logger.info("%s: event=rate_limited", what)
    return JSONResponse(
        status_code=429,
        content={"code": "rate_limited", "message": exc.message},
        headers={"Retry-After": str(exc.decision.retry_after_s), "Cache-Control": "no-store"},
    )


def limits_on(settings: Settings) -> bool:
    return settings.draft_limits_enabled


class SendCharge:
    """Засчитанная отправка: ``refund`` — вернуть, если ничего не отправлено (окно — то же,
    что при засчитывании). Повторный ``refund`` ничего не делает."""

    def __init__(self, gate: LimitGate | None, user_id: uuid.UUID, now: datetime) -> None:
        self._gate, self._user_id, self._now = gate, user_id, now

    async def refund(self) -> None:
        gate, self._gate = self._gate, None
        if gate is not None:
            await gate.release(self._user_id, now=self._now)

    async def refund_quietly(self) -> None:
        """Из обработчика исключения: отмена запроса не прерывает возврат, ошибки — в журнал."""
        try:
            await asyncio.shield(self.refund())
        except BaseException as exc:  # исходное исключение важнее
            logger.error("limits: send refund failed: %s", type(exc).__name__)


async def charge_send(request: Request, settings: Settings, user_id: uuid.UUID) -> SendCharge:
    """Счётчик отправок партнёру (`send`, `resend`); исчерпан — ``RateLimited``. Сообщение — с
    указанием на помощь: текст мог измениться после второй линии, а отказ здесь — до конвейера с
    его проверкой безопасности (принцип 7, §9.3 «всегда»)."""
    now = datetime.now(UTC)
    if not limits_on(settings):
        return SendCharge(None, user_id, now)
    gate = runtime(request).send_gate
    decision = await gate.acquire(user_id, settings.send_daily_limit, force=False, now=now)
    if not decision.allowed:
        raise RateLimited(decision, f"{SENDS_LIMITED_MESSAGE} {help_hint()}")
    return SendCharge(gate, user_id, now)
