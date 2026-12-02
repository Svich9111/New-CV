"""A8, связка 0022, раунд 4: проверка исправлений A1 после раунда 3 (коммит ``bc582b0``).

ТЗ §2 п.2 (без «Отправить» ничего не уходит), §4.5 п.2–3 (выход из пары, удаление аккаунта),
§7 (статусы черновика), §9.2 (чужое не раскрывается); контракт ``/drafts/{id}/reject``
(«Повтор для уже отклонённого — 204»); DECISIONS АР-58, АР-13.

- A8-0022-5 (новая ветка ``repo.reject``: перечитывание после ``NotEditable`` из ``_locked``):
  ветка действительно проходится при двойном нажатии; чужой и посторонний под гонкой — 404 как
  у несуществующего id; черновик, ставший ``sent``/``blocked``/``approved`` под гонкой, — 409,
  ``rejected`` — 204; черновик, ставший черновиком прежней пары между ``_locked`` и
  перечитыванием, — не 204; одновременные «Не отправлять» + «Отправить» + правка;
- A8-0022-4 (перехват 42501 в ``generate_draft``): прочие отказы во время модели дают прежние
  коды (409 ``couple_not_active``), не 401; иной ``DBAPIError`` не превращается в 401;
  «другой вариант» при удалении автора во время модели.

Модели — заглушки; данные выдуманные; тексты помечены уникальными метками."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.ai import drafts as ai_drafts
from app.repositories import drafts as repo
from app.repositories import texts
from tests.test_0022_r3_a8 import _drafts_of, _scene, _wait_draft_lock_waiters, _wrap_once
from tests.test_drafts_api import (
    DRAFTS,
    Env,
    Model,
    U,
    _error,
    _pair,
    create,
    env,
    ok_draft,
    partner_messages,
)
from tests.test_drafts_couple import LEAVE, _draft_row

__all__ = ["env"]


def _spy_locked(monkeypatch: pytest.MonkeyPatch, on_not_editable: Any = None) -> list[str]:
    """Обёртка ``repo._locked``: записывает исход каждого вызова; при ``NotEditable`` — сначала
    ``on_not_editable()`` (один раз), затем то же исключение."""
    real = repo._locked
    seen: list[str] = []

    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            row = await real(*args, **kwargs)
        except repo.NotEditable:
            seen.append("not_editable")
            if on_not_editable is not None and seen.count("not_editable") == 1:
                await on_not_editable()
            raise
        except repo.DraftNotFound:
            seen.append("not_found")
            raise
        seen.append(f"row:{row.status}")
        return row

    monkeypatch.setattr(repo, "_locked", wrapper)
    return seen


async def _reject(env: Env, user: U, d: str) -> httpx.Response:
    return await env.client.post(f"{DRAFTS}/{d}/reject", headers=user.headers)


async def _missing_404(env: Env, user: U) -> dict[str, Any]:
    resp = await _reject(env, user, str(uuid.uuid4()))
    _error(resp, 404, "not_found")
    body: dict[str, Any] = resp.json()
    return body


# =========================================================================== A8-0022-5: reject


async def test_concurrent_double_reject_goes_through_recheck_branch(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Двойное «Не отправлять»: второй запрос проходит именно новую ветку (``_locked`` отвечает
    ``NotEditable``, перечитывание видит ``rejected``) — 204, а не короткий путь ``seen``.
    Строка: ``rejected``, версия 1; сообщений нет."""
    anna, _, _ = await _scene(env)
    env.use(Model(env.mark("черновик")))
    d = ok_draft(await create(env, anna))["id"]
    before = await partner_messages(env)
    seen = _spy_locked(monkeypatch)
    async with env.engine.connect() as holder:
        await holder.execute(text("SELECT 1 FROM message_drafts WHERE id = :d FOR UPDATE"),
                             {"d": d})  # fmt: skip
        tasks = [asyncio.ensure_future(_reject(env, anna, d)) for _ in range(2)]
        try:
            await _wait_draft_lock_waiters(env.engine, 2)
        finally:
            await holder.rollback()
        got = await asyncio.wait_for(asyncio.gather(*tasks), 30)
    assert [r.status_code for r in got] == [204, 204], [r.text for r in got]
    assert sorted(seen) == ["not_editable", "row:draft"], seen
    row = await _draft_row(env, d)
    assert (row.status, row.version) == ("rejected", 1)
    assert await partner_messages(env) == before


async def test_foreign_and_outsider_reject_under_race_are_404_like_missing(env: Env) -> None:
    """Пока Анна отклоняет свой черновик (строка заблокирована), Игорь (партнёр) и Вера
    (посторонняя) жмут «Не отправлять» по его id: 404 с тем же телом, что у несуществующего id, —
    и до, и после фиксации отказа Анны (повтор после ``rejected``). Строка не меняется ими."""
    anna, igor, vera = await _scene(env)
    env.use(Model(env.mark("черновик")))
    d = ok_draft(await create(env, anna))["id"]
    who = {"igor": igor, "vera": vera}
    missing = {name: await _missing_404(env, u) for name, u in who.items()}
    async with env.engine.connect() as holder:
        await holder.execute(text("SELECT 1 FROM message_drafts WHERE id = :d FOR UPDATE"),
                             {"d": d})  # fmt: skip
        own = asyncio.ensure_future(_reject(env, anna, d))
        await _wait_draft_lock_waiters(env.engine, 1)
        alien = [asyncio.ensure_future(_reject(env, who[u], d)) for u in ("igor", "vera")]
        try:
            # чужие запросы строку не ждут: RLS её им не отдаёт
            alien_got = await asyncio.wait_for(asyncio.gather(*alien), 30)
        finally:
            await holder.rollback()
        mine = await asyncio.wait_for(own, 30)
    assert mine.status_code == 204, mine.text
    for name, resp in zip(("igor", "vera"), alien_got, strict=True):
        _error(resp, 404, "not_found")
        assert resp.json() == missing[name]
    for name in ("igor", "vera"):
        again = await _reject(env, who[name], d)
        _error(again, 404, "not_found")
        assert again.json() == missing[name]
    row = await _draft_row(env, d)
    assert (row.status, row.version) == ("rejected", 1)


@pytest.mark.parametrize(
    ("status", "code"),
    [("sent", 409), ("blocked", 409), ("approved", 409), ("rejected", 204)],
)
async def test_reject_while_status_changed_under_lock(env: Env, status: str, code: int) -> None:
    """Пока «Не отправлять» ждёт строку, держатель (вне приложения) переводит черновик в
    ``status`` и фиксирует. Перечитывание новой ветки: ``rejected`` — 204 (повтор), прочие
    конечные/одобренный — 409 ``not_editable``, а не 204; статус не меняется отказом."""
    anna, _, _ = await _scene(env)
    env.use(Model(env.mark("черновик")))
    d = ok_draft(await create(env, anna))["id"]
    async with env.engine.connect() as holder:
        await holder.execute(text("UPDATE message_drafts SET status = CAST(:s AS draft_status) "
                                  "WHERE id = :d"), {"d": d, "s": status})  # fmt: skip
        task = asyncio.ensure_future(_reject(env, anna, d))
        try:
            await _wait_draft_lock_waiters(env.engine, 1)
        finally:
            await holder.commit()
        resp = await asyncio.wait_for(task, 30)
    if code == 204:
        assert resp.status_code == 204, resp.text
    else:
        _error(resp, 409, "not_editable")
    assert (await _draft_row(env, d)).status == status


async def test_reject_recheck_after_couple_ended_is_not_204(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Самое узкое окно новой ветки: двойное «Не отправлять», и между ``NotEditable`` из
    ``_locked`` и перечитыванием Игорь выходит из пары. Перечитывание по ``_DRAFT`` черновик
    прежней пары не видит — второй запрос не 204 (409 ``not_editable``: свой черновик, чужим
    существование не раскрывается). Первый — 204; строка ``rejected``; сообщений нет."""
    anna, igor, _ = await _scene(env)
    env.use(Model(env.mark("черновик")))
    d = ok_draft(await create(env, anna))["id"]
    before = await partner_messages(env)

    async def leave() -> None:
        assert (await env.client.post(LEAVE, headers=igor.headers)).status_code == 204

    seen = _spy_locked(monkeypatch, leave)
    async with env.engine.connect() as holder:
        await holder.execute(text("SELECT 1 FROM message_drafts WHERE id = :d FOR UPDATE"),
                             {"d": d})  # fmt: skip
        tasks = [asyncio.ensure_future(_reject(env, anna, d)) for _ in range(2)]
        try:
            await _wait_draft_lock_waiters(env.engine, 2)
        finally:
            await holder.rollback()
        got = await asyncio.wait_for(asyncio.gather(*tasks), 30)
    assert sorted(seen) == ["not_editable", "row:draft"], seen
    codes = sorted(r.status_code for r in got)
    assert codes == [204, 409], [r.text for r in got]
    _error(next(r for r in got if r.status_code == 409), 409, "not_editable")
    assert (await _draft_row(env, d)).status == "rejected"
    assert await partner_messages(env) == before
    # после выхода — обычный путь: 404, как для черновика прежней пары
    _error(await _reject(env, anna, d), 404, "not_found")


@pytest.mark.parametrize("first", ["reject", "send", "patch"])
async def test_concurrent_reject_send_patch(env: Env, first: str) -> None:
    """«Не отправлять», «Отправить» и правка одновременно (``first`` встал в очередь первым):
    500 нет; сообщений не больше одного и ровно одно, если черновик ``sent``; отказ — 204 только
    если черновик ``rejected``; ни одно действие не проходит после конечного статуса."""
    anna, _, _ = await _scene(env)
    env.use(Model(env.mark("черновик")))
    d = ok_draft(await create(env, anna))["id"]
    before = await partner_messages(env)

    async def reject() -> httpx.Response:
        return await _reject(env, anna, d)

    async def send() -> httpx.Response:
        return await env.client.post(
            f"{DRAFTS}/{d}/send", headers=anna.headers, json={"expected_version": 1}
        )

    async def patch() -> httpx.Response:
        body = {"text": env.mark("правка"), "expected_version": 1}
        return await env.client.patch(f"{DRAFTS}/{d}", headers=anna.headers, json=body)

    acts: dict[str, Callable[[], Awaitable[httpx.Response]]] = {
        "reject": reject,
        "send": send,
        "patch": patch,
    }
    order = [first] + [k for k in acts if k != first]
    async with env.engine.connect() as holder:
        await holder.execute(text("SELECT 1 FROM message_drafts WHERE id = :d FOR UPDATE"),
                             {"d": d})  # fmt: skip
        tasks: dict[str, asyncio.Future[httpx.Response]] = {}
        try:
            for n, name in enumerate(order, 1):
                tasks[name] = asyncio.ensure_future(acts[name]())
                await _wait_draft_lock_waiters(env.engine, n)
        finally:
            await holder.rollback()
        got = dict(zip(tasks, await asyncio.wait_for(asyncio.gather(*tasks.values()), 30),
                       strict=True))  # fmt: skip
    codes = {k: r.status_code for k, r in got.items()}
    assert all(c < 500 for c in codes.values()), codes
    row = await _draft_row(env, d)
    sent = await partner_messages(env) - before
    assert row.status in ("rejected", "sent", "draft"), row.status
    if row.status == "sent":
        assert (codes["send"], sent) == (202, 1), codes
        _error(got["reject"], 409, "not_editable")
    else:
        assert sent == 0
        assert codes["send"] == 409, codes
    if row.status == "rejected":
        assert codes["reject"] == 204, codes
    if codes["patch"] == 200:
        assert row.version == 2 or row.status != "draft"
    else:
        assert codes["patch"] == 409, codes
    if first == "reject":
        assert (row.status, codes["reject"], codes["patch"], sent) == ("rejected", 204, 409, 0)
    if first == "send":
        assert (row.status, codes["send"], codes["reject"], codes["patch"]) == ("sent", 202, 409,
                                                                               409)  # fmt: skip
    if first == "patch":
        # правка первая — версия 2, затем отказ — 204; «Отправить» (версия 1) дожидается строки
        # уже отклонённой — 409 (FA001 ``not_editable``; ``version_conflict`` — если бы опередил)
        assert (codes["patch"], codes["send"], codes["reject"], row.status) == (200, 409, 204,
                                                                               "rejected")  # fmt: skip
        assert got["send"].json()["code"] in ("not_editable", "version_conflict")


# =========================================================================== A8-0022-4: 42501


@pytest.mark.parametrize(
    ("event", "status", "code"),
    [
        ("partner-leave", 409, "couple_not_active"),
        ("partner-delete", 409, "couple_not_active"),
        ("author-leave", 409, "couple_not_active"),
        ("author-leave-new-couple", 409, "couple_not_active"),
        ("author-delete", 401, "unauthorized"),
    ],
)
async def test_refusals_while_model_runs_keep_their_codes(
    env: Env, monkeypatch: pytest.MonkeyPatch, event: str, status: int, code: str
) -> None:
    """Перехват 42501 не подменяет прочие отказы: выход/удаление партнёра, выход автора (и новая
    пара автора) во время модели — 409 ``couple_not_active``, как до исправления; 401 — только
    удаление аккаунта самим автором. Во всех случаях черновика нет, сообщений нет."""
    anna, igor, vera = await _scene(env)
    env.use(Model(env.mark("во-время-модели")))
    before = await partner_messages(env)

    async def act() -> None:
        if event == "partner-leave":
            r = await env.client.post(LEAVE, headers=igor.headers)
        elif event == "partner-delete":
            r = await env.client.delete("/api/v1/me", headers=igor.headers)
        elif event.startswith("author-leave"):
            r = await env.client.post(LEAVE, headers=anna.headers)
        else:
            r = await env.client.delete("/api/v1/me", headers=anna.headers)
        assert r.status_code == 204, r.text
        if event == "author-leave-new-couple":
            await _pair(env, anna, vera)

    _wrap_once(monkeypatch, ai_drafts, "_generate", act, after=True)
    _error(await create(env, anna), status, code)
    assert await _drafts_of(env, anna) == []
    assert await partner_messages(env) == before


class _Orig(Exception):
    sqlstate = "23503"


async def test_other_dbapi_error_on_insert_is_not_401(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Иной ``DBAPIError`` из записи черновика (не 42501) не превращается в ``owner_gone``: из
    ``generate_draft`` уходит как есть (``raise``), а не ``DraftError``/401."""
    anna, _, _ = await _scene(env)
    env.use(Model(env.mark("ошибка-записи")))

    async def boom(*_: Any, **__: Any) -> uuid.UUID:
        raise DBAPIError("INSERT", None, _Orig("fk"))

    monkeypatch.setattr(texts, "create_draft", boom)
    assert env.rt.models is not None
    with pytest.raises(DBAPIError) as caught:
        await ai_drafts.generate_draft(env.sm, env.keys, anna.id, env.rt.models)
    assert getattr(caught.value.orig, "sqlstate", None) == "23503"
    try:
        resp = await create(env, anna)
    except DBAPIError:
        return  # исключение уходит из обработчика — не 401
    assert resp.status_code not in (401, 409), resp.text


async def test_regenerate_when_author_deletes_account_while_model_runs(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """«Другой вариант»: автор удалил аккаунт, пока шла модель. Новая версия не записана, 500
    нет, ответ — отказ (4xx); сообщений нет, строка черновика не получила версию 2."""
    anna, _, _ = await _scene(env)
    env.use(Model(env.mark("первый"), env.mark("второй")))
    d = ok_draft(await create(env, anna))["id"]
    before = await partner_messages(env)

    async def gone() -> None:
        assert (await env.client.delete("/api/v1/me", headers=anna.headers)).status_code == 204

    _wrap_once(monkeypatch, ai_drafts, "_generate", gone, after=True)
    resp = await env.client.post(f"{DRAFTS}/{d}/regenerate", headers=anna.headers)
    assert 400 <= resp.status_code < 500, resp.text
    assert resp.status_code in (401, 404, 409), resp.text
    async with env.engine.connect() as c:
        row = (
            await c.execute(text("SELECT version, status::text AS status FROM message_drafts "
                                 "WHERE id = :d"), {"d": d})
        ).one_or_none()  # fmt: skip
    assert row is None or row.version == 1
    assert await partner_messages(env) == before
    # наблюдение р.4 Н-2 закрыто (Б-107, A1): единый код «автор удалил аккаунт» — 401
    # ``unauthorized``, как у ``POST /drafts`` (A8-0022-4); прежде здесь было 409 ``not_editable``
    _error(resp, 401, "unauthorized")
