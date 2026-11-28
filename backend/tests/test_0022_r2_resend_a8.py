"""A8, связка 0022, раунд 2: предел «Отправить снова» (АР-58 п.7, ревью MINOR-3; ТЗ §10, §2 п.2)
сверх ``test_resend_message.py::test_resend_limit_three_per_message`` (A1).

- границы: третье нажатие ещё ставит, четвёртое — 409 `not_resendable`;
- гонка: шесть одновременных HTTP-нажатий при `resend_count = 2` — одна постановка, счётчик 3;
  шесть одновременных при `resend_count = 3` — все 409, строка не меняется;
- нажатие уже поставленного или доставленного сообщения на пределе — 202 с текущим состоянием,
  не 409 и не расход предела;
- остановка безопасностью на пределе — прежний отказ (`reason`), а не «предел»;
- счётчик не подделать: `feelings_app` не читает и не пишет `resend_count` (42501); CHECK
  отвергает отрицательный и ненулевой без `resent_at` (23514).

Данные выдуманные."""

from __future__ import annotations

import asyncio
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.db import sqlstate, user_scope
from tests import _pipeline_helpers as pipeline
from tests.test_couple_messages_api import Env, env, send
from tests.test_resend_message import _count, _error, _fail, _row, _scene, resend

__all__ = ["env"]


async def _to_count(env: Env, anna: object, msg: uuid.UUID, n: int) -> None:
    for _ in range(n):
        await _fail(env, msg)
        assert (await resend(env, anna, msg)).status_code == 202
    assert await _count(env, msg) == n


async def test_limit_boundary_and_concurrent_presses_at_two_and_three(env: Env) -> None:
    anna, _, _ = await _scene(env)
    msg = await send(env, anna, env.mark("x"))
    await _to_count(env, anna, msg, 2)
    await _fail(env, msg, "attempts_exhausted")
    outs = await asyncio.gather(*(resend(env, anna, msg) for _ in range(6)))
    assert [o.status_code for o in outs] == [202] * 6, [o.text for o in outs]
    assert {o.json()["status"] for o in outs} == {"processing"}
    assert await _count(env, msg) == 3
    queued = await _row(env.engine, msg)
    assert queued.status == "processing" and queued.resent_at is not None

    await _fail(env, msg)
    before = await _row(env.engine, msg)
    outs = await asyncio.gather(*(resend(env, anna, msg) for _ in range(6)))
    for o in outs:
        _error(o, 409, "not_resendable")
        assert "несколько раз" in o.json()["message"]
    assert await _row(env.engine, msg) == before
    assert await _count(env, msg) == 3


async def test_press_at_limit_when_queued_or_delivered_is_202_not_409(env: Env) -> None:
    """Повтор нажатия поставленного (`processing`) и доставленного на пределе — 202 с текущим
    состоянием: предел касается только новой постановки и не тратится."""
    anna, _, _ = await _scene(env)
    msg = await send(env, anna, env.mark("x"))
    await _to_count(env, anna, msg, 3)
    resp = await resend(env, anna, msg)
    assert resp.status_code == 202 and resp.json()["status"] == "processing", resp.text
    claim = await pipeline.claim(env.engine, msg)
    assert claim is not None
    await pipeline.deliver_text(env.engine, env.keys, msg, "доставлено", c=claim)
    resp = await resend(env, anna, msg)
    assert resp.status_code == 202 and resp.json()["status"] == "delivered", resp.text
    assert "resend_count" not in resp.json()
    assert await _count(env, msg) == 3


async def test_safety_at_limit_keeps_reason_refusal(env: Env) -> None:
    """На пределе остановленное безопасностью — тот же отказ «нельзя отправить снова» (FA005), не
    «предел»: причину остановки предел не маскирует."""
    anna, _, _ = await _scene(env)
    msg = await send(env, anna, env.mark("x"))
    await _to_count(env, anna, msg, 3)
    await _fail(env, msg, "safety")
    resp = await resend(env, anna, msg)
    _error(resp, 409, "not_resendable")
    assert "несколько раз" not in resp.json()["message"]
    with pytest.raises(DBAPIError) as err:
        async with user_scope(env.sm, anna.id) as s:
            await s.execute(text("SELECT app_resend_message(:m)"), {"m": msg})
    assert sqlstate(err.value) == "FA005"


async def test_resend_count_not_writable_by_app_and_checked(env: Env) -> None:
    anna, _, _ = await _scene(env)
    msg = await send(env, anna, env.mark("x"))
    await _fail(env, msg)
    for sql in ("UPDATE partner_messages SET resend_count = 0 WHERE id = :m",
                "SELECT resend_count FROM partner_messages WHERE id = :m"):  # fmt: skip
        with pytest.raises(DBAPIError) as err:
            async with user_scope(env.sm, anna.id) as s:
                await s.execute(text(sql), {"m": msg})
        assert sqlstate(err.value) == "42501", sql
    for sql in ("UPDATE partner_messages SET resend_count = -1, resent_at = now() WHERE id = :m",
                "UPDATE partner_messages SET resend_count = 1, resent_at = NULL WHERE id = :m"):  # fmt: skip
        with pytest.raises(DBAPIError) as err:
            async with env.engine.begin() as c:
                await c.execute(text(sql), {"m": msg})
        assert sqlstate(err.value) == "23514", sql
    assert await _count(env, msg) == 0
