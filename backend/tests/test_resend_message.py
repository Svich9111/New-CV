"""Б-86 (A1/A2, миграция 0022): «Отправить снова» — `POST /couple/messages/{id}/resend`
(`app_resend_message`; ТЗ §2 п.2, §6.2 п.2, §10; DECISIONS АР-56 дополнение, АР-13, АР-38, АР-45).

- автор своего сообщения текущей пары, остановленного `pipeline_error`/`attempts_exhausted`:
  202, `processing`, тот же одобренный оригинал (байты `original_enc` и черновик `sent` не
  меняются), счётчик и аренда обнулены, `resent_at`; предел ожидания 24 ч — от повтора;
  партнёр ничего не видит до доставки, после доставки — тот же текст;
- повтор нажатия (в том числе одновременный) — одна постановка, 202 с текущим состоянием;
- `safety`, `model_refusal`, `couple_ended`, нечитаемый текст — 409 `not_resendable`, ничего не
  изменено; получатель, посторонняя, бывшая пара, нет такого — 404;
- функция: 42501 без пользователя; гонка с выходом партнёра — без взаимоблокировки;
- в журналах нет текстов и id.

Данные выдуманные; тексты помечены уникальными метками."""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.db import sqlstate, user_scope
from app.repositories import couple_messages as repo
from tests import _pipeline_helpers as pipeline
from tests.contract import assert_matches
from tests.test_couple_messages_api import (
    FEED,
    Env,
    U,
    _error,
    _pair,
    _person,
    deliver,
    env,
    feed,
    send,
)

__all__ = ["env"]


def _app_log(caplog: pytest.LogCaptureFixture) -> str:
    """Журнал приложения (``app.*``); запросы тестового клиента httpx с путями — не он."""
    return "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("app"))


async def _row(engine: AsyncEngine, msg: uuid.UUID) -> Any:
    async with engine.connect() as c:
        return (
            await c.execute(
                text(
                    "SELECT pm.status::text AS status, pm.withheld_reason AS reason, "
                    "pm.work_lease_token AS token, pm.work_lease_until AS until, "
                    "pm.work_attempts AS attempts, pm.resent_at, pm.sent_at, "
                    "md5(pm.original_enc) AS orig, md.status::text AS draft, "
                    "md5(md.text_enc) AS draft_text FROM partner_messages pm "
                    "JOIN message_drafts md ON md.id = pm.draft_id WHERE pm.id = :m"
                ),
                {"m": msg},
            )
        ).one()


async def _fail(env: Env, msg: uuid.UUID, reason: str = "pipeline_error") -> None:
    """Остановка, как у воркера: `pipeline_error`/`model_refusal` — функцией по аренде;
    `attempts_exhausted`/`couple_ended` — их ставит захват, здесь — суперпользователь."""
    if reason in ("pipeline_error", "model_refusal", "safety"):
        assert await pipeline.withhold(env.engine, msg, reason=reason)  # type: ignore[arg-type]
        return
    async with env.engine.begin() as c:
        await c.execute(
            text("UPDATE partner_messages SET status = 'withheld', withheld_reason = :r, "
                 "work_attempts = 3 WHERE id = :m"), {"r": reason, "m": msg})  # fmt: skip


async def _scene(env: Env) -> tuple[U, U, U]:
    anna, igor = await _person(env, "Анна", "Игорь"), await _person(env, "Игорь", "Анна")
    olga = await _person(env, "Ольга", "Пётр")
    await _pair(env, anna, igor)
    return anna, igor, olga


def _url(msg: uuid.UUID | str) -> str:
    return f"{FEED}/{msg}/resend"


async def resend(env: Env, user: U, msg: uuid.UUID | str) -> Any:
    return await env.client.post(_url(msg), headers=user.headers)


# --------------------------------------------------------------------------- позитивный путь


@pytest.mark.parametrize("reason", ["pipeline_error", "attempts_exhausted"])
async def test_resend_requeues_same_approved_text(
    env: Env, reason: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    anna, igor, _ = await _scene(env)
    body = env.mark("orig")
    msg = await send(env, anna, body)
    await _fail(env, msg, reason)
    before = await _row(env.engine, msg)
    resp = await resend(env, anna, msg)
    assert resp.status_code == 202, resp.text
    assert resp.headers["cache-control"] == "no-store"
    out = resp.json()
    assert_matches(out, "PartnerMessage")
    assert (out["id"], out["status"], out["direction"], out["text"]) == (
        str(msg), "processing", "outgoing", body,
    )  # fmt: skip
    assert out["withheld_reason"] is None
    after = await _row(env.engine, msg)
    assert (after.status, after.reason, after.token, after.until, after.attempts) == (
        "processing", None, None, None, 0,
    )  # fmt: skip
    assert after.resent_at is not None and after.resent_at >= after.sent_at
    assert (after.orig, after.draft, after.draft_text) == (before.orig, "sent", before.draft_text)
    # Автор видит «в пути», получатель — ничего до доставки.
    mine = {i["id"]: i for i in (await feed(env, anna))["items"]}
    assert mine[str(msg)]["status"] == "processing"
    assert mine[str(msg)]["withheld_reason"] is None
    assert str(msg) not in {i["id"] for i in (await feed(env, igor))["items"]}
    # Конвейер берёт его снова и доставляет — тот же одобренный текст.
    claim = await pipeline.claim(env.engine, msg)
    assert claim is not None and claim.attempts == 1
    assert await pipeline.read_original(env.engine, env.keys, claim) == body
    await pipeline.deliver_text(env.engine, env.keys, msg, body, c=claim)
    got = {i["id"]: i for i in (await feed(env, igor))["items"]}
    assert got[str(msg)]["text"] == body and got[str(msg)]["status"] == "delivered"
    assert body not in _app_log(caplog) and str(msg) not in _app_log(caplog)


async def test_resend_old_message_not_exhausted_by_24h_limit(env: Env) -> None:
    """АР-45: предел ожидания 24 ч считается от «Отправить снова», а не от первой отправки."""
    anna, _, _ = await _scene(env)
    msg = await send(env, anna, env.mark("old"))
    await _fail(env, msg, "attempts_exhausted")
    async with env.engine.begin() as c:
        await c.execute(
            text("UPDATE partner_messages SET sent_at = now() - interval '3 days' WHERE id = :m"),
            {"m": msg},
        )
    assert (await resend(env, anna, msg)).status_code == 202
    claim = await pipeline.claim(env.engine, msg)
    assert claim is not None, "захват должен выдать сообщение, а не завершить его"
    async with env.engine.begin() as c:  # отпустить аренду — сообщение остаётся в конвейере
        await c.execute(text("SET LOCAL ROLE feelings_worker"))
        await c.execute(text("SELECT pipeline_release(:m, :t, NULL, false)"),
                        {"m": msg, "t": claim.token})  # fmt: skip
    # Без повтора то же старое сообщение захват завершает как исчерпанное (контроль).
    other = await send(env, anna, env.mark("old2"))
    async with env.engine.begin() as c:
        await c.execute(
            text("UPDATE partner_messages SET sent_at = now() - interval '3 days' WHERE id = :m"),
            {"m": other},
        )
    assert await pipeline.claim(env.engine, other) is None
    assert (await _row(env.engine, other)).reason == "attempts_exhausted"


async def test_repeat_press_is_one_queueing(env: Env) -> None:
    """Повтор нажатия — 202 с текущим состоянием, без новой постановки (`resent_at` и счётчик
    прежние, аренда воркера не сбрасывается); после доставки — 202 `delivered`."""
    anna, _, _ = await _scene(env)
    msg = await send(env, anna, env.mark("x"))
    await _fail(env, msg)
    assert (await resend(env, anna, msg)).status_code == 202
    first = await _row(env.engine, msg)
    claim = await pipeline.claim(env.engine, msg)
    assert claim is not None
    resp = await resend(env, anna, msg)
    assert resp.status_code == 202 and resp.json()["status"] == "processing"
    again = await _row(env.engine, msg)
    assert (again.resent_at, again.attempts, again.token) == (first.resent_at, 1, claim.token)
    await pipeline.deliver_text(env.engine, env.keys, msg, "доставлено", c=claim)
    resp = await resend(env, anna, msg)
    assert resp.status_code == 202 and resp.json()["status"] == "delivered"


async def test_concurrent_presses_queue_once(env: Env) -> None:
    """Одновременные нажатия (строка сообщения блокируется): ровно одно `queued`."""
    anna, _, _ = await _scene(env)
    msg = await send(env, anna, env.mark("x"))
    await _fail(env, msg)
    outs = await asyncio.gather(*(repo.resend(env.sm, env.keys, anna.id, msg) for _ in range(5)))
    assert sorted(o.queued for o in outs) == [False, False, False, False, True]
    assert {o.item.status for o in outs} == {"processing"}


async def _count(env: Env, msg: uuid.UUID) -> int:
    async with env.engine.connect() as c:
        n: int = (
            await c.execute(text("SELECT resend_count FROM partner_messages WHERE id = :m"),
                            {"m": msg})
        ).scalar_one()  # fmt: skip
    return n


async def test_resend_limit_three_per_message(env: Env, caplog: pytest.LogCaptureFixture) -> None:
    """АР-58 п.7 (ревью MINOR-3, ТЗ §10): не больше трёх «Отправить снова» на сообщение —
    четвёртое — 409 `not_resendable`, ничего не изменено; повтор нажатия уже поставленного
    счётчик не тратит; предел — у сообщения, другое сообщение того же автора не затронуто."""
    caplog.set_level(logging.DEBUG)
    anna, igor, _ = await _scene(env)
    msg = await send(env, anna, env.mark("x"))
    other = await send(env, anna, env.mark("y"))
    for n in (1, 2, 3):
        await _fail(env, msg, "pipeline_error" if n % 2 else "attempts_exhausted")
        assert (await resend(env, anna, msg)).status_code == 202
        assert (await resend(env, anna, msg)).status_code == 202  # повтор — без постановки
        assert await _count(env, msg) == n
    await _fail(env, msg)
    before = await _row(env.engine, msg)
    resp = await resend(env, anna, msg)
    _error(resp, 409, "not_resendable")
    assert "несколько раз" in resp.json()["message"]
    assert await _row(env.engine, msg) == before
    assert await _count(env, msg) == 3
    assert "resend_refused reason=limit" in _app_log(caplog)
    # Мимо API: функция БД — FA006, строка не меняется.
    with pytest.raises(DBAPIError) as err:
        async with user_scope(env.sm, anna.id) as s:
            await s.execute(text("SELECT app_resend_message(:m)"), {"m": msg})
    assert sqlstate(err.value) == "FA006"
    assert await _row(env.engine, msg) == before
    # Другое сообщение — своё, с нуля.
    await _fail(env, other)
    assert (await resend(env, anna, other)).status_code == 202
    assert await _count(env, other) == 1
    assert str(msg) not in {i["id"] for i in (await feed(env, igor))["items"]}
    for label in env.marks:
        assert label not in _app_log(caplog)


# --------------------------------------------------------------------------- отказы


@pytest.mark.parametrize("reason", ["safety", "model_refusal", "couple_ended"])
async def test_other_reasons_are_409_and_unchanged(env: Env, reason: str) -> None:
    anna, _, _ = await _scene(env)
    msg = await send(env, anna, env.mark("x"))
    await _fail(env, msg, reason)
    before = await _row(env.engine, msg)
    _error(await resend(env, anna, msg), 409, "not_resendable")
    assert await _row(env.engine, msg) == before


async def test_unreadable_text_is_409_and_rolled_back(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    """Текст не расшифровывается (повреждён) — 409, постановка откатывается: нечитаемое
    партнёру не уходит и конвейер не крутится вхолостую; в журнале — только код."""
    caplog.set_level(logging.DEBUG)
    anna, _, _ = await _scene(env)
    msg = await send(env, anna, env.mark("x"))
    await _fail(env, msg)
    async with env.engine.begin() as c:
        await c.execute(
            text("UPDATE message_drafts SET text_enc = '\\x00ff' WHERE id = "
                 "(SELECT draft_id FROM partner_messages WHERE id = :m)"), {"m": msg})  # fmt: skip
    before = await _row(env.engine, msg)
    _error(await resend(env, anna, msg), 409, "not_resendable")
    assert await _row(env.engine, msg) == before
    assert "resend_refused reason=unreadable" in _app_log(caplog)


async def test_recipient_outsider_ex_and_missing_are_404(env: Env) -> None:
    """Получатель, посторонняя, несуществующее, не uuid — 404 (неразличимо); после выхода из
    пары и автору — 404 (не текущая пара); ничего не меняется."""
    anna, igor, olga = await _scene(env)
    msg = await send(env, anna, env.mark("x"))
    await _fail(env, msg)
    before = await _row(env.engine, msg)
    for who, target in ((igor, msg), (olga, msg), (anna, uuid.uuid4()), (anna, "not-a-uuid")):
        _error(await resend(env, who, target), 404, "not_found")
    assert await _row(env.engine, msg) == before
    assert (await env.client.post("/api/v1/couple/leave", headers=igor.headers)).status_code == 204
    _error(await resend(env, anna, msg), 404, "not_found")
    vera = await _person(env, "Вера", "Анна")
    await _pair(env, anna, vera)
    _error(await resend(env, anna, msg), 404, "not_found")
    assert (await _row(env.engine, msg)).status == "withheld"


async def test_requires_session_and_onboarding(env: Env) -> None:
    anna, _, _ = await _scene(env)
    msg = await send(env, anna, env.mark("x"))
    resp = await env.client.post(_url(msg))
    assert resp.status_code == 401


# --------------------------------------------------------------------------- функция БД


async def test_function_without_user_is_42501(env: Env) -> None:
    async with env.engine.connect() as c, c.begin():
        await c.execute(text("SET LOCAL ROLE feelings_app"))
        with pytest.raises(DBAPIError) as err:
            await c.execute(text("SELECT app_resend_message(gen_random_uuid())"))
    assert sqlstate(err.value) == "42501"


async def test_function_privileges(env: Env) -> None:
    """EXECUTE — только `feelings_app`; SECURITY DEFINER, `search_path = public, pg_temp`."""
    sig = "app_resend_message(uuid)"
    async with env.engine.connect() as c:
        row = (
            await c.execute(
                text("SELECT prosecdef, proconfig FROM pg_proc WHERE oid = to_regprocedure(:f)"),
                {"f": sig},
            )
        ).one()
        assert row.prosecdef and "search_path=public, pg_temp" in row.proconfig
        for role in ("public", "feelings_api", "feelings_worker", "feelings_admin",
                     "feelings_billing", "feelings_app"):  # fmt: skip
            ok = (
                await c.execute(
                    text("SELECT has_function_privilege(:r, :f, 'EXECUTE')"), {"r": role, "f": sig}
                )
            ).scalar_one()
            assert ok is (role == "feelings_app"), role


async def test_app_role_cannot_write_service_columns(env: Env) -> None:
    """Обхода функции нет: прямой UPDATE статуса/причины/`resent_at` у `feelings_app` — 42501."""
    anna, _, _ = await _scene(env)
    msg = await send(env, anna, env.mark("x"))
    await _fail(env, msg)
    for sql in ("UPDATE partner_messages SET status = 'processing' WHERE id = :m",
                "UPDATE partner_messages SET resent_at = now() WHERE id = :m",
                "SELECT resent_at FROM partner_messages WHERE id = :m"):  # fmt: skip
        with pytest.raises(DBAPIError) as err:
            async with user_scope(env.sm, anna.id) as s:
                await s.execute(text(sql), {"m": msg})
        assert sqlstate(err.value) == "42501", sql


async def test_race_with_partner_leaving_no_deadlock(env: Env) -> None:
    """Гонка «Отправить снова» и выхода партнёра (АР-13: автор → пара → сообщение): без
    40P01; итог согласован — либо поставлено и захват завершает `couple_ended`, либо 404."""
    for _ in range(3):
        anna, igor, _ = await _scene(env)
        msg = await send(env, anna, env.mark("x"))
        await _fail(env, msg)
        res, left = await asyncio.gather(
            resend(env, anna, msg),
            env.client.post("/api/v1/couple/leave", headers=igor.headers),
        )
        assert left.status_code == 204, left.text
        assert res.status_code in (202, 404), res.text
        row = await _row(env.engine, msg)
        if res.status_code == 202:
            assert row.status == "processing"
            assert await pipeline.claim(env.engine, msg) is None
            assert (await _row(env.engine, msg)).reason == "couple_ended"
        else:
            assert (row.status, row.reason) == ("withheld", "pipeline_error")


async def test_other_messages_untouched(env: Env) -> None:
    """Постановка меняет одну строку: соседние остановленные и доставленные — как были."""
    anna, _, _ = await _scene(env)
    a, b = await send(env, anna, env.mark("a")), await send(env, anna, env.mark("b"))
    await _fail(env, a)
    await _fail(env, b)
    c = await send(env, anna, env.mark("c"))
    await deliver(env, c, "доставлено", adapted=False)
    before_b, before_c = await _row(env.engine, b), await _row(env.engine, c)
    assert (await resend(env, anna, a)).status_code == 202
    assert await _row(env.engine, b) == before_b
    assert await _row(env.engine, c) == before_c
