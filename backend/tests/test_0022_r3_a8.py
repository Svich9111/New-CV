"""A8, связка 0022, раунд 3: проверка исправлений A1 после раунда 2 (коммит ``3c81c96``).

ТЗ §2 п.2 (без «Отправить» ничего не уходит), §4.5 п.2 (после выхода из пары обмен прекращается),
§4.5 п.3 (удаление аккаунта), §6.1 п.6 и §9.2 (контекст — только текущая пара), §7 (статусы
черновика); DECISIONS АР-58 п.6, АР-13, АР-4.

- A8-0022-3: смена пары в разные моменты ``POST /drafts`` — до запоминания пары (черновик честно
  новой пары), между запоминанием и сбором контекста, после сбора контекста, во время модели,
  между моделью и записью; повторная пара с тем же партнёром; удаление аккаунта партнёром и самим
  автором во время модели; «другой вариант» при смене пары; без пары модель не вызывается;
- наблюдение 1 р.2: черновик с ``couple_id`` NULL в любом статусе (``draft``, ``approved``,
  ``blocked``, ``rejected``, ``sent``) не отдаётся и не уходит ни одним путём — вне пары, в
  ожидающей паре, в активной паре; унаследованный с 0021 (заполнение при upgrade) — так же;
- наблюдение 2 р.2: политика ``drafts_update`` — повтор «Не отправлять» 204, одновременные
  «Не отправлять» (двойное нажатие), «Не отправлять» и «Отправить», «Не отправлять» после выхода;
  upgrade → downgrade → upgrade с этой политикой;
- ветка ``v_recipient IS DISTINCT FROM v_locked`` функции ``app_send_draft``.

Модели — заглушки; данные выдуманные; тексты помечены уникальными метками."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.ai import drafts as ai_drafts
from app.core.crypto import generate_key_entry, parse_keyring
from app.db import sqlstate, user_scope
from app.repositories import drafts as repo
from app.repositories import texts
from tests.test_couple_api import LINK_RE
from tests.test_couple_functions import ACCEPT, SM, _call, _token, _try, _wait_lock_waiters
from tests.test_drafts_api import (
    DRAFTS,
    Env,
    Model,
    U,
    _error,
    _pair,
    _person,
    create,
    env,
    ok_draft,
    partner_messages,
    talk,
)
from tests.test_drafts_couple import (
    LEAVE,
    _agent,
    _couple_of,
    _draft_row,
    _every_path_refused,
    _listed,
)
from tests.test_migration_0022 import _draft_rows, _move, _pair_rows

__all__ = ["env"]


async def _drafts_of(env: Env, user: U) -> list[Any]:
    async with env.engine.connect() as c:
        return list(
            (
                await c.execute(
                    text("SELECT md.id, md.couple_id, md.status::text AS status "
                         "FROM message_drafts md JOIN agents a ON a.id = md.agent_id "
                         "WHERE a.user_id = :u"),
                    {"u": user.id},
                )
            ).all()
        )  # fmt: skip


async def _scene(env: Env) -> tuple[U, U, U]:
    """Анна в паре с Игорем, разговор об Игоре; Вера — свободна."""
    anna, igor = await _person(env, "Анна", "Игорь"), await _person(env, "Игорь", "Анна")
    vera = await _person(env, "Вера", "Анна")
    await _pair(env, anna, igor)
    await talk(env, anna, env.mark("разговор-об-Игоре"))
    return anna, igor, vera


def _wrap_once(
    monkeypatch: pytest.MonkeyPatch,
    owner: Any,
    name: str,
    action: Callable[[], Awaitable[None]],
    *,
    after: bool = False,
) -> None:
    """Первый вызов ``owner.name`` выполняет ``action`` до (или после) настоящего вызова."""
    real = getattr(owner, name)
    done = False

    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        nonlocal done
        if not done and not after:
            done = True
            await action()
        out = await real(*args, **kwargs)
        if not done and after:
            done = True
            await action()
        return out

    monkeypatch.setattr(owner, name, wrapper)


# =========================================================================== A8-0022-3: моменты


@pytest.mark.parametrize(
    ("owner", "name", "after"),
    [
        (ai_drafts, "_context", False),  # пара запомнена, контекст ещё не собран
        (ai_drafts, "_context", True),  # контекст собран, модель не вызвана
        (ai_drafts, "_screen", True),  # проверка безопасности прошла, черновик не написан
        (ai_drafts, "_generate", True),  # модель ответила (раунд 2 — то же место)
        (texts, "create_draft", False),  # между моделью и записью
    ],
    ids=["before-context", "after-context", "after-screen", "after-model", "before-write"],
)
async def test_couple_replaced_at_any_moment_after_couple_remembered_is_409(
    env: Env, monkeypatch: pytest.MonkeyPatch, owner: Any, name: str, after: bool
) -> None:
    """ТЗ §4.5 п.2, §6.1 п.6: пара сменилась (Игорь вышел, Анна — в паре с Верой) в любой момент
    после того, как ``POST /drafts`` запомнил пару, — 409 `couple_not_active`, строки черновика
    нет ни в какой паре, сообщений нет; Вера ничего не видит."""
    anna, igor, vera = await _scene(env)
    env.use(Model(env.mark("для-Игоря")))

    async def replace() -> None:
        assert (await env.client.post(LEAVE, headers=igor.headers)).status_code == 204
        await _pair(env, anna, vera)

    _wrap_once(monkeypatch, owner, name, replace, after=after)
    before = await partner_messages(env)
    _error(await create(env, anna), 409, "couple_not_active")
    assert await _drafts_of(env, anna) == []
    assert await _listed(env, anna) == set()
    assert await _listed(env, vera) == set()
    assert await partner_messages(env) == before


async def test_couple_replaced_before_couple_remembered_draft_is_new_couples(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Граница: пара сменилась **до** того, как ``generate_draft`` запомнил пару (после
    предпроверки API ``has_active_couple``), — контекст собирается уже в паре с Верой, черновик —
    черновик пары с Верой (201) и уходит Вере. Это не A8-0022-3: в контексте нет прежней пары."""
    anna, igor, vera = await _scene(env)
    model = env.use(Model(env.mark("для-Веры")))

    async def replace() -> None:
        assert (await env.client.post(LEAVE, headers=igor.headers)).status_code == 204
        await _pair(env, anna, vera)

    _wrap_once(monkeypatch, texts, "current_couple_id", replace)
    d = ok_draft(await create(env, anna))["id"]
    second = await _couple_of(env, anna)
    assert (await _draft_row(env, d)).couple_id == second
    assert await _listed(env, anna) == {d}
    assert len(model.calls["draft"]) == 1
    resp = await env.client.post(
        f"{DRAFTS}/{d}/send", headers=anna.headers, json={"expected_version": 1}
    )
    assert resp.status_code == 202, resp.text
    async with env.engine.connect() as c:
        recipient = (
            await c.execute(text("SELECT recipient_id FROM partner_messages WHERE draft_id = :d"),
                            {"d": d})
        ).scalar_one()  # fmt: skip
    assert recipient == vera.id


async def test_repair_with_same_partner_while_model_runs_is_409(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Повторная пара с **тем же** партнёром, пока шла модель: Игорь вышел и сам пригласил Анну
    снова — у новой пары другой id, черновик по контексту прежней не сохраняется (409). После —
    свежий черновик в повторной паре принадлежит ей."""
    anna, igor, _ = await _scene(env)
    first = await _couple_of(env, anna)
    env.use(Model(env.mark("в-первой"), env.mark("во-второй")))

    async def repair() -> None:
        assert (await env.client.post(LEAVE, headers=igor.headers)).status_code == 204
        await _pair(env, igor, anna)

    _wrap_once(monkeypatch, ai_drafts, "_generate", repair, after=True)
    _error(await create(env, anna), 409, "couple_not_active")
    again = await _couple_of(env, anna)
    assert again is not None and again != first
    assert await _drafts_of(env, anna) == []
    d = ok_draft(await create(env, anna))["id"]
    assert (await _draft_row(env, d)).couple_id == again
    assert await _listed(env, anna) == {d}


async def test_partner_deletes_account_while_model_runs_is_409(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ТЗ §4.5 п.3: Игорь удалил аккаунт, пока шла модель, — 409 `couple_not_active`, черновика
    нет; и после новой пары с Верой черновика той генерации нет."""
    anna, igor, vera = await _scene(env)
    env.use(Model(env.mark("для-Игоря")))

    async def gone() -> None:
        assert (await env.client.delete("/api/v1/me", headers=igor.headers)).status_code == 204

    _wrap_once(monkeypatch, ai_drafts, "_generate", gone, after=True)
    _error(await create(env, anna), 409, "couple_not_active")
    assert await _drafts_of(env, anna) == []
    await _pair(env, anna, vera)
    assert await _listed(env, anna) == set()


async def test_partner_deletes_account_and_new_couple_while_model_runs_is_409(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Удаление аккаунта партнёра **и** новая пара, пока шла модель, — 409, черновика нет."""
    anna, igor, vera = await _scene(env)
    env.use(Model(env.mark("для-Игоря")))

    async def gone_and_new() -> None:
        assert (await env.client.delete("/api/v1/me", headers=igor.headers)).status_code == 204
        await _pair(env, anna, vera)

    _wrap_once(monkeypatch, ai_drafts, "_generate", gone_and_new, after=True)
    _error(await create(env, anna), 409, "couple_not_active")
    assert await _drafts_of(env, anna) == []
    assert await _listed(env, anna) == set()


async def _author_gone_scene(env: Env, monkeypatch: pytest.MonkeyPatch) -> tuple[U, U, uuid.UUID]:
    anna, igor, _ = await _scene(env)
    env.use(Model(env.mark("после-удаления")))
    agent = await _agent(env, anna)

    async def gone() -> None:
        assert (await env.client.delete("/api/v1/me", headers=anna.headers)).status_code == 204

    _wrap_once(monkeypatch, ai_drafts, "_generate", gone, after=True)
    return anna, igor, agent


async def test_author_deletes_account_while_model_runs_no_draft_written(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ТЗ §4.5 п.3: автор удалил свой аккаунт, пока шла модель, — черновик не сохраняется (ни
    строки у агента), партнёр ничего не получает. Код ответа — отдельный тест ниже (A8-0022-4)."""
    anna, igor, agent = await _author_gone_scene(env, monkeypatch)
    before = await partner_messages(env)
    try:
        resp = await create(env, anna)
        assert resp.status_code >= 400, resp.text
    except DBAPIError as exc:  # A8-0022-4: 42501 из INSERT не обработан
        assert sqlstate(exc) == "42501"
    async with env.engine.connect() as c:
        n = (
            await c.execute(text("SELECT count(*) FROM message_drafts WHERE agent_id = :a"),
                            {"a": agent})
        ).scalar_one()  # fmt: skip
    assert n == 0
    assert await partner_messages(env) == before
    assert await _listed(env, igor) == set()


@pytest.mark.xfail(
    strict=True,
    reason="A8-0022-4: автор удалил аккаунт, пока шла модель, — INSERT черновика отвергает RLS "
    "(42501), texts.create_draft его не переводит в owner_gone: необработанное исключение (500) "
    "вместо 401, как у DraftError('owner_gone') до модели",
)
async def test_author_deletes_account_while_model_runs_is_401(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    anna, _, _ = await _author_gone_scene(env, monkeypatch)
    resp = await create(env, anna)
    _error(resp, 401, "unauthorized")


async def test_regenerate_while_couple_replaced_keeps_old_text_and_refuses(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """«Другой вариант» черновика пары с Игорем: пока шла модель, пара сменилась на пару с
    Верой — новая версия не записывается (409 `not_editable`), строка черновика не меняется, в
    паре с Верой черновик не отдаётся."""
    anna, igor, vera = await _scene(env)
    env.use(Model(env.mark("первый"), env.mark("второй")))
    d = ok_draft(await create(env, anna))["id"]

    async def replace() -> None:
        assert (await env.client.post(LEAVE, headers=igor.headers)).status_code == 204
        await _pair(env, anna, vera)

    _wrap_once(monkeypatch, ai_drafts, "_generate", replace, after=True)
    resp = await env.client.post(f"{DRAFTS}/{d}/regenerate", headers=anna.headers)
    _error(resp, 409, "not_editable")
    row = await _draft_row(env, d)
    assert (row.status, row.version) == ("rejected", 1)
    await _every_path_refused(env, anna, d, Model())


async def test_no_model_call_without_couple_after_leave_or_pending(env: Env) -> None:
    """Без пары модель не вызывается ни для черновика, ни для проверки безопасности: оба бывших
    партнёра сразу после выхода; ожидающая пара; «другой вариант» черновика прежней пары."""
    anna, igor, _ = await _scene(env)
    await talk(env, igor, env.mark("разговор-игоря"))
    model = env.use(Model(env.mark("в-паре")))
    d = ok_draft(await create(env, anna))["id"]
    calls = {k: len(v) for k, v in model.calls.items()}
    assert (await env.client.post(LEAVE, headers=igor.headers)).status_code == 204
    for user in (anna, igor):
        _error(await create(env, user), 409, "couple_not_active")
    _error(await env.client.post(f"{DRAFTS}/{d}/regenerate", headers=anna.headers), 404,
           "not_found")  # fmt: skip
    assert (await env.client.post("/api/v1/couple", headers=anna.headers)).status_code == 201
    _error(await create(env, anna), 409, "couple_not_active")
    assert {k: len(v) for k, v in model.calls.items()} == calls


# =========================================================================== наблюдение 1: NULL


@pytest.mark.parametrize("status", ["draft", "approved", "blocked", "rejected", "sent"])
async def test_coupleless_draft_any_status_refused_alone_pending_and_paired(
    env: Env, status: str
) -> None:
    """Наблюдение 1 р.2 (АР-58 п.6, ТЗ §4.5 п.2): черновик с ``couple_id`` NULL в любом статусе
    не отдаётся (список, GET — 404), не правится, не перегенерируется, не отклоняется (404), не
    уходит (409 `couple_not_active`, FA003) — вне пары, в ожидающей паре и в активной паре;
    модель не вызвана, строка и сообщения не меняются."""
    nina, oleg = await _person(env, "Нина", "Олег"), await _person(env, "Олег", "Нина")
    n = await _agent(env, nina)
    orphan = await texts.create_draft(
        env.sm, env.keys, nina.id, n, env.mark(f"вне-пары-{status}"), require_couple=False
    )
    if status != "draft":
        async with env.engine.begin() as c:
            await c.execute(
                text("UPDATE message_drafts SET status = CAST(:s AS draft_status) WHERE id = :d"),
                {"s": status, "d": orphan},
            )
    assert (await _draft_row(env, orphan)).couple_id is None
    model = Model()
    await _every_path_refused(env, nina, str(orphan), model)
    resp = await env.client.post("/api/v1/couple", headers=nina.headers)
    assert resp.status_code == 201, resp.text
    await _every_path_refused(env, nina, str(orphan), model)  # ожидающая пара
    match = LINK_RE.match(resp.json()["link"])
    assert match
    resp = await env.client.post(f"/api/v1/invites/{match.group(1)}/accept", headers=oleg.headers)
    assert resp.status_code == 200, resp.text
    assert await _couple_of(env, nina) is not None
    await _every_path_refused(env, nina, str(orphan), model)
    # Слой доступа напрямую — так же.
    with pytest.raises(repo.DraftNotFound):
        await repo.get(env.sm, env.keys, nina.id, orphan)
    assert await repo.list_open(env.sm, env.keys, nina.id, limit=50) == []
    assert (await _draft_row(env, orphan)).couple_id is None


async def test_legacy_coupleless_drafts_after_upgrade_refused(
    engine: AsyncEngine, app_engine: AsyncEngine, sessionmaker: SM
) -> None:
    """Наблюдение 1 р.2, АР-4: черновики, созданные на 0021 (остановленный и отклонённый прежней
    пары, незавершённый вне пары), после upgrade — NULL и не отдаются слоем доступа и функцией
    БД ни в той же повторной паре, ни в новой; черновик текущей пары — её, отдаётся (контроль)."""
    from tests.test_memory_worker import person

    keys = parse_keyring(generate_key_entry("k1"), "k1")
    try:
        await _move(engine, app_engine, "downgrade", "0021")
        anna = await person(engine, sessionmaker, "Анна")
        igor = await person(engine, sessionmaker, "Игорь")
        async with engine.begin() as c:
            await _pair_rows(c, anna.user_id, igor.user_id, active=False)
            legacy = {
                s: await _draft_rows(c, anna.agent_id, ago="2 days 18 hours", status=s)
                for s in ("blocked", "rejected", "draft")
            }
            again = await _pair_rows(c, anna.user_id, igor.user_id, active=True)
            current = await _draft_rows(c, anna.agent_id, ago="1 hour")
        await _move(engine, app_engine, "upgrade", "head")
        async with engine.connect() as c:
            rows = {
                r.id: (r.status, r.couple_id)
                for r in await c.execute(
                    text("SELECT id, status::text AS status, couple_id FROM message_drafts "
                         "WHERE agent_id = :a"), {"a": anna.agent_id},
                )
            }  # fmt: skip
        assert rows == {
            legacy["blocked"]: ("blocked", None),
            legacy["rejected"]: ("rejected", None),
            legacy["draft"]: ("rejected", None),
            current: ("draft", again),
        }
        for d in legacy.values():
            with pytest.raises(repo.DraftNotFound):
                await repo.get(sessionmaker, keys, anna.user_id, d)
            with pytest.raises(repo.DraftNotFound):
                await repo.reject(sessionmaker, anna.user_id, d)
            with pytest.raises(repo.DraftNotFound):
                await repo.edit(sessionmaker, keys, anna.user_id, d, "x", expected_version=1)
            with pytest.raises(repo.CoupleNotActive):
                await repo.send(sessionmaker, keys, anna.user_id, d, expected_version=1)
            with pytest.raises(DBAPIError) as err:
                async with user_scope(sessionmaker, anna.user_id) as s:
                    await s.execute(text("SELECT app_send_draft(:d, 1)"), {"d": d})
            assert sqlstate(err.value) == "FA003"
            assert await texts.get_draft(sessionmaker, keys, anna.user_id, d, True) is None
        # Контроль: черновик текущей пары слоем виден (текст 0021 — не шифротекст, поэтому
        # проверяется наличие строки через отбор пары, без расшифровки).
        async with user_scope(sessionmaker, anna.user_id) as s:
            seen = (
                await s.execute(
                    text("SELECT md.id FROM message_drafts md JOIN agents a "
                         f"ON a.id = md.agent_id WHERE {texts.CURRENT_DRAFT_COUPLE}")
                )
            ).scalars().all()  # fmt: skip
        assert [uuid.UUID(str(x)) for x in seen] == [current]
    finally:
        await _move(engine, app_engine, "upgrade", "head")


# =========================================================================== наблюдение 2: reject


async def _wait_draft_lock_waiters(engine: AsyncEngine, n: int) -> None:
    """Ждёт, пока n сеансов встанут в ожидание блокировки строки (``Lock``)."""
    async with engine.connect() as conn:
        watch = await conn.execution_options(isolation_level="AUTOCOMMIT")
        for _ in range(400):
            got = (
                await watch.execute(
                    text("SELECT count(*) FROM pg_stat_activity WHERE datname = "
                         "current_database() AND wait_event_type = 'Lock'")
                )
            ).scalar_one()  # fmt: skip
            if got >= n:
                return
            await asyncio.sleep(0.025)
    raise AssertionError(f"нет {n} ожидающих блокировку")


async def test_repeat_reject_204_and_reject_after_leave_404(env: Env) -> None:
    """«Не отправлять» дважды подряд — 204 оба раза, строка та же; после выхода партнёра тот же
    отклонённый черновик — уже не этой пары: 404, строка не меняется."""
    anna, igor, _ = await _scene(env)
    env.use(Model(env.mark("черновик")))
    d = ok_draft(await create(env, anna))["id"]
    for _ in range(3):
        resp = await env.client.post(f"{DRAFTS}/{d}/reject", headers=anna.headers)
        assert resp.status_code == 204, resp.text
    before = await _draft_row(env, d)
    assert before.status == "rejected"
    assert (await env.client.post(LEAVE, headers=igor.headers)).status_code == 204
    _error(await env.client.post(f"{DRAFTS}/{d}/reject", headers=anna.headers), 404, "not_found")
    assert await _draft_row(env, d) == before


@pytest.mark.xfail(
    strict=True,
    reason="A8-0022-5: двойное нажатие «Не отправлять» — второй запрос ждёт строку (FOR UPDATE), "
    "после фиксации первого строка уже rejected и по новой политике drafts_update (0022) для "
    "FOR UPDATE не видна: _locked отвечает NotEditable — 409 not_editable вместо 204 "
    "(до 0022 повтор под блокировкой давал 204)",
)
async def test_concurrent_double_reject_both_204(env: Env) -> None:
    """Двойное нажатие «Не отправлять» (два запроса одновременно, первый ещё не зафиксирован):
    «уже отклонённый — без изменений» — оба 204 (ФТ-08, контракт `reject`: повтор — 204)."""
    anna, _, _ = await _scene(env)
    env.use(Model(env.mark("черновик")))
    d = ok_draft(await create(env, anna))["id"]
    async with env.engine.connect() as holder:
        await holder.execute(text("SELECT 1 FROM message_drafts WHERE id = :d FOR UPDATE"),
                             {"d": d})  # fmt: skip
        tasks = [
            asyncio.ensure_future(env.client.post(f"{DRAFTS}/{d}/reject", headers=anna.headers))
            for _ in range(2)
        ]
        try:
            await _wait_draft_lock_waiters(env.engine, 2)
        finally:
            await holder.rollback()
        got = await asyncio.wait_for(asyncio.gather(*tasks), 30)
    assert (await _draft_row(env, d)).status == "rejected"
    assert sorted(r.status_code for r in got) == [204, 204], [r.text for r in got]


@pytest.mark.parametrize("first", ["reject", "send"])
async def test_concurrent_reject_and_send_exactly_one_wins(env: Env, first: str) -> None:
    """«Не отправлять» и «Отправить» одновременно: ровно одно действие проходит. Победил отказ —
    сообщения нет, «Отправить» — 409 `not_editable`; победила отправка — одно сообщение,
    «Не отправлять» — 409 `not_editable`; 500 нет."""
    anna, igor, _ = await _scene(env)
    env.use(Model(env.mark("черновик")))
    d = ok_draft(await create(env, anna))["id"]
    before = await partner_messages(env)

    def reject() -> Any:
        return env.client.post(f"{DRAFTS}/{d}/reject", headers=anna.headers)

    def send() -> Any:
        return env.client.post(
            f"{DRAFTS}/{d}/send", headers=anna.headers, json={"expected_version": 1}
        )

    async with env.engine.connect() as holder:
        await holder.execute(text("SELECT 1 FROM message_drafts WHERE id = :d FOR UPDATE"),
                             {"d": d})  # fmt: skip
        order = (reject, send) if first == "reject" else (send, reject)
        t1 = asyncio.ensure_future(order[0]())
        await _wait_draft_lock_waiters(env.engine, 1)
        t2 = asyncio.ensure_future(order[1]())
        try:
            await _wait_draft_lock_waiters(env.engine, 2)
        finally:
            await holder.rollback()
        r1, r2 = await asyncio.wait_for(asyncio.gather(t1, t2), 30)
    by = dict(zip([f.__name__ for f in order], (r1, r2), strict=True))
    status = (await _draft_row(env, d)).status
    sent = await partner_messages(env) - before
    if status == "rejected":
        assert by["reject"].status_code == 204, by["reject"].text
        _error(by["send"], 409, "not_editable")
        assert sent == 0
    else:
        assert status == "sent"
        assert by["send"].status_code == 202, by["send"].text
        _error(by["reject"], 409, "not_editable")
        assert sent == 1
    assert igor  # партнёр существует; сообщение — не больше одного


async def _policy_qual(engine: AsyncEngine) -> str:
    async with engine.connect() as c:
        return str(
            (
                await c.execute(
                    text("SELECT pg_get_expr(polqual, polrelid) FROM pg_policy WHERE polname = "
                         "'drafts_update' AND polrelid = 'message_drafts'::regclass")
                )
            ).scalar_one()
        )  # fmt: skip


async def _app_reopen(sm: SM, user: uuid.UUID, draft: uuid.UUID) -> int:
    async with user_scope(sm, user) as s:
        res = await s.execute(
            text("UPDATE message_drafts SET status = 'draft' WHERE id = :d"), {"d": draft}
        )
        return int(res.rowcount)  # type: ignore[attr-defined]


async def test_drafts_update_policy_upgrade_downgrade_upgrade(
    engine: AsyncEngine, app_engine: AsyncEngine, sessionmaker: SM
) -> None:
    """АР-4: на head приложение не меняет отклонённый черновик (политика 0022); после downgrade
    на 0021 — политика 0001 (меняет, как раньше); после повторного upgrade — снова не меняет.
    Незавершённый черновик меняется на любой схеме (политика не ломает правку)."""
    from tests.test_memory_worker import person

    try:
        anna = await person(engine, sessionmaker, "Анна")
        igor = await person(engine, sessionmaker, "Игорь")
        async with engine.begin() as c:
            await _pair_rows(c, anna.user_id, igor.user_id, active=True)
            rejected = await _draft_rows(c, anna.agent_id, ago="1 hour", status="rejected")
            open_ = await _draft_rows(c, anna.agent_id, ago="1 hour")
        head = await _policy_qual(engine)
        assert "'rejected'" in head
        assert await _app_reopen(sessionmaker, anna.user_id, rejected) == 0

        await _move(engine, app_engine, "downgrade", "0021")
        assert "'rejected'" not in await _policy_qual(engine)
        assert await _app_reopen(sessionmaker, anna.user_id, rejected) == 1  # поведение 0001
        async with engine.begin() as c:
            await c.execute(text("UPDATE message_drafts SET status = 'rejected' WHERE id = :d"),
                            {"d": rejected})  # fmt: skip

        await _move(engine, app_engine, "upgrade", "head")
        assert await _policy_qual(engine) == head
        assert await _app_reopen(sessionmaker, anna.user_id, rejected) == 0
        async with user_scope(sessionmaker, anna.user_id) as s:
            res = await s.execute(
                text("UPDATE message_drafts SET version = version + 1 WHERE id = :d"),
                {"d": open_},
            )
            assert res.rowcount == 1  # type: ignore[attr-defined]
    finally:
        await _move(engine, app_engine, "upgrade", "head")


# =========================================================================== ветка v_locked


async def test_send_recipient_branch_reached_only_by_forged_couple_id(
    sessionmaker: SM, engine: AsyncEngine
) -> None:
    """Ветка ``v_recipient IS DISTINCT FROM v_locked`` (``app_send_draft``): штатно с 0022 р.2 она
    недостижима — получатель сменяется только со сменой пары (активная пара партнёра не меняет),
    а черновик в момент первой проверки уже обязан принадлежать текущей паре; пара черновика
    ставится при вставке и не меняется, вставленный после снимка черновик функции не виден.
    Достигается только подменой пары черновика суперпользователем мимо триггера
    (``session_replication_role = replica``) в транзакции, держащей строку: Вера в ожидающей паре
    жмёт «Отправить» (``v_locked`` NULL), ждёт черновик; Гость принимает приглашение; держатель
    ставит черновику новую пару и фиксирует. Первая проверка пары проходит (пара черновика =
    текущая), ``v_couple``/``v_recipient`` есть — FA003 даёт именно эта ветка; сообщения нет."""
    from tests.test_account_delete import CREATE, SEND
    from tests.test_account_delete import _person as person

    vera = await person(engine, "Вера")
    await _call(sessionmaker, vera.user_id, CREATE)
    token = _token()
    await _call(sessionmaker, vera.user_id, "SELECT app_issue_invite(:h)", h=token)
    guest = await person(engine, "Гость")
    async with engine.connect() as holder:
        await holder.execute(
            text("SELECT 1 FROM message_drafts WHERE id = :d FOR UPDATE"), {"d": vera.draft_id}
        )
        task = asyncio.ensure_future(_try(sessionmaker, vera.user_id, SEND, d=vera.draft_id))
        try:
            await _wait_lock_waiters(engine, "app_send_draft", 1)
            couple = await _try(sessionmaker, guest.user_id, ACCEPT, h=token)
            assert isinstance(couple, uuid.UUID)
            await holder.execute(text("SET LOCAL session_replication_role = replica"))
            await holder.execute(
                text("UPDATE message_drafts SET couple_id = :c WHERE id = :d"),
                {"c": couple, "d": vera.draft_id},
            )
            await holder.commit()
        finally:
            await holder.rollback()
        assert await asyncio.wait_for(task, timeout=30) == "FA003"
    async with engine.connect() as c:
        row = (
            await c.execute(
                text("SELECT couple_id, status::text AS status, (SELECT count(*) FROM "
                     "partner_messages WHERE author_id = :u) AS n FROM message_drafts "
                     "WHERE id = :d"), {"d": vera.draft_id, "u": vera.user_id},
            )
        ).one()  # fmt: skip
    assert (row.couple_id, row.status, row.n) == (couple, "draft", 0)
    # Контроль: тот же черновик без гонки (v_locked = Гость) уходит Гостю — ветка не срабатывает
    # ложно, отказ выше дала именно смена получателя во время ожидания.
    msg = await _call(sessionmaker, vera.user_id, SEND, d=vera.draft_id)
    async with engine.connect() as c:
        recipient = (
            await c.execute(text("SELECT recipient_id FROM partner_messages WHERE id = :m"),
                            {"m": msg})
        ).scalar_one()  # fmt: skip
    assert recipient == guest.user_id
