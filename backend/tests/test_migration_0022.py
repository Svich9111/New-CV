"""Миграция 0022 (A1): upgrade → downgrade → upgrade (DECISIONS АР-4, АР-56 дополнение).

- downgrade 0022 → 0021 даёт **весь** каталог схемы ровно таким, каким его строит чистая
  сборка base → 0021 (функции с телами и правами — в том числе ``pipeline_claim`` 0014,
  колонки, ограничения, индексы, политики, права таблиц и колонок); снова upgrade — голова
  точно; ``alembic check`` чист;
- данные переживают откат: реплики с входящим, повторно поставленные сообщения, аренды памяти
  остаются (теряются только новые колонки), после upgrade новые пути снова работают.

Данные выдуманные."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from tests.conftest import alembic
from tests.test_couple_functions import SM
from tests.test_crisis_blocks_a8 import _catalog, _diff

NEW = ("about_message_id", "resent_at", "app_resend_message", "memory_release",
       "resent_after_sent")  # fmt: skip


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


async def test_round_trip_keeps_rows(
    engine: AsyncEngine, app_engine: AsyncEngine, sessionmaker: SM
) -> None:
    """Строки с новыми колонками переживают откат (без значений новых колонок) и upgrade;
    значение новой колонки откат не сохраняет (описано в миграции)."""
    from tests.test_memory_worker import person

    who = await person(engine, sessionmaker, "Вика")
    mid = uuid.uuid4()
    async with engine.begin() as c:
        await c.execute(
            text("INSERT INTO conversation_messages (id, conversation_id, author, text_enc, "
                 "about_message_id) VALUES (:i, :c, 'owner', '\\x00', :m)"),
            {"i": mid, "c": who.conv, "m": uuid.uuid4()},
        )  # fmt: skip
    dump = (
        "SELECT md5(string_agg(m.id::text || m.author::text || encode(m.text_enc, 'hex'), '|' "
        "ORDER BY m.id)) FROM conversation_messages m WHERE m.conversation_id = :c"
    )
    async with engine.connect() as c:
        before = (await c.execute(text(dump), {"c": who.conv})).scalar_one()
    try:
        alembic("downgrade", "0021")
        await engine.dispose()
        await app_engine.dispose()
        async with engine.connect() as c:
            assert (await c.execute(text(dump), {"c": who.conv})).scalar_one() == before
        alembic("upgrade", "head")
        await engine.dispose()
        await app_engine.dispose()
    finally:
        alembic("upgrade", "head")
        await engine.dispose()
        await app_engine.dispose()
    async with engine.connect() as c:
        assert (await c.execute(text(dump), {"c": who.conv})).scalar_one() == before
        about = (
            await c.execute(
                text("SELECT about_message_id FROM conversation_messages WHERE id = :i"),
                {"i": mid},
            )
        ).scalar_one()
    assert about is None  # значение новой колонки откат не сохраняет (описано в миграции)
