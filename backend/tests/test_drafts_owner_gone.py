"""Б-106, Б-107: автор удаляет аккаунт, пока пишется черновик (A1, 0022 р.4: MINOR-R4-1, Н-2).

ТЗ §4.5 п.3 (удаление аккаунта), §2 п.2 (без «Отправить» ничего не уходит); DECISIONS АР-13,
АР-38 (порядок блокировок «пользователь → агент → черновик»).

- ``POST /drafts``: удаление аккаунта автора начато и **ещё не зафиксировано** к записи черновика
  (транзакция удаления держится открытой, как ``holder`` в ``test_account_delete.py``). Запись
  ждёт его на строке автора (``FOR KEY SHARE``) и отвечает 401, а не 500 (23503 внешнего ключа
  агента); черновика и сообщений нет.
- ``POST /drafts/{id}/regenerate``: то же — 401 (единый код с созданием, Н-2), версия не
  записана.
- Обратный порядок: запись черновика взяла строку автора первой — удаление ждёт её с начала,
  без встречной блокировки (40P01) и без 23503; черновик уходит каскадом удаления.

Модели — заглушки; данные выдуманные; тексты помечены уникальными метками."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.ai import drafts as ai_drafts
from app.repositories import texts
from tests.test_0022_r3_a8 import _drafts_of, _scene, _wait_draft_lock_waiters, _wrap_once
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


async def _user_exists(env: Env, uid: uuid.UUID) -> bool:
    async with env.engine.connect() as c:
        n = await c.execute(text("SELECT count(*) FROM users WHERE id = :u"), {"u": uid})
        return bool(n.scalar_one())


class _OpenDelete:
    """Удаление аккаунта, выполненное в открытой транзакции (как ``holder``): строки удалены, но
    не зафиксированы. ``start`` — выполнить удаление; затем фоновая задача ждёт, пока кто-то
    встанет в ожидание блокировки, и фиксирует удаление."""

    def __init__(self, env: Env, uid: uuid.UUID) -> None:
        self.env, self.uid = env, uid
        self.conn: AsyncConnection | None = None
        self.task: asyncio.Future[Any] | None = None

    async def start(self) -> None:
        self.conn = await self.env.engine.connect()
        await self.conn.begin()
        await self.conn.execute(text("SET LOCAL ROLE feelings_app"))
        await self.conn.execute(
            text("SELECT set_config('app.user_id', :u, true)"), {"u": str(self.uid)}
        )
        await self.conn.execute(text(DELETE))
        self.task = asyncio.ensure_future(self._commit_when_waited())

    async def _commit_when_waited(self) -> None:
        assert self.conn is not None
        try:
            await _wait_draft_lock_waiters(self.env.engine, 1)
            await self.conn.commit()
        finally:
            await self.conn.close()

    async def finish(self) -> None:
        assert self.task is not None, "удаление не начато"
        await asyncio.wait_for(self.task, timeout=30)


async def test_create_draft_waits_for_uncommitted_account_delete_401(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Б-106: удаление аккаунта автора не зафиксировано к записи черновика — запись ждёт его и
    отвечает 401 (не 500/23503); черновика нет, сообщений нет, пользователя нет."""
    anna, _, _ = await _scene(env)
    env.use(Model(env.mark("во-время-удаления")))
    before = await partner_messages(env)
    held = _OpenDelete(env, anna.id)
    _wrap_once(monkeypatch, ai_drafts, "_generate", held.start, after=True)
    resp = await asyncio.wait_for(create(env, anna), timeout=30)
    await held.finish()
    _error(resp, 401, "unauthorized")
    assert await _drafts_of(env, anna) == []
    assert await partner_messages(env) == before
    assert not await _user_exists(env, anna.id)


async def test_regenerate_waits_for_uncommitted_account_delete_401(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Б-106/Б-107 (Н-2): «другой вариант» при незафиксированном удалении аккаунта автора — 401
    (тот же код, что у создания), версия 2 не записана, сообщений нет."""
    anna, _, _ = await _scene(env)
    env.use(Model(env.mark("первый"), env.mark("второй")))
    d = ok_draft(await create(env, anna))["id"]
    before = await partner_messages(env)
    held = _OpenDelete(env, anna.id)
    _wrap_once(monkeypatch, ai_drafts, "_generate", held.start, after=True)
    resp = await asyncio.wait_for(
        env.client.post(f"{DRAFTS}/{d}/regenerate", headers=anna.headers), timeout=30
    )
    await held.finish()
    _error(resp, 401, "unauthorized")
    assert await _drafts_of(env, anna) == []  # черновик ушёл каскадом удаления
    assert await partner_messages(env) == before
    assert not await _user_exists(env, anna.id)


async def test_regenerate_after_committed_account_delete_401(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Н-2: удаление аккаунта зафиксировано, пока шла модель, — 401, как у ``POST /drafts``
    (``test_0022_r4_a8.py::test_refusals_while_model_runs_keep_their_codes[author-delete]``)."""
    anna, _, _ = await _scene(env)
    env.use(Model(env.mark("первый"), env.mark("второй")))
    d = ok_draft(await create(env, anna))["id"]

    async def gone() -> None:
        assert (await env.client.delete("/api/v1/me", headers=anna.headers)).status_code == 204

    _wrap_once(monkeypatch, ai_drafts, "_generate", gone, after=True)
    _error(await env.client.post(f"{DRAFTS}/{d}/regenerate", headers=anna.headers), 401,
           "unauthorized")  # fmt: skip
    assert await _drafts_of(env, anna) == []


@pytest.mark.parametrize("op", ["create", "replace"])
async def test_draft_write_first_then_delete_no_deadlock(env: Env, op: str) -> None:
    """Порядок АР-13/АР-38: запись черновика взяла строку автора ``FOR KEY SHARE`` и ждёт
    следующую блокировку (третья транзакция держит строку агента или черновика); удаление
    аккаунта встаёт на строке автора. Блокировка снята — запись завершается, затем удаление;
    без 40P01 и 23503, черновик уходит каскадом."""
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

    async with env.engine.connect() as holder:
        await holder.execute(text(lock_sql), params)
        try:
            t_write = asyncio.ensure_future(write())
            await _wait_draft_lock_waiters(env.engine, 1)
            t_del = asyncio.ensure_future(_try(env.sm, anna.id, DELETE))
            await _wait_draft_lock_waiters(env.engine, 2)
        finally:
            await holder.rollback()
    written, deleted = await asyncio.wait_for(asyncio.gather(t_write, t_del), timeout=30)
    assert deleted is None  # удаление прошло, не 40P01
    assert written is not None  # запись прошла до удаления (id черновика или версия 2)
    if op == "replace":
        assert written == 2
    assert not await _user_exists(env, anna.id)
    assert await _drafts_of(env, anna) == []
