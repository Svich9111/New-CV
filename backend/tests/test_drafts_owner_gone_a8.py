"""Б-106, Б-107 (A8): негативные сценарии к правке «автор удалил аккаунт во время записи черновика».

ТЗ §4.5 п.3 (удаление аккаунта: данные удаляются, пара распадается), §2 п.2 (без «Отправить»
ничего не уходит), §4.4 (ФТ-07 «другой вариант», ФТ-08 «Отправить»); DECISIONS АР-13, АР-38
(порядок блокировок «пользователь → агент → черновик»). Источники: docs/reviews/0022-review-r4.md
(MINOR-R4-1), docs/reviews/0022-test-r4.md (Н-2).

- Удаляет аккаунт **партнёр**, а не автор: прежний код — 409 ``couple_not_active``, не 401
  (зафиксированное и ещё не зафиксированное удаление).
- Удаление аккаунта (автора и партнёра) во время ``POST /drafts/{id}/send``: 401 / 409, партнёр
  ничего не получает.
- Две одновременные записи черновика одного автора и незафиксированное удаление — обе 401, ни 500,
  ни 40P01, ни 23503; то же на уровне слоя доступа (две вставки и «другой вариант»).
- Повтор гонки 10 раз: с открытым удалением (детерминированно) и без координации.

Модели — заглушки; данные выдуманные; тексты помечены уникальными метками."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.ai import drafts as ai_drafts
from app.db import sqlstate
from app.repositories import texts
from tests.test_0022_r3_a8 import _drafts_of, _scene, _wrap_once
from tests.test_couple_functions import _try
from tests.test_drafts_api import (
    DRAFTS,
    Env,
    Model,
    _error,
    create,
    env,
    ok_draft,
    partner_messages,
)

__all__ = ["env"]

DELETE = "SELECT app_delete_account()"
RACE_REPEATS = 10


async def _user_exists(env: Env, uid: uuid.UUID) -> bool:
    async with env.engine.connect() as c:
        n = await c.execute(text("SELECT count(*) FROM users WHERE id = :u"), {"u": uid})
        return bool(n.scalar_one())


async def _open_delete(env: Env, uid: uuid.UUID) -> AsyncConnection:
    """``app_delete_account()`` пользователя ``uid`` в открытой транзакции: строки удалены, но
    не зафиксированы (как ``holder`` в ``test_account_delete.py``)."""
    conn = await env.engine.connect()
    await conn.begin()
    await conn.execute(text("SET LOCAL ROLE feelings_app"))
    await conn.execute(text("SELECT set_config('app.user_id', :u, true)"), {"u": str(uid)})
    await conn.execute(text(DELETE))
    return conn


async def _commit_when(
    env: Env, conn: AsyncConnection, waiters: int, task: Any = None, settle: float = 0.0
) -> None:
    """Фиксирует открытое удаление, когда ``waiters`` сеансов ждут блокировку или ``task``
    (запрос) уже завершился, — смотря что раньше; ``settle`` — дать остальным дойти до своей
    блокировки (или завершиться) перед фиксацией."""
    try:
        async with env.engine.connect() as watch_conn:
            watch = await watch_conn.execution_options(isolation_level="AUTOCOMMIT")
            for _ in range(400):
                if task is not None and task.done():
                    break
                got = (
                    await watch.execute(
                        text("SELECT count(*) FROM pg_stat_activity WHERE datname = "
                             "current_database() AND wait_event_type = 'Lock'")
                    )
                ).scalar_one()  # fmt: skip
                if got >= waiters:
                    break
                await asyncio.sleep(0.025)
            else:
                raise AssertionError(f"нет {waiters} ожидающих блокировку и запрос не завершён")
        await asyncio.sleep(settle)
        await conn.commit()
    finally:
        await conn.close()


def _no_server_error(resp: httpx.Response) -> None:
    assert resp.status_code < 500, resp.text


# --------------------------------------------------------------------- удаляет партнёр, не автор


async def test_partner_deletes_account_while_model_runs_409_not_401(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ТЗ §4.5 п.3, 0022 (A8-0022-1): аккаунт удалил **партнёр**, пока шла модель автора, — пара
    распалась: 409 ``couple_not_active`` (как прежде), а не 401 (автор жив); черновика нет."""
    anna, igor, _ = await _scene(env)
    env.use(Model(env.mark("партнёр-ушёл")))
    before = await partner_messages(env)

    async def partner_gone() -> None:
        assert (await env.client.delete("/api/v1/me", headers=igor.headers)).status_code == 204

    _wrap_once(monkeypatch, ai_drafts, "_generate", partner_gone, after=True)
    _error(await create(env, anna), 409, "couple_not_active")
    assert await _drafts_of(env, anna) == []
    assert await partner_messages(env) == before
    assert await _user_exists(env, anna.id)
    assert not await _user_exists(env, igor.id)


async def test_partner_open_delete_while_author_writes_not_401(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ТЗ §4.5 п.3: удаление аккаунта **партнёра** ещё не зафиксировано к записи черновика
    автора. Строку автора удаление не держит — ``_lock_author`` не должен давать 401. Ответ — не
    401 и не 5xx; черновик, если и записан, — прежней пары: не отдаётся, не отправляется,
    партнёру ничего не уходит."""
    anna, igor, _ = await _scene(env)
    env.use(Model(env.mark("партнёр-удаляется")))
    before = await partner_messages(env)
    holder: dict[str, AsyncConnection] = {}
    started = asyncio.Event()

    async def start() -> None:
        holder["c"] = await _open_delete(env, igor.id)
        started.set()

    _wrap_once(monkeypatch, ai_drafts, "_generate", start, after=True)
    req = asyncio.ensure_future(create(env, anna))
    await asyncio.wait_for(started.wait(), timeout=30)
    await _commit_when(env, holder["c"], 1, req)
    resp = await asyncio.wait_for(req, timeout=30)
    _no_server_error(resp)
    assert resp.status_code != 401, resp.text
    if resp.status_code == 201:
        d = resp.json()["id"]
        _error(await env.client.get(f"{DRAFTS}/{d}", headers=anna.headers), 404, "not_found")
        send = await env.client.post(
            f"{DRAFTS}/{d}/send", headers=anna.headers, json={"expected_version": 1}
        )
        assert send.status_code in (404, 409), send.text
    else:
        _error(resp, 409, "couple_not_active")
    assert await partner_messages(env) == before
    assert await _user_exists(env, anna.id)
    assert not await _user_exists(env, igor.id)


async def test_partner_deletes_account_while_regenerate_runs_not_401(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ФТ-07, ТЗ §4.5 п.3: «другой вариант», а партнёр удалил аккаунт, пока шла модель, —
    черновик закрыт выходом из пары: 409 ``not_editable`` (как до правки), не 401; версия 2 не
    записана."""
    anna, igor, _ = await _scene(env)
    env.use(Model(env.mark("первый"), env.mark("второй")))
    d = ok_draft(await create(env, anna))["id"]

    async def partner_gone() -> None:
        assert (await env.client.delete("/api/v1/me", headers=igor.headers)).status_code == 204

    _wrap_once(monkeypatch, ai_drafts, "_generate", partner_gone, after=True)
    resp = await env.client.post(f"{DRAFTS}/{d}/regenerate", headers=anna.headers)
    # выход партнёра закрыл черновик (``rejected``, 0022) — прежний код «нельзя изменить»
    _error(resp, 409, "not_editable")
    async with env.engine.connect() as c:
        v = (
            await c.execute(text("SELECT version FROM message_drafts WHERE id = :d"), {"d": d})
        ).scalar_one()
    assert v == 1


# ------------------------------------------------------------------ удаление во время «Отправить»


async def test_send_while_author_open_delete_401_nothing_sent(env: Env) -> None:
    """ФТ-08, ТЗ §2 п.2, §4.5 п.3: «Отправить», пока удаление аккаунта автора не зафиксировано, —
    ``app_send_draft`` ждёт строку автора и отвечает 401; сообщения партнёру нет."""
    anna, _, _ = await _scene(env)
    env.use(Model(env.mark("отправка-при-удалении")))
    d = ok_draft(await create(env, anna))["id"]
    before = await partner_messages(env)
    conn = await _open_delete(env, anna.id)
    req = asyncio.ensure_future(
        env.client.post(f"{DRAFTS}/{d}/send", headers=anna.headers, json={"expected_version": 1})
    )
    await _commit_when(env, conn, 1, req)
    resp = await asyncio.wait_for(req, timeout=30)
    _error(resp, 401, "unauthorized")
    assert await partner_messages(env) == before
    assert not await _user_exists(env, anna.id)


async def test_send_while_partner_open_delete_409_nothing_sent(env: Env) -> None:
    """ФТ-08, ТЗ §4.5 п.3: «Отправить», пока удаление аккаунта **партнёра** не зафиксировано, —
    пара распадается: 409 ``couple_not_active``, не 401 и не 5xx; сообщения нет."""
    anna, igor, _ = await _scene(env)
    env.use(Model(env.mark("отправка-партнёр-удаляется")))
    d = ok_draft(await create(env, anna))["id"]
    before = await partner_messages(env)
    conn = await _open_delete(env, igor.id)
    req = asyncio.ensure_future(
        env.client.post(f"{DRAFTS}/{d}/send", headers=anna.headers, json={"expected_version": 1})
    )
    await _commit_when(env, conn, 1, req)
    resp = await asyncio.wait_for(req, timeout=30)
    _error(resp, 409, "couple_not_active")
    assert await partner_messages(env) == before
    assert await _user_exists(env, anna.id)


# ------------------------------------------------- две одновременные записи и открытое удаление


async def test_two_concurrent_creates_with_open_author_delete_both_401(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Б-106: два одновременных ``POST /drafts`` автора; удаление его аккаунта начато (не
    зафиксировано), когда обе модели ответили. Обе записи ждут строку автора: оба ответа 401,
    ни 500 (23503), ни 40P01; черновиков и сообщений нет."""
    anna, _, _ = await _scene(env)
    env.use(Model(env.mark("двойное-нажатие")))
    before = await partner_messages(env)
    real = ai_drafts._generate
    arrived = 0
    gate = asyncio.Event()
    holder: dict[str, AsyncConnection] = {}

    async def both_then_delete(*args: Any, **kwargs: Any) -> Any:
        nonlocal arrived
        out = await real(*args, **kwargs)
        arrived += 1
        if arrived == 2:
            holder["c"] = await _open_delete(env, anna.id)
            gate.set()
        await gate.wait()
        return out

    monkeypatch.setattr(ai_drafts, "_generate", both_then_delete)
    reqs = asyncio.ensure_future(asyncio.gather(create(env, anna), create(env, anna)))
    await asyncio.wait_for(gate.wait(), timeout=30)
    await _commit_when(env, holder["c"], 2, reqs)
    for resp in await asyncio.wait_for(reqs, timeout=30):
        _error(resp, 401, "unauthorized")
    assert await _drafts_of(env, anna) == []
    assert await partner_messages(env) == before
    assert not await _user_exists(env, anna.id)


async def _writers(env: Env, uid: uuid.UUID, agent: uuid.UUID, did: uuid.UUID) -> list[Any]:
    async def one(coro: Any) -> object:
        try:
            return await coro
        except texts.AuthorGone:
            return "AuthorGone"
        except texts.NoActiveCouple:
            return "NoActiveCouple"
        except DBAPIError as exc:
            return f"sqlstate:{sqlstate(exc)}"

    return [
        one(texts.create_draft(env.sm, env.keys, uid, agent, env.mark("вставка-1"))),
        one(texts.create_draft(env.sm, env.keys, uid, agent, env.mark("вставка-2"))),
        one(
            texts.replace_draft_text(env.sm, env.keys, uid, did, env.mark("v2"), expected_version=1)
        ),
    ]


@pytest.mark.parametrize("attempt", range(RACE_REPEATS))
async def test_open_delete_vs_three_writers_repeated(env: Env, attempt: int) -> None:
    """Б-106/Б-107, повтор ×10: удаление аккаунта автора открыто; две вставки черновика и
    «другой вариант» ждут строку автора. После фиксации — все три ``AuthorGone`` (401), ни
    23503, ни 40P01, ни пустой ``UPDATE`` (None → 409)."""
    anna, _, _ = await _scene(env)
    agent = await texts.own_agent_id(env.sm, anna.id)
    assert agent is not None
    did = await texts.create_draft(env.sm, env.keys, anna.id, agent, env.mark("v1"))
    conn = await _open_delete(env, anna.id)
    tasks = asyncio.ensure_future(asyncio.gather(*await _writers(env, anna.id, agent, did)))
    await _commit_when(env, conn, 3, tasks)
    got = await asyncio.wait_for(tasks, timeout=30)
    assert got == ["AuthorGone"] * 3, (attempt, got)
    assert await _drafts_of(env, anna) == []


@pytest.mark.parametrize("attempt", range(RACE_REPEATS))
async def test_uncoordinated_delete_vs_writers_repeated(env: Env, attempt: int) -> None:
    """Б-106/Б-107, повтор ×10 без координации: удаление и три записи запускаются одновременно.
    Каждая запись — либо прошла (id / версия 2, черновик затем ушёл каскадом), либо
    ``AuthorGone``; удаление проходит. Ни 23503, ни 40P01, ни 500."""
    anna, _, _ = await _scene(env)
    agent = await texts.own_agent_id(env.sm, anna.id)
    assert agent is not None
    did = await texts.create_draft(env.sm, env.keys, anna.id, agent, env.mark("v1"))
    writers = await _writers(env, anna.id, agent, did)
    *got, deleted = await asyncio.wait_for(
        asyncio.gather(*writers, _try(env.sm, anna.id, DELETE)), timeout=30
    )
    assert deleted is None, (attempt, deleted)
    for g in got[:2]:
        assert g == "AuthorGone" or isinstance(g, uuid.UUID), (attempt, got)
    assert got[2] in ("AuthorGone", 2), (attempt, got)
    assert not await _user_exists(env, anna.id)
    assert await _drafts_of(env, anna) == []


@pytest.mark.parametrize("attempt", range(RACE_REPEATS))
async def test_open_partner_delete_vs_author_writers_repeated(env: Env, attempt: int) -> None:
    """ТЗ §4.5 п.3, повтор ×10: открыто удаление аккаунта **партнёра**; автор пишет черновики.
    Ни одна запись не получает ``AuthorGone`` (автор жив) и не падает с 23503/40P01; черновики,
    записанные в прежнюю пару, не отправляются (FA003) — партнёру ничего не уходит."""
    anna, igor, _ = await _scene(env)
    agent = await texts.own_agent_id(env.sm, anna.id)
    assert agent is not None
    did = await texts.create_draft(env.sm, env.keys, anna.id, agent, env.mark("v1"))
    before = await partner_messages(env)
    conn = await _open_delete(env, igor.id)
    tasks = asyncio.ensure_future(asyncio.gather(*await _writers(env, anna.id, agent, did)))
    # строку автора удаление партнёра не держит: ждёт только «другой вариант» (строку черновика
    # держит ``app_leave_couple``), вставкам ждать нечего
    await _commit_when(env, conn, 1, tasks, settle=0.3)
    got = await asyncio.wait_for(tasks, timeout=30)
    # вставка: id или NoActiveCouple (409); «другой вариант»: 2 или None (черновик не этой пары)
    for g in got[:2]:
        assert g == "NoActiveCouple" or isinstance(g, uuid.UUID), (attempt, got)
    assert got[2] in (2, None), (attempt, got)
    assert await _user_exists(env, anna.id)
    assert await partner_messages(env) == before
    for row in await _drafts_of(env, anna):
        resp = await env.client.post(
            f"{DRAFTS}/{row.id}/send", headers=anna.headers, json={"expected_version": 1}
        )
        assert resp.status_code in (404, 409), resp.text
    assert await partner_messages(env) == before


@pytest.mark.parametrize("op", ["create", "replace"])
async def test_delete_waits_on_author_row_held_by_draft_write(env: Env, op: str) -> None:
    """АР-13/АР-38, Б-106 (ревью A6 MINOR-1: ``test_draft_write_first_then_delete_no_deadlock``
    зелёный и без ``_lock_author``). Запись черновика взяла строку автора и ждёт агента/черновик
    (их держит третья транзакция); удаление аккаунта, начатое позже, должно встать **на строке
    автора** (``tuple``-блокировка ``users`` у сеанса удаления, ждёт транзакцию записи), а не
    дальше по каскаду. Затем всё снимается: запись проходит, удаление — тоже, без 40P01/23503."""
    anna, _, _ = await _scene(env)
    agent = await texts.own_agent_id(env.sm, anna.id)
    assert agent is not None
    if op == "create":
        lock_sql, params = "SELECT 1 FROM agents WHERE id = :x FOR UPDATE", {"x": agent}
    else:
        did = await texts.create_draft(env.sm, env.keys, anna.id, agent, env.mark("v1"))
        lock_sql, params = "SELECT 1 FROM message_drafts WHERE id = :x FOR UPDATE", {"x": did}

    async def write() -> object:
        if op == "create":
            return await texts.create_draft(env.sm, env.keys, anna.id, agent, env.mark("новый"))
        return await texts.replace_draft_text(
            env.sm, env.keys, anna.id, did, env.mark("v2"), expected_version=1
        )

    async def waits() -> int:
        async with env.engine.connect() as c:
            return int(
                (
                    await c.execute(
                        text("SELECT count(*) FROM pg_stat_activity WHERE datname = "
                             "current_database() AND wait_event_type = 'Lock'")
                    )
                ).scalar_one()
            )  # fmt: skip

    async def until(n: int) -> None:
        for _ in range(400):
            if await waits() >= n:
                return
            await asyncio.sleep(0.025)
        raise AssertionError(f"нет {n} ожидающих")

    on_users = False
    async with env.engine.connect() as holder:
        await holder.execute(text(lock_sql), params)
        try:
            t_write = asyncio.ensure_future(write())
            await until(1)
            t_del = asyncio.ensure_future(_try(env.sm, anna.id, DELETE))
            await until(2)
            async with env.engine.connect() as c:
                on_users = bool(
                    (
                        await c.execute(
                            text("SELECT EXISTS (SELECT 1 FROM pg_locks l JOIN pg_stat_activity a "
                                 "ON a.pid = l.pid WHERE a.datname = current_database() "
                                 "AND a.query LIKE '%app_delete_account%' "
                                 "AND a.pid <> pg_backend_pid() AND l.locktype = 'tuple' "
                                 "AND l.relation = 'users'::regclass)")
                        )
                    ).scalar_one()
                )  # fmt: skip
        finally:
            await holder.rollback()
    written, deleted = await asyncio.wait_for(asyncio.gather(t_write, t_del), timeout=30)
    assert on_users, "удаление ждёт не строку автора — запись не взяла её первой"
    assert deleted is None
    assert written is not None
    assert not await _user_exists(env, anna.id)
    assert await _drafts_of(env, anna) == []
