"""Миграция 0022 (A1): upgrade → downgrade → upgrade (DECISIONS АР-4, АР-56 дополнение).

- downgrade 0022 → 0021 даёт **весь** каталог схемы ровно таким, каким его строит чистая
  сборка base → 0021 (функции с телами и правами — в том числе ``pipeline_claim`` 0014,
  колонки, ограничения, индексы, политики, права таблиц и колонок); снова upgrade — голова
  точно; ``alembic check`` чист;
- данные переживают откат: реплики с входящим, повторно поставленные сообщения (статус, причина,
  счётчик попыток, оригинал), черновики с парой, аренда памяти агента остаются — теряются только
  значения новых колонок (ревью MINOR-5);
- upgrade заполняет пару черновика: отправленный — по сообщению, незавершённый текущей пары —
  её id, незавершённый прежней пары закрывается (``rejected``, A8-0022-1).

Данные выдуманные."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from tests.conftest import alembic
from tests.test_couple_functions import SM
from tests.test_crisis_blocks_a8 import _catalog, _diff

NEW = ("about_message_id", "resent_at", "resend_count", "app_resend_message", "memory_release",
       "resent_after_sent", "message_drafts_couple", "ix_message_drafts_couple_open",
       "'FA006'")  # fmt: skip


async def test_downgrade_0022_restores_fresh_0021_catalog(
    engine: AsyncEngine, app_engine: AsyncEngine
) -> None:
    async def move(*steps: str) -> dict[str, list[tuple[Any, ...]]]:
        for step in steps:
            alembic(*step.split())
        await engine.dispose()
        await app_engine.dispose()
        return await _catalog(engine)

    head = await _catalog(engine)
    try:
        down = await move("downgrade 0021")
        fresh = await move("downgrade base", "upgrade 0021")
        assert down != head  # снимок различает ревизии (самопроверка)
        assert down == fresh, _diff(down, fresh)
        flat = str(down)
        assert not any(n in flat for n in NEW), [n for n in NEW if n in flat]
        again = await move("upgrade head")
        assert again == head, _diff(again, head)
        alembic("check")
    finally:
        alembic("upgrade", "head")
        await engine.dispose()
        await app_engine.dispose()


async def _pair_rows(c: Any, a: uuid.UUID, b: uuid.UUID, *, active: bool) -> uuid.UUID:
    """Пара суперпользователем (на схеме 0021 функций 0022 нет): активная или распавшаяся."""
    couple = uuid.uuid4()
    await c.execute(
        text("INSERT INTO couples (id, status, activated_at, dissolved_at) VALUES "
             "(:i, CAST(:s AS couple_status), now() - interval '3 days', "
             "CASE WHEN :act THEN NULL ELSE now() - interval '2 days' END)"),
        {"i": couple, "s": "active" if active else "dissolved", "act": active},
    )  # fmt: skip
    for user, role in ((a, "initiator"), (b, "partner")):
        await c.execute(
            text("INSERT INTO couple_members (couple_id, user_id, role, active, joined_at, "
                 "left_at) VALUES (:c, :u, CAST(:r AS member_role), :act, "
                 "now() - interval '3 days' + CASE WHEN :act THEN interval '2 days 12 hours' "
                 "ELSE interval '0' END, "
                 "CASE WHEN :act THEN NULL ELSE now() - interval '2 days' END)"),
            {"c": couple, "u": user, "r": role, "act": active},
        )  # fmt: skip
    return couple


async def _draft_rows(c: Any, agent: uuid.UUID, *, ago: str, status: str = "draft") -> uuid.UUID:
    draft = uuid.uuid4()
    await c.execute(
        text("INSERT INTO message_drafts (id, agent_id, text_enc, status, created_at) VALUES "
             "(:i, :a, '\\x01', CAST(:s AS draft_status), now() - CAST(CAST(:ago AS text) AS interval))"),
        {"i": draft, "a": agent, "s": status, "ago": ago},
    )  # fmt: skip
    return draft


async def _move(engine: AsyncEngine, app_engine: AsyncEngine, *args: str) -> None:
    alembic(*args)
    await engine.dispose()
    await app_engine.dispose()


async def test_round_trip_keeps_rows(
    engine: AsyncEngine, app_engine: AsyncEngine, sessionmaker: SM
) -> None:
    """Строки с новыми колонками переживают откат (без значений новых колонок) и upgrade:
    реплика с входящим, повторно поставленное сообщение (``resent_at``, ``resend_count``),
    черновик с парой, аренда памяти агента (ревью MINOR-5); значения новых колонок откат не
    сохраняет (описано в миграции)."""
    from tests.test_memory_worker import person

    who = await person(engine, sessionmaker, "Вика")
    mate = await person(engine, sessionmaker, "Лев")
    mid, msg, lease = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    async with engine.begin() as c:
        await c.execute(
            text("INSERT INTO conversation_messages (id, conversation_id, author, text_enc, "
                 "about_message_id) VALUES (:i, :c, 'owner', '\\x00', :m)"),
            {"i": mid, "c": who.conv, "m": uuid.uuid4()},
        )  # fmt: skip
        couple = await _pair_rows(c, who.user_id, mate.user_id, active=True)
        draft = await _draft_rows(c, who.agent_id, ago="1 hour", status="sent")
        await c.execute(
            text("INSERT INTO partner_messages (id, couple_id, author_id, recipient_id, draft_id, "
                 "original_enc, status, withheld_reason, work_attempts, sent_at, resent_at, "
                 "resend_count) VALUES (:i, :c, :a, :r, :d, '\\x02', 'withheld', "
                 "'pipeline_error', 2, now() - interval '1 hour', now(), 2)"),
            {"i": msg, "c": couple, "a": who.user_id, "r": mate.user_id, "d": draft},
        )  # fmt: skip
        await c.execute(
            text("UPDATE agents SET memory_lease_token = :t, memory_lease_kind = 'extract', "
                 "memory_lease_at = now(), memory_lease_until = now() + interval '5 minutes', "
                 "memory_attempts = 1 WHERE id = :a"),
            {"t": lease, "a": who.agent_id},
        )  # fmt: skip
    dumps = {
        "conv": (
            "SELECT md5(string_agg(m.id::text || m.author::text || encode(m.text_enc, 'hex'), "
            "'|' ORDER BY m.id)) FROM conversation_messages m WHERE m.conversation_id = :c",
            {"c": who.conv},
        ),
        "message": (
            "SELECT status::text || withheld_reason || work_attempts::text || "
            "encode(original_enc, 'hex') || draft_id::text || sent_at::text "
            "FROM partner_messages WHERE id = :m",
            {"m": msg},
        ),
        "draft": (
            "SELECT status::text || encode(text_enc, 'hex') || version::text "
            "FROM message_drafts WHERE id = :d",
            {"d": draft},
        ),
        "lease": (
            "SELECT memory_lease_token::text || memory_lease_kind || memory_lease_until::text || "
            "memory_attempts::text FROM agents WHERE id = :a",
            {"a": who.agent_id},
        ),
    }

    async def snapshot() -> dict[str, Any]:
        async with engine.connect() as c:
            return {k: (await c.execute(text(q), p)).scalar_one() for k, (q, p) in dumps.items()}

    before = await snapshot()
    assert all(v is not None for v in before.values()), before
    try:
        await _move(engine, app_engine, "downgrade", "0021")
        assert await snapshot() == before
        await _move(engine, app_engine, "upgrade", "head")
    finally:
        await _move(engine, app_engine, "upgrade", "head")
    assert await snapshot() == before
    async with engine.connect() as c:
        about = (
            await c.execute(
                text("SELECT about_message_id FROM conversation_messages WHERE id = :i"),
                {"i": mid},
            )
        ).scalar_one()
        resent = (
            await c.execute(
                text("SELECT resent_at, resend_count FROM partner_messages WHERE id = :m"),
                {"m": msg},
            )
        ).one()
        draft_couple = (
            await c.execute(text("SELECT couple_id FROM message_drafts WHERE id = :d"),
                            {"d": draft})
        ).scalar_one()  # fmt: skip
    assert about is None  # значение новой колонки откат не сохраняет (описано в миграции)
    assert (resent.resent_at, resent.resend_count) == (None, 0)
    assert draft_couple == couple  # upgrade снова заполнил пару отправленного черновика
    async with engine.begin() as c:  # аренда — только для проверки отката: снять
        await c.execute(
            text("UPDATE agents SET memory_lease_token = NULL, memory_lease_kind = NULL, "
                 "memory_lease_at = NULL, memory_lease_until = NULL, memory_attempts = 0 "
                 "WHERE id = :a"), {"a": who.agent_id},
        )  # fmt: skip


async def test_upgrade_assigns_draft_couple_and_closes_previous_couple_drafts(
    engine: AsyncEngine, app_engine: AsyncEngine, sessionmaker: SM
) -> None:
    """A8-0022-1, заполнение при upgrade: отправленный черновик — пара его сообщения (и прежней
    пары); незавершённый, созданный после вступления в текущую пару, — её id; незавершённый,
    созданный до (прежняя пара), — ``rejected`` и без пары; черновик без пары у одинокого —
    ``rejected``; отклонённый прежней пары — без пары, статус тот же."""
    from tests.test_memory_worker import person

    try:
        await _move(engine, app_engine, "downgrade", "0021")
        anna = await person(engine, sessionmaker, "Анна")
        igor = await person(engine, sessionmaker, "Игорь")
        vera = await person(engine, sessionmaker, "Вера")
        nina = await person(engine, sessionmaker, "Нина")
        async with engine.begin() as c:
            old = await _pair_rows(c, anna.user_id, igor.user_id, active=False)
            new = await _pair_rows(c, anna.user_id, vera.user_id, active=True)
            sent_old = await _draft_rows(c, anna.agent_id, ago="2 days 18 hours", status="sent")
            await c.execute(
                text("INSERT INTO partner_messages (couple_id, author_id, recipient_id, "
                     "draft_id, original_enc, status) VALUES (:c, :a, :r, :d, '\\x02', "
                     "'processing')"),
                {"c": old, "a": anna.user_id, "r": igor.user_id, "d": sent_old},
            )  # fmt: skip
            open_old = await _draft_rows(c, anna.agent_id, ago="2 days 12 hours")
            approved_old = await _draft_rows(
                c, anna.agent_id, ago="2 days 12 hours", status="approved"
            )
            rejected_old = await _draft_rows(
                c, anna.agent_id, ago="2 days 12 hours", status="rejected"
            )
            open_new = await _draft_rows(c, anna.agent_id, ago="1 hour")
            lone = await _draft_rows(c, nina.agent_id, ago="1 hour")
        await _move(engine, app_engine, "upgrade", "head")
    finally:
        await _move(engine, app_engine, "upgrade", "head")
    async with engine.connect() as c:
        rows = {
            r.id: (r.status, r.couple_id)
            for r in await c.execute(
                text("SELECT id, status::text AS status, couple_id FROM message_drafts "
                     "WHERE agent_id IN (:a, :n)"),
                {"a": anna.agent_id, "n": nina.agent_id},
            )
        }  # fmt: skip
    assert rows == {
        sent_old: ("sent", old),
        open_old: ("rejected", None),
        approved_old: ("rejected", None),
        rejected_old: ("rejected", None),
        open_new: ("draft", new),
        lone: ("rejected", None),
    }
