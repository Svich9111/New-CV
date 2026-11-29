"""Карточка 3.4, предложение A1 № 3 (MINOR-5): `GET /drafts?status=draft` — свои незавершённые
черновики (DECISIONS АР-56 дополнение; BACKLOG Б-79; ТЗ §2 п.2, §4.3, §6.2 п.1).

- только свои (RLS + отбор по владельцу): партнёр и посторонняя чужих не видят;
- только `draft` (отправленные, отклонённые, остановленные — нет), последние изменённые первыми,
  `limit`; ответ — схема `Draft`, `no-store`;
- нерасшифрованный не показывается (как `GET /drafts/{id}` — 404, Б-79), в журнал — код
  причины без текста;
- `status` обязателен и только `draft`; `limit` 1–50 — иначе 422; без сессии — 401;
- ничего не отправляет и не меняет.

Данные выдуманные."""

from __future__ import annotations

import logging
import uuid
from typing import Any

import pytest
from sqlalchemy import text

from app.repositories import texts
from tests.contract import assert_matches
from tests.test_couple_messages_api import Env, U, _error, _pair, _person, env, send

__all__ = ["env"]

URL = "/api/v1/drafts"


def _app_log(caplog: pytest.LogCaptureFixture) -> str:
    """Журнал приложения (``app.*``); запросы тестового клиента httpx с путями — не он."""
    return "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("app"))


async def drafts(env: Env, user: U, **params: Any) -> list[dict[str, Any]]:
    resp = await env.client.get(URL, headers=user.headers, params={"status": "draft", **params})
    assert resp.status_code == 200, resp.text
    assert resp.headers["cache-control"] == "no-store"
    body = resp.json()
    assert set(body) == {"items"}
    for item in body["items"]:
        assert_matches(item, "Draft")
    items: list[dict[str, Any]] = body["items"]
    return items


async def _draft(env: Env, user: U, body: str, reply_to: uuid.UUID | None = None) -> uuid.UUID:
    assert user.agent_id is not None
    return await texts.create_draft(env.sm, env.keys, user.id, user.agent_id, body, reply_to)


async def test_only_own_open_drafts_newest_first(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    anna, igor = await _person(env, "Анна", "Игорь"), await _person(env, "Игорь", "Анна")
    olga = await _person(env, "Ольга", "Пётр")
    await _pair(env, anna, igor)
    incoming = await send(env, igor, env.mark("in"))
    old, new = env.mark("old"), env.mark("new")
    d_old = await _draft(env, anna, old)
    d_new = await _draft(env, anna, new, reply_to=incoming)
    rejected = await _draft(env, anna, env.mark("rejected"))
    assert (
        await env.client.post(f"{URL}/{rejected}/reject", headers=anna.headers)
    ).status_code == 204
    await send(env, anna, env.mark("sent"))  # отправленный черновик (`sent`)
    blocked = await _draft(env, anna, env.mark("blocked"))
    async with env.engine.begin() as c:
        await c.execute(text("UPDATE message_drafts SET status = 'blocked' WHERE id = :d"),
                        {"d": blocked})  # fmt: skip
    await _draft(env, igor, env.mark("igor"))
    got = await drafts(env, anna)
    assert [(i["id"], i["text"], i["status"], i["version"]) for i in got] == [
        (str(d_new), new, "draft", 1),
        (str(d_old), old, "draft", 1),
    ]
    assert got[0]["reply_to_id"] == str(incoming) and got[1]["reply_to_id"] is None
    # Правка поднимает черновик наверх.
    resp = await env.client.patch(f"{URL}/{d_old}", headers=anna.headers,
                                  json={"text": old + " правка", "expected_version": 1})  # fmt: skip
    assert resp.status_code == 200, resp.text
    assert [i["id"] for i in await drafts(env, anna)] == [str(d_old), str(d_new)]
    assert [i["id"] for i in await drafts(env, anna, limit=1)] == [str(d_old)]
    # Партнёр видит только свой, посторонняя — ничего.
    assert [i["text"] for i in await drafts(env, igor)] == [env.marks[-1]]
    assert await drafts(env, olga) == []
    for label in env.marks:
        assert label not in _app_log(caplog)


async def test_undecryptable_is_hidden_like_get_by_id(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    """Б-79: нерасшифрованный — не в списке (как 404 у `GET /drafts/{id}`), в журнале — код."""
    caplog.set_level(logging.DEBUG)
    anna = await _person(env, "Анна", "Игорь")
    await _pair(env, anna, await _person(env, "Игорь", "Анна"))  # черновик — только в паре (0022)
    ok = await _draft(env, anna, env.mark("ok"))
    bad = await _draft(env, anna, env.mark("bad"))
    async with env.engine.begin() as c:
        await c.execute(text("UPDATE message_drafts SET text_enc = '\\x00ff' WHERE id = :d"),
                        {"d": bad})  # fmt: skip
    assert [i["id"] for i in await drafts(env, anna)] == [str(ok)]
    _error(await env.client.get(f"{URL}/{bad}", headers=anna.headers), 404, "not_found")
    assert "draft unavailable: reason=" in _app_log(caplog)
    assert env.marks[-1] not in _app_log(caplog)


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"status": "sent"},
        {"status": "rejected"},
        {"status": "draft", "limit": 0},
        {"status": "draft", "limit": 51},
        {"status": "draft", "limit": "x"},
    ],
)
async def test_bad_query_is_422(env: Env, params: dict[str, Any]) -> None:
    anna = await _person(env, "Анна", "Игорь")
    _error(await env.client.get(URL, headers=anna.headers, params=params), 422, "validation_error")


async def test_requires_session(env: Env) -> None:
    resp = await env.client.get(URL, params={"status": "draft"})
    assert resp.status_code == 401


async def test_listing_changes_nothing(env: Env) -> None:
    """Список не меняет черновиков и ничего не создаёт в сообщениях пары (ФТ-08)."""
    anna, igor = await _person(env, "Анна", "Игорь"), await _person(env, "Игорь", "Анна")
    await _pair(env, anna, igor)
    await _draft(env, anna, env.mark("x"))
    sql = (
        "SELECT md5(string_agg(md.id::text || md.status::text || md.version || "
        "encode(md.text_enc, 'hex'), '|' ORDER BY md.id)) FROM message_drafts md "
        "JOIN agents a ON a.id = md.agent_id WHERE a.user_id = :u"
    )
    async with env.engine.connect() as c:
        before = (await c.execute(text(sql), {"u": anna.id})).scalar_one()
    await drafts(env, anna)
    async with env.engine.connect() as c:
        assert (await c.execute(text(sql), {"u": anna.id})).scalar_one() == before
        n = (await c.execute(text("SELECT count(*) FROM partner_messages WHERE author_id = :u"),
                             {"u": anna.id})).scalar_one()  # fmt: skip
    assert n == 0
