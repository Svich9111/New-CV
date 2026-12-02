"""Контакты служб помощи (ТЗ §9.3, §11 п.5; ФТ-17; АР-33).

Источник — файл ``app/help_contacts.json`` в репозитории, а не БД: список нужен и тогда, когда
БД недоступна (событие ``crisis`` в ``POST /chat/messages`` отдаёт его целиком). Читается один
раз при импорте модуля и проверяется: хотя бы одна запись, у каждой непустые ``name``,
``phone`` и ``description`` (строка из одних пробелов или невидимых символов — категории
Unicode Zs/Zl/Zp/Cf/Cc, например U+200B, — считается пустой), среди записей есть номер 112
(Б-110: пометка отправляет звонить туда; ТЗ §9.3), и ни одна строка файла не содержит
символов, которые не кодируются в UTF-8 (одиночные суррогаты: ответ с ними не отдать).
Нарушение — ``ConfigError``, сервис не стартует. Порядок записей — порядок файла; тот же
список и в том же порядке отдают ``GET /help``, событие ``crisis`` (контракт
``ChatStreamCrisis.contacts``) и ``DraftCrisis``.

До проверки оператором в файле только номер 112 и пометка ``verified_by_operator: false``
(АР-33); запуск в продуктив без проверенного списка запрещён — ``check_help_contacts_config``
не даёт стартовать сервису с ``FEELINGS_ENV`` вне dev/test/local.

Временное отступление АР-60 (тестовый запуск на ПК, АР-59): при ``FEELINGS_ENV=staging`` и
явном ``FEELINGS_HELP_CONTACTS_UNVERIFIED_ACK=true`` непроверенный список допускается, с
предупреждением в журнале при старте. Флаг при любом другом ``FEELINGS_ENV`` — отказ старта.
Отдаваемый клиенту список (``GET /help``, событие ``crisis``, ``DraftCrisis``) от флага не
зависит.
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
import unicodedata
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
# Б-110 (ревью MINOR-2): номер, который есть в списке всегда — на него ссылается пометка.
EMERGENCY_PHONE = "112"
# A8 Н-1: символы, из которых «пустая» строка может состоять (пробелы и невидимые: U+200B,
# U+2060, U+FEFF, мягкий перенос и т. п.). На экране такая строка ничего не показывает.
_BLANK_CATEGORIES = frozenset({"Zs", "Zl", "Zp", "Cf", "Cc"})


def _is_blank(value: str) -> bool:
    return all(ch.isspace() or unicodedata.category(ch) in _BLANK_CATEGORIES for ch in value)


def _check_utf8(value: Any) -> None:
    """A8-Б110-D1: каждая строка файла (ключи и значения на любой глубине) кодируется в UTF-8 —
    иначе ответ с ней не отдать (500 вместо списка помощи). Ошибка — без текста строки."""
    if isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            raise ConfigError(
                "help_contacts.json: строка не кодируется в UTF-8 (одиночный суррогат)"
            ) from None
    elif isinstance(value, dict):
        for key, item in value.items():
            _check_utf8(key)
            _check_utf8(item)
    elif isinstance(value, list):
        for item in value:
            _check_utf8(item)


@dataclass(frozen=True)
class HelpContacts:
    """Разобранный список. Инвариант Б-110 (ревью MINOR-3) держится здесь, а не только в
    ``parse_help_contacts``: не проверен ⇒ есть непустая пометка не длиннее
    ``UNVERIFIED_NOTE_MAX``; проверен ⇒ пометки нет (``None``)."""

    contacts: tuple[dict[str, Any], ...]
    verified_by_operator: bool
    # Б-110: текст для пользователя при непроверенном списке; у проверенного — None.
    unverified_note: str | None = None

    def __post_init__(self) -> None:
        note = self.unverified_note
        if self.verified_by_operator:
            if note is not None:
                raise ConfigError("help_contacts: у проверенного списка пометки нет (Б-110)")
            return
        if not isinstance(note, str) or _is_blank(note):
            raise ConfigError(
                "help_contacts.json: список не проверен — нужен unverified_note для "
                "пользователя (Б-110)"
            )
        if len(note) > UNVERIFIED_NOTE_MAX:
            raise ConfigError(
                f"help_contacts.json: unverified_note длиннее {UNVERIFIED_NOTE_MAX} символов"
            )


def parse_help_contacts(raw: str) -> HelpContacts:
    data = json.loads(raw)
    _check_utf8(data)
    if not isinstance(data, dict) or not isinstance(data.get("contacts"), list):
        raise ConfigError("help_contacts.json: нет списка contacts")
    contacts: list[dict[str, Any]] = []
    for item in data["contacts"]:
        if not isinstance(item, dict):
            raise ConfigError("help_contacts.json: запись — не объект")
        entry: dict[str, Any] = {}
        for key in ("name", "phone", "description"):
            value = item.get(key)
            if not isinstance(value, str) or _is_blank(value):
                raise ConfigError(f"help_contacts.json: пустое поле {key}")
            entry[key] = value.strip() if key == "phone" else value
        if "round_the_clock" in item:
            if not isinstance(item["round_the_clock"], bool):
                raise ConfigError("help_contacts.json: round_the_clock — не логическое")
            entry["round_the_clock"] = item["round_the_clock"]
        contacts.append(entry)
    if not contacts:
        raise ConfigError("help_contacts.json: список пуст (кризисный ответ — с контактами всегда)")
    if not any(c["phone"].strip() == EMERGENCY_PHONE for c in contacts):
        raise ConfigError(
            f"help_contacts.json: в списке нет номера {EMERGENCY_PHONE} (Б-110, ТЗ §9.3)"
        )
    verified = data.get("verified_by_operator") is True
    note: str | None = None
    if not verified:
        raw_note = data.get("unverified_note")
        # Пустоту, длину и тип проверяет `HelpContacts.__post_init__` (одно место, MINOR-3);
        # здесь только убираются пробелы по краям.
        note = raw_note.strip() if isinstance(raw_note, str) else None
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
