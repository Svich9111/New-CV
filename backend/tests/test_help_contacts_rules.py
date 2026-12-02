"""Б-110, доработки по ревью A6 (MINOR-2…5) и проверке A8 (A8-Б110-D1, Н-1): правила разбора
``app/help_contacts.json`` и проверка тела ``GET /help``.

- MINOR-2: в списке всегда есть номер 112 (и до проверки оператором, и после) — иначе
  ``ConfigError``, сервис не стартует (ТЗ §9.3; пометка отправляет звонить на 112);
- MINOR-3: инвариант «не проверен ⇒ есть пометка, проверен ⇒ пометки нет» держит сам
  ``HelpContacts`` (``__post_init__``), а не только разбор файла;
- MINOR-5: ``HelpContactList`` повторяет контракт — пометка 1…300 символов, лишних полей нет;
- A8-Б110-D1: строка, которая не кодируется в UTF-8 (одиночный суррогат), в любом поле файла —
  ``ConfigError`` (иначе ``GET /help`` отвечал бы 500);
- A8 Н-1: поле из одних пробелов и невидимых символов (категории Zs/Cf и т. п.) — пустое;
- прежний ``GET /help/contacts`` удалён: в контракте его нет, сервер отвечает 404.

Сообщения ``ConfigError`` — без текста строки из файла. Все данные выдуманы."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from app.config import ConfigError
from app.help import (
    EMERGENCY_PHONE,
    HELP_CONTACTS,
    UNVERIFIED_NOTE_MAX,
    HelpContacts,
    help_payload,
    parse_help_contacts,
)
from app.main import app
from app.schemas import HelpContactList
from tests.contract import SPEC

C112: dict[str, Any] = {"name": "Экстренные службы", "phone": "112", "description": "d"}
OTHER: dict[str, Any] = {"name": "Линия", "phone": "8-800-000-00-00", "description": "d"}
NOTE = "Список уточняется. Если опасно — звоните 112."


def _raw(**fields: Any) -> str:
    data: dict[str, Any] = {
        "verified_by_operator": False,
        "unverified_note": NOTE,
        "contacts": [C112],
    }
    data.update(fields)
    return json.dumps(data, ensure_ascii=False)


# ------------------------------------------------------------------------- MINOR-2: номер 112


@pytest.mark.parametrize("verified", [False, True])
@pytest.mark.parametrize(
    "contacts",
    [
        [OTHER],
        [{**C112, "phone": "1120"}],
        [{**C112, "phone": "8-112"}],
        [{**C112, "phone": "911"}],
        [OTHER, {**OTHER, "phone": "+7 112"}],
    ],
    ids=["other-only", "1120", "8-112", "911", "112-inside"],
)
def test_list_without_112_refused(verified: bool, contacts: list[dict[str, Any]]) -> None:
    with pytest.raises(ConfigError, match="112") as exc:
        parse_help_contacts(_raw(verified_by_operator=verified, contacts=contacts))
    assert "Линия" not in str(exc.value) and NOTE not in str(exc.value)


@pytest.mark.parametrize("verified", [False, True])
def test_list_with_112_anywhere_accepted(verified: bool) -> None:
    for contacts in ([C112], [OTHER, C112], [OTHER, {**C112, "phone": " 112 "}]):
        parsed = parse_help_contacts(_raw(verified_by_operator=verified, contacts=contacts))
        assert [c["phone"] for c in parsed.contacts] == [
            c["phone"].strip() for c in contacts
        ]  # A6 r2 MINOR-A: номер обрезается
        assert any(c["phone"].strip() == EMERGENCY_PHONE for c in parsed.contacts)


def test_product_file_has_112() -> None:
    assert any(c["phone"].strip() == "112" for c in HELP_CONTACTS.contacts)


def test_contract_promises_112_the_same_way() -> None:
    """Описание `/help` и `HelpContactList` обещают одно и то же: 112 есть всегда."""
    op = SPEC["paths"]["/help"]["get"]["description"]
    schema = SPEC["components"]["schemas"]["HelpContactList"]["description"]
    phrase = "Номер 112 в списке есть всегда — и до проверки, и после"
    assert phrase in op and phrase in schema


# --------------------------------------------------------------- MINOR-3: инвариант в объекте


@pytest.mark.parametrize("note", [None, "", "   ", "​", " 　", "я" * 301])
def test_unverified_object_needs_note(note: str | None) -> None:
    with pytest.raises(ConfigError, match="unverified_note"):
        HelpContacts(
            contacts=HELP_CONTACTS.contacts, verified_by_operator=False, unverified_note=note
        )


def test_unverified_object_without_note_argument_refused() -> None:
    with pytest.raises(ConfigError):
        HelpContacts(contacts=HELP_CONTACTS.contacts, verified_by_operator=False)


@pytest.mark.parametrize("note", ["Текст", "", " "])
def test_verified_object_has_no_note(note: str) -> None:
    with pytest.raises(ConfigError):
        HelpContacts(
            contacts=HELP_CONTACTS.contacts, verified_by_operator=True, unverified_note=note
        )
    ok = HelpContacts(contacts=HELP_CONTACTS.contacts, verified_by_operator=True)
    assert ok.unverified_note is None


def test_note_boundary_in_object() -> None:
    for note in ("я", "я" * UNVERIFIED_NOTE_MAX, "\U0001f6df" * UNVERIFIED_NOTE_MAX):
        obj = HelpContacts(HELP_CONTACTS.contacts, False, note)
        assert obj.unverified_note == note


# ---------------------------------------------------- A8-Б110-D1: строки, не кодируемые в UTF-8


SURROGATE = "\\ud800"  # одиночный суррогат в JSON-записи


@pytest.mark.parametrize(
    "raw",
    [
        '{"verified_by_operator": false, "unverified_note": "x' + SURROGATE + '", '
        '"contacts": [{"name": "n", "phone": "112", "description": "d"}]}',
        '{"verified_by_operator": false, "unverified_note": "x", '
        '"contacts": [{"name": "n' + SURROGATE + '", "phone": "112", "description": "d"}]}',
        '{"verified_by_operator": false, "unverified_note": "x", '
        '"contacts": [{"name": "n", "phone": "112' + SURROGATE + '", "description": "d"}, '
        '{"name": "n", "phone": "112", "description": "d"}]}',
        '{"verified_by_operator": false, "unverified_note": "x", '
        '"contacts": [{"name": "n", "phone": "112", "description": "\\udfff d"}]}',
        '{"verified_by_operator": false, "unverified_note": "x", "note": "' + SURROGATE + '", '
        '"contacts": [{"name": "n", "phone": "112", "description": "d"}]}',
        '{"verified_by_operator": true, "unverified_note": "' + SURROGATE + '", '
        '"contacts": [{"name": "n", "phone": "112", "description": "d"}]}',
        '{"verified_by_operator": false, "unverified_note": "x", "' + SURROGATE + '": 1, '
        '"contacts": [{"name": "n", "phone": "112", "description": "d"}]}',
        '{"verified_by_operator": false, "unverified_note": "x", '
        '"contacts": [{"name": "n", "phone": "112", "description": "d", "extra": ["'
        + SURROGATE
        + '"]}]}',
    ],
    ids=["note", "name", "phone", "description", "internal-note", "verified-note", "key", "nested"],
)
def test_lone_surrogate_anywhere_is_config_error(raw: str) -> None:
    with pytest.raises(ConfigError, match="UTF-8"):
        parse_help_contacts(raw)


def test_paired_surrogates_are_fine() -> None:
    """Пара суррогатов в JSON — обычный символ вне BMP: кодируется, принимается."""
    parsed = parse_help_contacts(
        '{"verified_by_operator": false, "unverified_note": "x \\ud83d\\udedf", '
        '"contacts": [{"name": "n", "phone": "112", "description": "d"}]}'
    )
    assert parsed.unverified_note == "x \U0001f6df"


# ------------------------------------------------------------- A8 Н-1: невидимые символы — пусто


INVISIBLE = ["​", "​‌‍", "⁠", "﻿", "­", " ​ ",
             "　 ", "‎‏", " ", "\t​\n"]  # fmt: skip


@pytest.mark.parametrize("blank", INVISIBLE)
def test_invisible_note_is_empty(blank: str) -> None:
    with pytest.raises(ConfigError, match="unverified_note"):
        parse_help_contacts(_raw(unverified_note=blank))


@pytest.mark.parametrize("field", ["name", "phone", "description"])
@pytest.mark.parametrize("blank", INVISIBLE)
def test_invisible_contact_field_is_empty(field: str, blank: str) -> None:
    contacts = [C112, {**OTHER, field: blank}]
    with pytest.raises(ConfigError, match=field):
        parse_help_contacts(_raw(contacts=contacts))


def test_visible_text_with_invisible_chars_accepted() -> None:
    parsed = parse_help_contacts(_raw(unverified_note="​Уточняется​"))
    assert parsed.unverified_note == "​Уточняется​"


# ------------------------------------------------------ MINOR-5: тело `GET /help` как в контракте


def test_help_contact_list_model_matches_contract() -> None:
    good = help_payload()
    HelpContactList.model_validate(good)
    HelpContactList.model_validate({**good, "verified_by_operator": True, "unverified_note": None})
    HelpContactList.model_validate({**good, "unverified_note": "я" * UNVERIFIED_NOTE_MAX})
    for bad in (
        {**good, "unverified_note": ""},
        {**good, "unverified_note": "я" * (UNVERIFIED_NOTE_MAX + 1)},
        {**good, "note": "внутренняя"},
        {**good, "contacts": []},
        {k: v for k, v in good.items() if k != "unverified_note"},
    ):
        with pytest.raises(ValidationError):
            HelpContactList.model_validate(bad)
    lst = SPEC["components"]["schemas"]["HelpContactList"]
    assert lst["additionalProperties"] is False
    assert lst["properties"]["unverified_note"]["maxLength"] == UNVERIFIED_NOTE_MAX


# ----------------------------------------------------------- прежний `GET /help/contacts` удалён


async def test_old_help_contacts_path_is_404() -> None:
    assert "/help/contacts" not in SPEC["paths"]
    assert "/api/v1/help/contacts" not in app.openapi()["paths"]
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for headers in ({}, {"Authorization": "Bearer nope"}):
            old = await client.get("/api/v1/help/contacts", headers=headers)
            assert old.status_code == 404
            assert '"phone"' not in old.text and "unverified_note" not in old.text
            new = await client.get("/api/v1/help", headers=headers)
            assert new.status_code == 200 and new.json() == help_payload()
