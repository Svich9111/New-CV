"""0022 (A1, исправление A8-0022-1): черновик принадлежит паре, в которой создан (ТЗ §4.5 п.2 —
после выхода обмен прекращается; §6.1, §9.2 — контекст только текущей пары; DECISIONS АР-58 п.6).

- `message_drafts.couple_id` ставит только БД (триггер `message_drafts_couple`): текущая активная
  пара владельца при вставке, значение из запроса игнорируется, затем колонка не меняется;
- выход из пары (`app_leave_couple`, в том числе внутри удаления аккаунта) закрывает
  незавершённые черновики обоих участников этой пары (`rejected`), остальные не трогает; занятую
  другой транзакцией строку пропускает, не ждёт;
- черновик прежней (или распавшейся) пары — и закрытый, и пропущенный при выходе — не отдаёт
  `GET /drafts?status=draft` и `GET /drafts/{id}` (404), не правится, не перегенерируется, не
  отклоняется (404), не отправляется (409 `couple_not_active`; функция `app_send_draft` — FA003),
  ни после выхода, ни в новой паре; партнёру сообщений не появляется;
- пара распалась, пока шла модель, — черновик не сохраняется, `POST /drafts` — 409
  `couple_not_active`;
- в журналах нет текстов и id.

Модель — заглушка; данные выдуманные."""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.ai import drafts as ai_drafts
from app.core import crypto
from app.db import sqlstate, user_scope
from app.repositories import texts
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

__all__ = ["env"]

LEAVE = "/api/v1/couple/leave"


def _app_log(caplog: pytest.LogCaptureFixture) -> str:
    return "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("app"))


async def _draft_row(env: Env, draft: uuid.UUID | str) -> Any:
    async with env.engine.connect() as c:
        return (
            await c.execute(
                text("SELECT status::text AS status, couple_id, version, md5(text_enc) AS body "
                     "FROM message_drafts WHERE id = :d"), {"d": draft},
            )
        ).one()  # fmt: skip


async def _couple_of(env: Env, user: U) -> uuid.UUID | None:
    async with env.engine.connect() as c:
        value = (
            await c.execute(
                text("SELECT cm.couple_id FROM couple_members cm JOIN couples c "
                     "ON c.id = cm.couple_id AND c.status = 'active' "
                     "WHERE cm.user_id = :u AND cm.active"), {"u": user.id},
            )
        ).scalar_one_or_none()  # fmt: skip
    return None if value is None else uuid.UUID(str(value))


async def _agent(env: Env, user: U) -> uuid.UUID:
    agent = await texts.own_agent_id(env.sm, user.id)
    assert agent is not None
    return agent


async def _listed(env: Env, user: U) -> set[str]:
    resp = await env.client.get(DRAFTS, headers=user.headers, params={"status": "draft"})
    assert resp.status_code == 200, resp.text
    return {d["id"] for d in resp.json()["items"]}


async def _every_path_refused(env: Env, user: U, draft: str, model: Model) -> None:
    """Список, чтение, правка, «другой вариант», отказ — как нет такого; «Отправить» — 409
    `couple_not_active`; модель не вызвана, сообщение партнёру не создано, строка не изменена."""
    before_row, before_msgs = await _draft_row(env, draft), await partner_messages(env)
    calls = len(model.calls.get("draft", []))
    h = user.headers
    assert draft not in await _listed(env, user)
    _error(await env.client.get(f"{DRAFTS}/{draft}", headers=h), 404, "not_found")
    _error(
        await env.client.patch(f"{DRAFTS}/{draft}", headers=h,
                               json={"text": "правка", "expected_version": before_row.version}),
        404, "not_found",
    )  # fmt: skip
    _error(await env.client.post(f"{DRAFTS}/{draft}/regenerate", headers=h), 404, "not_found")
    _error(await env.client.post(f"{DRAFTS}/{draft}/reject", headers=h), 404, "not_found")
    _error(
        await env.client.post(f"{DRAFTS}/{draft}/send", headers=h,
                              json={"expected_version": before_row.version}),
        409, "couple_not_active",
    )  # fmt: skip
    # Мимо API: функция БД тоже не отправляет (FA003), слой «другого варианта» не видит.
    with pytest.raises(DBAPIError) as err:
        async with user_scope(env.sm, user.id) as s:
            await s.execute(text("SELECT app_send_draft(:d, :v)"),
                            {"d": draft, "v": before_row.version})  # fmt: skip
    assert sqlstate(err.value) == "FA003"
    got = await texts.get_draft(env.sm, env.keys, user.id, uuid.UUID(draft), current_couple=True)
    assert got is None
    assert await _draft_row(env, draft) == before_row
    assert await partner_messages(env) == before_msgs
    assert len(model.calls.get("draft", [])) == calls


async def test_previous_couple_draft_refused_on_every_path(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    """A8-0022-1: незавершённый черновик для Игоря после его выхода и в новой паре с Верой не
    отдаётся и не уходит ни одним путём — и закрытый выходом, и «пропущенный» (статус `draft`)."""
    caplog.set_level(logging.DEBUG)
    anna, igor = await _person(env, "Анна", "Игорь"), await _person(env, "Игорь", "Анна")
    await _pair(env, anna, igor)
    first = await _couple_of(env, anna)
    await talk(env, anna, env.mark("разговор"))
    model = env.use(Model(env.mark("для-Игоря"), env.mark("для-Веры")))
    d_old = ok_draft(await create(env, anna))["id"]
    assert (await _draft_row(env, d_old)).couple_id == first
    assert await _listed(env, anna) == {d_old}

    assert (await env.client.post(LEAVE, headers=igor.headers)).status_code == 204
    assert (await _draft_row(env, d_old)).status == "rejected"  # закрыт выходом, текст цел
    await _every_path_refused(env, anna, d_old, model)

    vera = await _person(env, "Вера", "Анна")
    await _pair(env, anna, vera)
    second = await _couple_of(env, anna)
    assert second is not None and second != first
    await _every_path_refused(env, anna, d_old, model)
    # Черновик, который выход пропустил (строка была занята), — тот же отказ: защищает пара
    # черновика, а не только закрытие.
    async with env.engine.begin() as c:
        await c.execute(text("UPDATE message_drafts SET status = 'draft' WHERE id = :d"),
                        {"d": d_old})  # fmt: skip
    await _every_path_refused(env, anna, d_old, model)

    # В новой паре — свой черновик: он один в списке и уходит Вере.
    d_new = ok_draft(await create(env, anna))["id"]
    assert (await _draft_row(env, d_new)).couple_id == second
    assert await _listed(env, anna) == {d_new}
    resp = await env.client.post(f"{DRAFTS}/{d_new}/send", headers=anna.headers,
                                 json={"expected_version": 1})  # fmt: skip
    assert resp.status_code == 202, resp.text
    async with env.engine.connect() as c:
        rows = (
            await c.execute(
                text("SELECT draft_id, recipient_id, couple_id FROM partner_messages "
                     "WHERE author_id = :u"), {"u": anna.id},
            )
        ).all()  # fmt: skip
    assert [(str(r.draft_id), r.recipient_id, r.couple_id) for r in rows] == [
        (d_new, vera.id, second)
    ]
    log = _app_log(caplog)
    assert all(m not in log for m in env.marks)
    assert d_old not in log and d_new not in log


async def test_leave_closes_open_drafts_of_both_members_of_that_couple_only(env: Env) -> None:
    """Выход закрывает `draft`/`approved` обоих участников распавшейся пары; отправленный,
    остановленный и черновики другой пары не меняются; в журнал аудита — только факт выхода."""
    anna, igor = await _person(env, "Анна", "Игорь"), await _person(env, "Игорь", "Анна")
    olga, petr = await _person(env, "Ольга", "Пётр"), await _person(env, "Пётр", "Ольга")
    await _pair(env, anna, igor)
    await _pair(env, olga, petr)
    couple = await _couple_of(env, anna)
    a, i, o = await _agent(env, anna), await _agent(env, igor), await _agent(env, olga)
    ids = {
        "anna": await texts.create_draft(env.sm, env.keys, anna.id, a, env.mark("a")),
        "anna_approved": await texts.create_draft(env.sm, env.keys, anna.id, a, env.mark("ap")),
        "anna_blocked": await texts.create_draft(env.sm, env.keys, anna.id, a, env.mark("bl")),
        "anna_sent": await texts.create_draft(env.sm, env.keys, anna.id, a, env.mark("s")),
        "igor": await texts.create_draft(env.sm, env.keys, igor.id, i, env.mark("i")),
        "olga": await texts.create_draft(env.sm, env.keys, olga.id, o, env.mark("o")),
    }
    async with env.engine.begin() as c:
        await c.execute(text("UPDATE message_drafts SET status = 'approved' WHERE id = :d"),
                        {"d": ids["anna_approved"]})  # fmt: skip
        await c.execute(text("UPDATE message_drafts SET status = 'blocked' WHERE id = :d"),
                        {"d": ids["anna_blocked"]})  # fmt: skip
    resp = await env.client.post(f"{DRAFTS}/{ids['anna_sent']}/send", headers=anna.headers,
                                 json={"expected_version": 1})  # fmt: skip
    assert resp.status_code == 202, resp.text

    assert (await env.client.post(LEAVE, headers=igor.headers)).status_code == 204
    got = {k: (await _draft_row(env, v)).status for k, v in ids.items()}
    assert got == {"anna": "rejected", "anna_approved": "rejected", "anna_blocked": "blocked",
                   "anna_sent": "sent", "igor": "rejected", "olga": "draft"}  # fmt: skip
    assert await _listed(env, olga) == {str(ids["olga"])}
    async with env.engine.connect() as c:
        audit = (
            await c.execute(
                text("SELECT action, object_type, object_id, actor_id FROM audit_log "
                     "WHERE object_id = :c OR action LIKE 'draft%' OR object_type = 'draft'"),
                {"c": couple},
            )
        ).all()  # fmt: skip
        dump = str(
            (await c.execute(text("SELECT array_agg(a::text) FROM audit_log a"))).scalar_one()
        )
    assert ("couple.leave", "couple", couple, igor.id) in [tuple(r) for r in audit]
    assert not [r for r in audit if r.action.startswith("draft") or r.object_type == "draft"]
    assert all(m not in dump for m in env.marks)
    assert all(str(d) not in dump for d in ids.values())


async def test_couple_id_is_set_by_database_and_immutable(env: Env) -> None:
    """Пару черновика ставит БД: подложенная в INSERT чужая пара игнорируется, UPDATE её не
    меняет (и у суперпользователя); без пары — NULL; `require_couple` — строка не пишется."""
    anna, igor = await _person(env, "Анна", "Игорь"), await _person(env, "Игорь", "Анна")
    olga, petr = await _person(env, "Ольга", "Пётр"), await _person(env, "Пётр", "Ольга")
    lone = await _person(env, "Нина", "Олег")
    await _pair(env, anna, igor)
    await _pair(env, olga, petr)
    mine, foreign = await _couple_of(env, anna), await _couple_of(env, olga)
    a = await _agent(env, anna)
    forged = uuid.uuid4()
    async with user_scope(env.sm, anna.id) as s:
        await s.execute(
            text("INSERT INTO message_drafts (id, agent_id, text_enc, couple_id) "
                 "VALUES (:i, :a, :t, :c)"),
            {"i": forged, "a": a, "t": env.keys.seal(crypto.DRAFT_TEXT, forged, "текст"),
             "c": foreign},
        )  # fmt: skip
    assert (await _draft_row(env, forged)).couple_id == mine
    async with user_scope(env.sm, anna.id) as s:
        await s.execute(text("UPDATE message_drafts SET couple_id = :c WHERE id = :d"),
                        {"c": foreign, "d": forged})  # fmt: skip
    async with env.engine.begin() as c:  # и суперпользователь не меняет (триггер)
        await c.execute(text("UPDATE message_drafts SET couple_id = NULL WHERE id = :d"),
                        {"d": forged})  # fmt: skip
    assert (await _draft_row(env, forged)).couple_id == mine
    assert await _listed(env, anna) == {str(forged)}

    # Вне пары — NULL (сообщений никакой пары в контексте не было): такой черновик не привязан к
    # другой паре и не отвергается; черновик пары, которую владелец покинул, — отвергается.
    n = await _agent(env, lone)
    orphan = await texts.create_draft(env.sm, env.keys, lone.id, n, env.mark("одна"))
    assert (await _draft_row(env, orphan)).couple_id is None
    assert await _listed(env, lone) == {str(orphan)}
    async with env.engine.connect() as c:
        before = (
            await c.execute(text("SELECT count(*) FROM message_drafts WHERE agent_id = :a"),
                            {"a": n})
        ).scalar_one()  # fmt: skip
    with pytest.raises(texts.NoActiveCouple):
        await texts.create_draft(env.sm, env.keys, lone.id, n, "x", require_couple=True)
    async with env.engine.connect() as c:
        after = (
            await c.execute(text("SELECT count(*) FROM message_drafts WHERE agent_id = :a"),
                            {"a": n})
        ).scalar_one()  # fmt: skip
    assert after == before


async def test_couple_dissolved_while_model_runs_saves_no_draft(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Проверка пары в `POST /drafts` — до модели; партнёр вышел, пока шла модель, — черновик не
    сохранён (иначе он остался бы черновиком распавшейся пары), 409 `couple_not_active`."""
    anna, igor = await _person(env, "Анна", "Игорь"), await _person(env, "Игорь", "Анна")
    await _pair(env, anna, igor)
    await talk(env, anna, env.mark("разговор"))
    env.use(Model(env.mark("черновик")))
    real = ai_drafts._generate

    async def generate_then_leave(*args: Any, **kwargs: Any) -> Any:
        out = await real(*args, **kwargs)
        async with user_scope(env.sm, igor.id) as s:
            await s.execute(text("SELECT app_leave_couple()"))
        return out

    monkeypatch.setattr(ai_drafts, "_generate", generate_then_leave)
    a = await _agent(env, anna)
    _error(await create(env, anna), 409, "couple_not_active")
    async with env.engine.connect() as c:
        n = (
            await c.execute(text("SELECT count(*) FROM message_drafts WHERE agent_id = :a"),
                            {"a": a})
        ).scalar_one()  # fmt: skip
    assert n == 0


async def test_leave_does_not_wait_for_a_locked_draft(env: Env) -> None:
    """Строка черновика занята другой транзакцией (как у идущего «Отправить»): выход не ждёт её
    (`SKIP LOCKED`, нет встречного порядка блокировок), черновик остаётся `draft`, но не
    отдаётся и не уходит — пара уже распалась."""
    anna, igor = await _person(env, "Анна", "Игорь"), await _person(env, "Игорь", "Анна")
    await _pair(env, anna, igor)
    a = await _agent(env, anna)
    held = await texts.create_draft(env.sm, env.keys, anna.id, a, env.mark("занят"))
    free = await texts.create_draft(env.sm, env.keys, anna.id, a, env.mark("свободен"))
    async with env.engine.connect() as lock:
        await lock.begin()
        await lock.execute(text("SELECT 1 FROM message_drafts WHERE id = :d FOR UPDATE"),
                           {"d": held})  # fmt: skip
        resp = await asyncio.wait_for(env.client.post(LEAVE, headers=igor.headers), timeout=10)
        assert resp.status_code == 204, resp.text
        await lock.rollback()
    assert (await _draft_row(env, held)).status == "draft"
    assert (await _draft_row(env, free)).status == "rejected"
    assert await _listed(env, anna) == set()
    _error(
        await env.client.post(f"{DRAFTS}/{held}/send", headers=anna.headers,
                              json={"expected_version": 1}),
        409, "couple_not_active",
    )  # fmt: skip
