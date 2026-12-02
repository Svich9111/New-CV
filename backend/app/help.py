"""Контакты служб помощи (ТЗ §9.3, §11 п.5; ФТ-17; АР-33).

Источник — файл ``app/help_contacts.json`` в репозитории, а не БД: список нужен и тогда, когда
БД недоступна (событие ``crisis`` в ``POST /chat/messages`` отдаёт его целиком). Читается один
раз при импорте модуля и проверяется: хотя бы одна запись, у каждой непустые ``name``,
``phone`` и ``description``. Порядок записей — порядок файла; тот же список и в том же порядке
отдают ``GET /help/contacts`` и событие ``crisis`` (контракт ``ChatStreamCrisis.contacts``).

До проверки оператором в файле только номер 112 и пометка ``verified_by_operator: false``
(АР-33); запуск в продуктив без проверенного списка запрещён — ``check_help_contacts_config``
не даёт стартовать сервису с ``FEELINGS_ENV`` вне dev/test/local.

Временное отступление АР-60 (тестовый запуск на ПК, АР-59): при ``FEELINGS_ENV=staging`` и
явном ``FEELINGS_HELP_CONTACTS_UNVERIFIED_ACK=true`` непроверенный список допускается, с
предупреждением в журнале при старте. Флаг при любом другом ``FEELINGS_ENV`` — отказ старта.
Отдаваемый клиенту список (``GET /help/contacts``, событие ``crisis``) от флага не зависит.
Снять до продуктива — Б-109.

Б-110 (решение оператора к АР-60): пользователь видит, что список не проверен. Рядом с
контактами клиенту отдаются ``verified_by_operator`` и ``unverified_note`` — короткий текст для
пользователя из поля ``unverified_note`` файла (не из кода; внутренняя пометка ``note`` клиенту
не отдаётся). Непроверенный список без этого текста — ошибка настройки; у проверенного
``unverified_note`` всегда ``null``. Признак и текст одинаковы во всех местах выдачи списка:
``GET /help``, событие ``crisis`` чата, ``DraftCrisis`` (``help_status``)."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.config import ConfigError, Settings

HELP_CONTACTS_PATH = Path(__file__).resolve().parent / "help_contacts.json"
NON_PRODUCTION_ENVS = frozenset({"dev", "test", "local"})
# АР-60: единственное окружение, где действует флаг отступления (точное совпадение).
UNVERIFIED_ACK_ENV = "staging"

logger = logging.getLogger(__name__)


# Б-110: верхняя граница текста пометки (контракт `HelpContactList.unverified_note`, maxLength).
UNVERIFIED_NOTE_MAX = 300


@dataclass(frozen=True)
class HelpContacts:
    contacts: tuple[dict[str, Any], ...]
    verified_by_operator: bool
    # Б-110: текст для пользователя при непроверенном списке; у проверенного — None.
    unverified_note: str | None = None


def parse_help_contacts(raw: str) -> HelpContacts:
    data = json.loads(raw)
    if not isinstance(data, dict) or not isinstance(data.get("contacts"), list):
        raise ConfigError("help_contacts.json: нет списка contacts")
    contacts: list[dict[str, Any]] = []
    for item in data["contacts"]:
        if not isinstance(item, dict):
            raise ConfigError("help_contacts.json: запись — не объект")
        entry: dict[str, Any] = {}
        for key in ("name", "phone", "description"):
            value = item.get(key)
            if not isinstance(value, str) or not value.strip():
                raise ConfigError(f"help_contacts.json: пустое поле {key}")
            entry[key] = value
        if "round_the_clock" in item:
            if not isinstance(item["round_the_clock"], bool):
                raise ConfigError("help_contacts.json: round_the_clock — не логическое")
            entry["round_the_clock"] = item["round_the_clock"]
        contacts.append(entry)
    if not contacts:
        raise ConfigError("help_contacts.json: список пуст (кризисный ответ — с контактами всегда)")
    verified = data.get("verified_by_operator") is True
    note: str | None = None
    if not verified:
        raw_note = data.get("unverified_note")
        if not isinstance(raw_note, str) or not raw_note.strip():
            raise ConfigError(
                "help_contacts.json: список не проверен — нужен unverified_note для "
                "пользователя (Б-110)"
            )
        note = raw_note.strip()
        if len(note) > UNVERIFIED_NOTE_MAX:
            raise ConfigError(
                f"help_contacts.json: unverified_note длиннее {UNVERIFIED_NOTE_MAX} символов"
            )
    return HelpContacts(tuple(contacts), verified, note)


HELP_CONTACTS = parse_help_contacts(HELP_CONTACTS_PATH.read_text(encoding="utf-8"))


def help_contacts() -> list[dict[str, Any]]:
    """Копия списка (вызывающий может её менять, общий список — нет)."""
    return [dict(c) for c in HELP_CONTACTS.contacts]


def help_status() -> dict[str, Any]:
    """Б-110: признак проверки списка и пометка для пользователя — поля ``verified_by_operator``
    и ``unverified_note`` в ``GET /help``, событии ``crisis`` и ``DraftCrisis``. У проверенного
    списка пометки нет (``None``) при любом содержимом файла."""
    verified = HELP_CONTACTS.verified_by_operator
    return {
        "verified_by_operator": verified,
        "unverified_note": None if verified else HELP_CONTACTS.unverified_note,
    }


def help_payload() -> dict[str, Any]:
    """Тело ``GET /help`` (``HelpContactList``): контакты и признак проверки (Б-110)."""
    return {"contacts": help_contacts(), **help_status()}


def check_help_contacts_config(settings: Settings, contacts: HelpContacts = HELP_CONTACTS) -> None:
    """АР-33: в продуктив — только с проверенным оператором списком.

    АР-60 (временно, Б-109): ``help_contacts_unverified_ack`` допускает непроверенный список
    только при ``env == "staging"``; при любом другом ``env`` (``production``, ``prod``, опечатки,
    и dev/test/local тоже) включённый флаг — ``ConfigError``. Журнал — без текстов и контактов."""
    if settings.help_contacts_unverified_ack and settings.env != UNVERIFIED_ACK_ENV:
        raise ConfigError(
            "FEELINGS_HELP_CONTACTS_UNVERIFIED_ACK is allowed only with FEELINGS_ENV=staging "
            "(АР-60, temporary test run); remove it from the environment"
        )
    if settings.env in NON_PRODUCTION_ENVS or contacts.verified_by_operator:
        if settings.help_contacts_unverified_ack:
            logger.warning(
                "FEELINGS_HELP_CONTACTS_UNVERIFIED_ACK is set but app/help_contacts.json is "
                "verified by the operator: the flag is not needed, remove it (АР-60, Б-109)"
            )
        return
    if not settings.help_contacts_unverified_ack:
        raise ConfigError("app/help_contacts.json is not verified by the operator (АР-33)")
    logger.warning(
        "app/help_contacts.json is NOT verified by the operator; start allowed in staging by "
        "FEELINGS_HELP_CONTACTS_UNVERIFIED_ACK (АР-60, temporary). Users get only the unverified "
        "list; verify the contacts and remove the flag before production (Б-109)"
    )
