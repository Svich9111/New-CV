"""A8, связка 0022, раунд 2: независимая проверка исправления A8-0022-1 (черновик принадлежит паре,
в которой создан) сверх ``test_drafts_couple.py`` (A1).

ТЗ §2 п.2 (без «Отправить» ничего не уходит), §4.5 п.2 (после выхода из пары обмен прекращается),
§6.1 п.6 и §9.2 (контекст — только текущая пара), §7 (статусы черновика); DECISIONS АР-58 п.6,
АР-13 (порядок блокировок), АР-4 (обратимость миграции).

- оба бывших партнёра: ни один путь `/drafts*` (список, чтение, правка, «другой вариант», отказ,
  «Отправить», функция БД) не отдаёт черновик распавшейся пары — ни вне пары, ни в новой паре,
  ни в **повторной паре с тем же партнёром**; удаление аккаунта партнёра — так же;
- выход из пары **во время** «Отправить»: строка черновика занята (SKIP LOCKED пропускает её) —
  после выхода функция отказывает FA003, сообщения нет; «Отправить» уже взяло блокировки — выход
  ждёт его, а ушедшее сообщение захват завершает `couple_ended` (партнёру не доставляется);
- `couple_id` нельзя подложить или сменить: ни приложением (INSERT, UPDATE, UPSERT, вместе с
  другими колонками, отключение триггера, `session_replication_role`), ни суперпользователем
  обычным INSERT;
- черновик без пары (`couple_id` NULL): API его не создаёт (нет пары, ожидающая пара); пара
  распалась **и тут же собрана новая**, пока шла модель, — дефект A8-0022-3 (строгий xfail);
- миграция: заполнение пары при upgrade, upgrade → downgrade → upgrade, на 0021 выход черновики
  не закрывает (тело 0003), после повторного upgrade — снова закрывает, триггер снова работает.

Модели — заглушки; данные выдуманные; тексты помечены уникальными метками."""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.ai import drafts as ai_drafts
from app.core import crypto
from app.db import sqlstate, user_scope
from app.repositories import texts
from tests import _pipeline_helpers as pipeline
from tests.test_couple_functions import SM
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


def _app_log(caplog: pytest.LogCaptureFixture) -> str:
    return "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("app"))


async def _messages_of(env: Env, author: U) -> list[Any]:
    async with env.engine.connect() as c:
        return list(
            (
                await c.execute(
                    text("SELECT id, draft_id, recipient_id, couple_id, status::text AS status, "
                         "withheld_reason FROM partner_messages WHERE author_id = :u"),
                    {"u": author.id},
                )
            ).all()
        )  # fmt: skip


async def _send(env: Env, user: U, draft: str, version: int = 1) -> Any:
    return await env.client.post(
        f"{DRAFTS}/{draft}/send", headers=user.headers, json={"expected_version": version}
    )


# =========================================================================== оба бывших партнёра


async def test_both_ex_partners_every_path_refused_alone_and_after_repair_with_same_partner(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    """ТЗ §4.5 п.2: у **обоих** — у Анны (осталась) и у Игоря (вышел) — незавершённые черновики
    распавшейся пары не отдаются и не уходят ни одним путём: сразу после выхода (у обоих нет пары)
    и после **повторной пары с тем же партнёром** (новая пара — другой id, черновик прежней пары
    к ней не относится). Свежий черновик Игоря в повторной паре уходит Анне."""
    caplog.set_level(logging.DEBUG)
    anna, igor = await _person(env, "Анна", "Игорь"), await _person(env, "Игорь", "Анна")
    await _pair(env, anna, igor)
    first = await _couple_of(env, anna)
    await talk(env, anna, env.mark("разговор-анна"))
    await talk(env, igor, env.mark("разговор-игорь"))
    model = env.use(Model(env.mark("анна-1"), env.mark("игорь-1"), env.mark("игорь-2")))
    d_anna = ok_draft(await create(env, anna))["id"]
    d_igor = ok_draft(await create(env, igor))["id"]
    assert {(await _draft_row(env, d)).couple_id for d in (d_anna, d_igor)} == {first}

    assert (await env.client.post(LEAVE, headers=igor.headers)).status_code == 204
    for user, draft in ((anna, d_anna), (igor, d_igor)):
        assert (await _draft_row(env, draft)).status == "rejected"
        await _every_path_refused(env, user, draft, model)

    await _pair(env, igor, anna)  # та же пара людей, приглашает теперь Игорь
    again = await _couple_of(env, anna)
    assert again is not None and again != first and await _couple_of(env, igor) == again
    for user, draft in ((anna, d_anna), (igor, d_igor)):
        await _every_path_refused(env, user, draft, model)
    # Пропущенный выходом (остался `draft`) — тот же отказ и в повторной паре.
    async with env.engine.begin() as c:
        await c.execute(text("UPDATE message_drafts SET status = 'draft' WHERE id IN (:a, :i)"),
                        {"a": d_anna, "i": d_igor})  # fmt: skip
    for user, draft in ((anna, d_anna), (igor, d_igor)):
        await _every_path_refused(env, user, draft, model)

    d_new = ok_draft(await create(env, igor))["id"]
    assert (await _draft_row(env, d_new)).couple_id == again
    assert await _listed(env, igor) == {d_new}
    assert await _listed(env, anna) == set()
    resp = await _send(env, igor, d_new)
    assert resp.status_code == 202, resp.text
    assert [(str(m.draft_id), m.recipient_id, m.couple_id) for m in await _messages_of(env, igor)
            ] == [(d_new, anna.id, again)]  # fmt: skip
    assert await _messages_of(env, anna) == []
    log = _app_log(caplog)
    assert all(m not in log for m in env.marks)
    assert all(d not in log for d in (d_anna, d_igor, d_new))


async def test_partner_account_deleted_drafts_refused_then_new_couple(env: Env) -> None:
    """ТЗ §4.5 п.3, §4.5 п.2: Игорь удалил аккаунт (выход из пары внутри удаления) — незавершённый
    черновик Анны для Игоря закрыт и не отдаётся ни одним путём, ни вне пары, ни в новой паре с
    Верой; сообщений нет."""
    anna, igor = await _person(env, "Анна", "Игорь"), await _person(env, "Игорь", "Анна")
    await _pair(env, anna, igor)
    await talk(env, anna, env.mark("разговор"))
    model = env.use(Model(env.mark("для-Игоря")))
    d_old = ok_draft(await create(env, anna))["id"]
    assert (await env.client.delete("/api/v1/me", headers=igor.headers)).status_code == 204
    assert (await _draft_row(env, d_old)).status == "rejected"
    await _every_path_refused(env, anna, d_old, model)
    vera = await _person(env, "Вера", "Анна")
    await _pair(env, anna, vera)
    await _every_path_refused(env, anna, d_old, model)
    assert await _messages_of(env, anna) == []


# =========================================================================== выход во время отправки


async def test_leave_while_send_holds_draft_row_then_function_refuses(env: Env) -> None:
    """АР-13, SKIP LOCKED: транзакция «Отправить» уже заняла строку черновика (как правка или
    предпроверка), в этот момент Игорь выходит — выход не ждёт и пропускает черновик (статус
    `draft`). Затем в **той же** транзакции `app_send_draft` — FA003: пропущенный черновик не
    уходит, сообщения нет; после — ни один путь его не отдаёт."""
    anna, igor = await _person(env, "Анна", "Игорь"), await _person(env, "Игорь", "Анна")
    await _pair(env, anna, igor)
    a = await _agent(env, anna)
    held = await texts.create_draft(env.sm, env.keys, anna.id, a, env.mark("в-отправке"))
    with pytest.raises(DBAPIError) as err:
        async with user_scope(env.sm, anna.id) as s:
            got = (
                await s.execute(text("SELECT id FROM message_drafts WHERE id = :d FOR UPDATE"),
                                {"d": held})
            ).scalar_one()  # fmt: skip
            assert got == held
            left = await asyncio.wait_for(env.client.post(LEAVE, headers=igor.headers), 10)
            assert left.status_code == 204, left.text
            await s.execute(text("SELECT app_send_draft(:d, 1)"), {"d": held})
    assert sqlstate(err.value) == "FA003"
    row = await _draft_row(env, held)
    assert row.status == "draft"  # выход пропустил занятую строку
    assert await _messages_of(env, anna) == []
    await _every_path_refused(env, anna, str(held), Model())
    vera = await _person(env, "Вера", "Анна")
    await _pair(env, anna, vera)
    await _every_path_refused(env, anna, str(held), Model())
    assert await _messages_of(env, anna) == []


async def test_send_holding_locks_makes_leave_wait_and_message_never_delivered(env: Env) -> None:
    """Обратный порядок: `app_send_draft` уже прошла (держит блокировки пользователей, транзакция
    не завершена) — выход партнёра **ждёт** (нет обгона между перепроверкой пары и вставкой
    сообщения). После фиксации: сообщение есть (отправлено до выхода), выход проходит, захват
    конвейера завершает сообщение `couple_ended` — партнёру ничего не доставлено."""
    anna, igor = await _person(env, "Анна", "Игорь"), await _person(env, "Игорь", "Анна")
    await _pair(env, anna, igor)
    a = await _agent(env, anna)
    draft = await texts.create_draft(env.sm, env.keys, anna.id, a, env.mark("до-выхода"))
    async with user_scope(env.sm, anna.id) as s:
        msg = (await s.execute(text("SELECT app_send_draft(:d, 1)"), {"d": draft})).scalar_one()
        leave = asyncio.ensure_future(env.client.post(LEAVE, headers=igor.headers))
        done, _ = await asyncio.wait({leave}, timeout=1.5)
        assert not done, "выход не ждёт идущую отправку"
    left = await asyncio.wait_for(leave, 10)
    assert left.status_code == 204, left.text
    [m] = await _messages_of(env, anna)
    assert (str(m.id), m.status) == (str(msg), "processing")
    assert (await _draft_row(env, draft)).status == "sent"
    assert await pipeline.claim(env.engine, uuid.UUID(str(msg))) is None
    [m] = await _messages_of(env, anna)
    assert (m.status, m.withheld_reason) == ("withheld", "couple_ended")


# =========================================================================== couple_id не подделать


async def test_couple_id_cannot_be_forged_by_app_or_superuser_insert(env: Env) -> None:
    """АР-58 п.6: пару черновика ставит только БД. Приложение (`feelings_app`) не подложит чужую
    пару ни UPDATE вместе с другими колонками, ни UPSERT (`ON CONFLICT DO UPDATE`), не отключит
    триггер и не включит `session_replication_role = replica` (42501). Суперпользователь
    обычным INSERT тоже не ставит своё значение (триггер)."""
    anna, igor = await _person(env, "Анна", "Игорь"), await _person(env, "Игорь", "Анна")
    olga, petr = await _person(env, "Ольга", "Пётр"), await _person(env, "Пётр", "Ольга")
    await _pair(env, anna, igor)
    await _pair(env, olga, petr)
    mine, foreign = await _couple_of(env, anna), await _couple_of(env, olga)
    a, o = await _agent(env, anna), await _agent(env, olga)
    d = await texts.create_draft(env.sm, env.keys, anna.id, a, env.mark("мой"))
    assert (await _draft_row(env, d)).couple_id == mine

    async with user_scope(env.sm, anna.id) as s:
        await s.execute(
            text("UPDATE message_drafts SET couple_id = :c, status = 'draft', updated_at = now() "
                 "WHERE id = :d"), {"c": foreign, "d": d},
        )  # fmt: skip
        await s.execute(
            text("INSERT INTO message_drafts (id, agent_id, text_enc, couple_id) "
                 "VALUES (:d, :a, :t, :c) ON CONFLICT (id) DO UPDATE SET couple_id = :c"),
            {"d": d, "a": a, "t": b"\x00", "c": foreign},
        )  # fmt: skip
    assert (await _draft_row(env, d)).couple_id == mine
    for sql in (
        "ALTER TABLE message_drafts DISABLE TRIGGER message_drafts_couple",
        "DROP TRIGGER message_drafts_couple ON message_drafts",
        "SET session_replication_role = replica",
        "CREATE OR REPLACE FUNCTION message_drafts_couple() RETURNS trigger LANGUAGE plpgsql "
        "AS $$ BEGIN RETURN NEW; END $$",
    ):
        with pytest.raises(DBAPIError) as err:
            async with user_scope(env.sm, anna.id) as s:
                await s.execute(text(sql))
        assert sqlstate(err.value) == "42501", sql
    async with env.engine.connect() as c:
        enabled = (
            await c.execute(text("SELECT tgenabled::text FROM pg_trigger WHERE tgname = "
                                 "'message_drafts_couple'"))
        ).scalar_one()  # fmt: skip
    assert enabled == "O"

    # Суперпользователь обычным INSERT: значение из запроса тоже игнорируется.
    forged = uuid.uuid4()
    async with env.engine.begin() as c:
        await c.execute(
            text("INSERT INTO message_drafts (id, agent_id, text_enc, couple_id) "
                 "VALUES (:i, :a, :t, :c)"),
            {"i": forged, "a": o, "t": env.keys.seal(crypto.DRAFT_TEXT, forged, "x"), "c": mine},
        )  # fmt: skip
    assert (await _draft_row(env, forged)).couple_id == foreign
    assert str(forged) not in await _listed(env, anna)
    assert await _listed(env, anna) == {str(d)}


# =========================================================================== черновик без пары


async def test_api_never_creates_coupleless_draft(env: Env) -> None:
    """АР-58 п.6: `POST /drafts` без пары и в ожидающей паре (приглашение не принято) — 409
    `couple_not_active` до модели; строки черновика нет. Черновик с `couple_id` NULL через API не
    возникает."""
    lone = await _person(env, "Нина", "Олег")
    await talk(env, lone, env.mark("одна"))
    model = env.use(Model(env.mark("не-должно")))
    _error(await create(env, lone), 409, "couple_not_active")
    resp = await env.client.post("/api/v1/couple", headers=lone.headers)
    assert resp.status_code == 201, resp.text
    _error(await create(env, lone), 409, "couple_not_active")
    n = await _agent(env, lone)
    async with env.engine.connect() as c:
        count = (
            await c.execute(text("SELECT count(*) FROM message_drafts WHERE agent_id = :a"),
                            {"a": n})
        ).scalar_one()  # fmt: skip
    assert count == 0
    assert model.calls.get("draft", []) == []


@pytest.mark.xfail(
    strict=True,
    reason="A8-0022-3: пара распалась и собрана новая, пока шла модель, — черновик по контексту "
    "прежней пары привязывается к новой (триггер берёт текущую пару на момент вставки) и "
    "отдаётся/отправляется новому партнёру (ТЗ §4.5 п.2, §6.1)",
)
async def test_couple_replaced_while_model_runs_draft_not_bound_to_new_couple(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ТЗ §4.5 п.2, §6.1 п.6: контекст черновика собран в паре с Игорем (его сообщения, разговор
    о нём). Пока шла модель, Игорь вышел, а Анна собрала пару с Верой. Черновик не должен
    оказаться черновиком пары с Верой: ожидается 409 `couple_not_active` (как при простом распаде)
    и ни одного черновика в списке."""
    anna, igor = await _person(env, "Анна", "Игорь"), await _person(env, "Игорь", "Анна")
    vera = await _person(env, "Вера", "Анна")
    await _pair(env, anna, igor)
    await talk(env, anna, env.mark("разговор-об-Игоре"))
    env.use(Model(env.mark("для-Игоря")))
    real = ai_drafts._generate

    async def generate_then_replace(*args: Any, **kwargs: Any) -> Any:
        out = await real(*args, **kwargs)
        assert (await env.client.post(LEAVE, headers=igor.headers)).status_code == 204
        await _pair(env, anna, vera)
        return out

    monkeypatch.setattr(ai_drafts, "_generate", generate_then_replace)
    resp = await create(env, anna)
    listed = await _listed(env, anna)
    assert resp.status_code == 409 and resp.json()["code"] == "couple_not_active", resp.text
    assert listed == set()


async def test_coupleless_draft_is_not_bound_to_other_couple_observation(env: Env) -> None:
    """АР-58 п.6 (наблюдение, не дефект): черновик вне всякой пары (только мимо API —
    `texts.create_draft` без пары) после новой пары отдаётся и уходит новому партнёру — A1 его
    намеренно не отвергает (в контексте не было сообщений никакой пары). Пара, в которой
    отправлено, — текущая; прежний партнёр его не получает."""
    nina, oleg = await _person(env, "Нина", "Олег"), await _person(env, "Олег", "Нина")
    n = await _agent(env, nina)
    orphan = await texts.create_draft(env.sm, env.keys, nina.id, n, env.mark("вне-пары"))
    assert (await _draft_row(env, orphan)).couple_id is None
    await _pair(env, nina, oleg)
    assert await _listed(env, nina) == {str(orphan)}
    resp = await _send(env, nina, str(orphan))
    assert resp.status_code == 202, resp.text
    [m] = await _messages_of(env, nina)
    assert (m.recipient_id, m.couple_id) == (oleg.id, await _couple_of(env, nina))
    assert (await _draft_row(env, orphan)).couple_id is None  # колонка неизменна и после send


# =========================================================================== миграция


async def _leave_as(sm: SM, user: uuid.UUID) -> None:
    async with user_scope(sm, user) as s:
        await s.execute(text("SELECT app_leave_couple()"))


async def _status(engine: AsyncEngine, *ids: uuid.UUID) -> dict[uuid.UUID, str]:
    async with engine.connect() as c:
        rows = await c.execute(
            text("SELECT id, status::text AS status FROM message_drafts WHERE id = ANY(:i)"),
            {"i": list(ids)},
        )
        return {r.id: r.status for r in rows}


async def test_upgrade_downgrade_upgrade_backfill_and_leave_behaviour(
    engine: AsyncEngine, app_engine: AsyncEngine, sessionmaker: SM
) -> None:
    """АР-4, АР-58 п.6, свежая база: на 0021 выход черновики не закрывает (тело 0003); upgrade
    закрывает незавершённый черновик распавшейся пары и черновик прежней пары с **тем же**
    партнёром (повторная пара), черновик текущей пары получает её id, остановленный прежней пары —
    без пары, статус тот же; downgrade не возвращает статусы (описано) и снова не закрывает при
    выходе; второй upgrade заполняет новое, триггер и закрытие при выходе снова работают."""
    from tests.test_memory_worker import person

    try:
        await _move(engine, app_engine, "downgrade", "0021")
        anna = await person(engine, sessionmaker, "Анна")
        igor = await person(engine, sessionmaker, "Игорь")
        kira = await person(engine, sessionmaker, "Кира")
        lev = await person(engine, sessionmaker, "Лев")
        async with engine.begin() as c:
            await _pair_rows(c, anna.user_id, igor.user_id, active=False)  # прежняя пара
            again = await _pair_rows(c, anna.user_id, igor.user_id, active=True)  # та же пара
            open_old = await _draft_rows(c, anna.agent_id, ago="2 days 18 hours")
            blocked_old = await _draft_rows(
                c, anna.agent_id, ago="2 days 18 hours", status="blocked"
            )
            igor_old = await _draft_rows(c, igor.agent_id, ago="2 days 18 hours")
            open_again = await _draft_rows(c, anna.agent_id, ago="1 hour")
            kl = await _pair_rows(c, kira.user_id, lev.user_id, active=True)
            k1 = await _draft_rows(c, kira.agent_id, ago="1 hour")
        # 0021: выход Льва черновик Киры не закрывает (поведение до 0022).
        await _leave_as(sessionmaker, lev.user_id)
        assert (await _status(engine, k1))[k1] == "draft"

        await _move(engine, app_engine, "upgrade", "head")
        async with engine.connect() as c:
            rows = {
                r.id: (r.status, r.couple_id)
                for r in await c.execute(
                    text("SELECT id, status::text AS status, couple_id FROM message_drafts "
                         "WHERE id = ANY(:i)"),
                    {"i": [open_old, blocked_old, igor_old, open_again, k1]},
                )
            }  # fmt: skip
        assert rows == {
            open_old: ("rejected", None),
            blocked_old: ("blocked", None),
            igor_old: ("rejected", None),
            open_again: ("draft", again),
            k1: ("rejected", None),  # пара распалась на 0021 — закрыт заполнением
        }

        await _move(engine, app_engine, "downgrade", "0021")
        assert (await _status(engine, open_old, k1)) == {open_old: "rejected", k1: "rejected"}
        async with engine.begin() as c:
            k2 = await _draft_rows(c, kira.agent_id, ago="1 day")
            kl2 = await _pair_rows(c, kira.user_id, lev.user_id, active=True)
            k3 = await _draft_rows(c, kira.agent_id, ago="1 minute")
        await _move(engine, app_engine, "upgrade", "head")
        async with engine.connect() as c:
            got = {
                r.id: (r.status, r.couple_id)
                for r in await c.execute(
                    text("SELECT id, status::text AS status, couple_id FROM message_drafts "
                         "WHERE id = ANY(:i)"), {"i": [open_again, k2, k3]},
                )
            }  # fmt: skip
        assert got == {open_again: ("draft", again), k2: ("rejected", None), k3: ("draft", kl2)}
        # Триггер и закрытие при выходе — снова в силе.
        async with user_scope(sessionmaker, anna.user_id) as s:
            new = uuid.uuid4()
            await s.execute(
                text("INSERT INTO message_drafts (id, agent_id, text_enc, couple_id) "
                     "VALUES (:i, :a, '\\x01', :c)"), {"i": new, "a": anna.agent_id, "c": kl},
            )  # fmt: skip
        async with engine.connect() as c:
            assert (
                await c.execute(text("SELECT couple_id FROM message_drafts WHERE id = :i"),
                                {"i": new})
            ).scalar_one() == again  # fmt: skip
        await _leave_as(sessionmaker, igor.user_id)
        assert await _status(engine, open_again, new) == {open_again: "rejected", new: "rejected"}
        await _leave_as(sessionmaker, lev.user_id)
        assert (await _status(engine, k3))[k3] == "rejected"
    finally:
        await _move(engine, app_engine, "upgrade", "head")
