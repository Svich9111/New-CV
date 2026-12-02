"""Б-110 (решение оператора к АР-60): пользователь видит, что список служб помощи не проверен.

Признак ``verified_by_operator`` и пометка ``unverified_note`` — во всех местах выдачи списка:
``GET /help``, событие ``crisis`` чата (живой ответ и повтор с ключом, АР-51); ``DraftCrisis`` —
в ``tests/test_help_unverified_note_drafts.py``. Текст пометки — из ``help_contacts.json``
(поле ``unverified_note``), не из кода; внутренняя пометка ``note`` клиенту не отдаётся; у
проверенного списка пометки нет. Кризисный протокол не ослаблен: 112 в списке, контакты те же.
Журнал — без текста пометки и без текстов переписки."""

from __future__ import annotations

import json
import logging
import uuid
from typing import Any

import httpx
import pytest

from app import help as help_mod
from app.config import ConfigError
from app.help import (
    HELP_CONTACTS,
    HELP_CONTACTS_PATH,
    UNVERIFIED_NOTE_MAX,
    help_contacts,
    help_status,
    parse_help_contacts,
)
from app.main import app
from tests.contract import SPEC, assert_matches
from tests.test_chat_api import Env, _person, history, mark, stub
from tests.test_chat_idempotency import env, send  # noqa: F401 — фикстура `env`

RAW = json.loads(HELP_CONTACTS_PATH.read_text(encoding="utf-8"))
NOTE = RAW["unverified_note"]
INTERNAL_NOTE = RAW["note"]

VERIFIED_JSON = json.dumps(
    {
        "verified_by_operator": True,
        "unverified_note": "Этого текста у проверенного списка быть не должно.",
        "contacts": [
            {
                "name": "Экстренные службы",
                "phone": "112",
                "description": "d",
                "round_the_clock": True,
            },
            {"name": "Линия Б-110", "phone": "8-800-000-00-00", "description": "d"},
        ],
    },
    ensure_ascii=False,
)


async def _get_help(headers: dict[str, str] | None = None) -> httpx.Response:
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.get("/api/v1/help", headers=headers or {})


# --------------------------------------------------------------------------- файл и разбор


def test_file_has_user_note_separate_from_internal_note() -> None:
    """Текст для пользователя — отдельное поле файла: короткий, спокойный, с 112 (§9.3, принцип
    7), без внутренних пометок оператора (АР-номеров, «оператор», «продуктив»)."""
    assert RAW["verified_by_operator"] is False
    assert (
        NOTE
        == "Этот список ещё не проверен. Если вам или кому-то рядом угрожает опасность, звоните 112."
    )
    assert NOTE != INTERNAL_NOTE and len(NOTE) <= UNVERIFIED_NOTE_MAX
    for internal in ("АР-", "§", "оператор", "продуктив", "Б-1"):
        assert internal not in NOTE
    assert HELP_CONTACTS.unverified_note == NOTE
    assert help_status() == {"verified_by_operator": False, "unverified_note": NOTE}
    assert [c["phone"] for c in help_contacts()] == ["112"]  # 112 не убран


def test_parse_requires_user_note_for_unverified_list() -> None:
    contact = '[{"name": "n", "phone": "112", "description": "d"}]'
    for bad in (
        f'{{"verified_by_operator": false, "contacts": {contact}}}',
        f'{{"verified_by_operator": false, "unverified_note": "  ", "contacts": {contact}}}',
        f'{{"verified_by_operator": false, "unverified_note": 1, "contacts": {contact}}}',
        f'{{"contacts": {contact}}}',  # нет признака — не проверен
        '{"verified_by_operator": false, "unverified_note": "'
        + "я" * (UNVERIFIED_NOTE_MAX + 1)
        + f'", "contacts": {contact}}}',
    ):
        with pytest.raises(ConfigError):
            parse_help_contacts(bad)
    ok = parse_help_contacts(
        f'{{"verified_by_operator": false, "unverified_note": " Уточняется. ", "contacts": {contact}}}'
    )
    assert ok.unverified_note == "Уточняется."
    verified = parse_help_contacts(VERIFIED_JSON)
    assert verified.verified_by_operator is True and verified.unverified_note is None
    # Проверенному списку пометка не нужна.
    assert (
        parse_help_contacts(
            f'{{"verified_by_operator": true, "contacts": {contact}}}'
        ).unverified_note
        is None
    )


def test_contract_note_fields_are_the_same_everywhere() -> None:
    """Признак и пометка — одинаковые обязательные поля в `HelpContactList`, `ChatStreamCrisis`
    и `DraftCrisis`; `maxLength` контракта совпадает с проверкой файла."""
    schemas = SPEC["components"]["schemas"]
    lst = schemas["HelpContactList"]
    for name in ("HelpContactList", "ChatStreamCrisis", "DraftCrisis"):
        s = schemas[name]
        assert {"contacts", "verified_by_operator", "unverified_note"} <= set(s["required"]), name
        assert s["additionalProperties"] is False, name
        props = s["properties"]
        assert props["verified_by_operator"]["type"] == "boolean"
        assert props["unverified_note"]["type"] == ["string", "null"]
        assert props["unverified_note"]["maxLength"] == UNVERIFIED_NOTE_MAX
        assert props["unverified_note"]["minLength"] == 1
        assert props["contacts"]["minItems"] == 1
        assert props["contacts"]["items"] == lst["properties"]["contacts"]["items"]
    help_op = SPEC["paths"]["/help"]["get"]
    assert help_op["security"] == [] and set(help_op["responses"]) == {"200"}
    assert help_op["responses"]["200"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/HelpContactList"
    }
    # Прежний путь без пометки удалён из контракта после перехода клиента (Б-110).
    assert "/help/contacts" not in SPEC["paths"]


# --------------------------------------------------------------------------- GET /help


async def test_get_help_public_with_note() -> None:
    for headers in ({}, {"Authorization": "Bearer nope"}):
        resp = await _get_help(headers)
        assert resp.status_code == 200 and resp.headers["cache-control"] == "no-store"
        body = resp.json()
        assert_matches(body, "HelpContactList")
        assert body == {
            "contacts": help_contacts(),
            "verified_by_operator": False,
            "unverified_note": NOTE,
        }
        assert INTERNAL_NOTE not in resp.text and '"note"' not in resp.text
    # Прежний путь удалён (Б-110): клиент берёт `GET /help`; 404 без списка и без пометки.
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        old = await client.get("/api/v1/help/contacts")
    assert old.status_code == 404
    assert NOTE not in old.text and '"phone"' not in old.text
    assert body["contacts"] == help_contacts()


async def test_get_help_verified_has_no_note(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(help_mod, "HELP_CONTACTS", parse_help_contacts(VERIFIED_JSON))
    resp = await _get_help()
    body = resp.json()
    assert_matches(body, "HelpContactList")
    assert body["verified_by_operator"] is True and body["unverified_note"] is None
    assert "unverified_note" in body  # поле обязательное — null, а не пропуск
    assert [c["phone"] for c in body["contacts"]] == ["112", "8-800-000-00-00"]
    assert "round_the_clock" not in body["contacts"][1]  # без значения — не выводится
    assert "Этого текста" not in resp.text


# --------------------------------------------------------------------------- событие crisis


def _crisis_matches_help(crisis: dict[str, Any], expected: dict[str, Any]) -> None:
    assert_matches(crisis, "ChatStreamCrisis")
    assert crisis["contacts"] == expected["contacts"]
    assert crisis["verified_by_operator"] is expected["verified_by_operator"]
    assert crisis["unverified_note"] == expected["unverified_note"]


@pytest.mark.parametrize("verified", [False, True])
async def test_chat_crisis_live_and_replay_carry_note(
    env: Env,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    verified: bool,
) -> None:
    """Живое событие `crisis` и повтор с тем же ключом (АР-51) — с теми же контактами, признаком
    и пометкой, что `GET /help`; у проверенного списка пометки нет. Журнал без текста пометки
    и без текста реплики."""
    caplog.set_level(logging.DEBUG)
    if verified:
        monkeypatch.setattr(help_mod, "HELP_CONTACTS", parse_help_contacts(VERIFIED_JSON))
    expected = (await env.client.get("/api/v1/help")).json()
    assert expected["unverified_note"] == (None if verified else NOTE)
    env.use(stub(category="self_harm"))
    anna = await _person(env.client)
    key = uuid.uuid4()
    body = mark("crisis-note")
    _, first = await send(env, anna, body, key)
    assert [n for n, _ in first] == ["accepted", "crisis"]
    _crisis_matches_help(first[-1][1], expected)
    assert "112" in [c["phone"] for c in first[-1][1]["contacts"]]
    await env.rt.drain()
    owner = (await history(env, anna))[1]
    _, again = await send(env, anna, owner["text"], key)
    assert [n for n, _ in again] == ["accepted", "crisis"]
    _crisis_matches_help(again[-1][1], expected)
    logged = "\n".join(f"{r.getMessage()} {r.args!r}" for r in caplog.records)
    assert NOTE not in logged and INTERNAL_NOTE not in logged
    assert body not in logged and body.split("-")[-1] not in logged


async def test_chat_crisis_without_key_carries_note(env: Env) -> None:  # noqa: F811
    env.use(stub(category="life_threat"))
    anna = await _person(env.client)
    _, events = await send(env, anna, mark("crisis-nokey"), None)
    name, crisis = events[-1]
    assert name == "crisis"
    assert_matches(crisis, "ChatStreamCrisis")
    assert (crisis["verified_by_operator"], crisis["unverified_note"]) == (False, NOTE)
