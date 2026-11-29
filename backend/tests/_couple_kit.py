"""Общий помощник тестов: активная пара через функции БД (без API).

Вынесен из ``test_account_delete.py`` (ревью 0022 р.3, наблюдение A6: межмодульная зависимость
тестов), поведение то же; файлы, которым он нужен, импортируют его отсюда. Данные выдуманные."""

from __future__ import annotations

import uuid
from typing import Protocol

from tests.test_couple_functions import ACCEPT, SM, _call, _token

CREATE = "SELECT app_create_couple()"


class HasUser(Protocol):
    @property
    def user_id(self) -> uuid.UUID: ...


async def _couple(sm: SM, initiator: HasUser, partner: HasUser) -> tuple[uuid.UUID, bytes]:
    """Активная пара через функции: initiator создаёт и выдаёт ссылку, partner принимает."""
    couple = uuid.UUID(str(await _call(sm, initiator.user_id, CREATE)))
    token = _token()
    await _call(sm, initiator.user_id, "SELECT app_issue_invite(:h)", h=token)
    await _call(sm, partner.user_id, ACCEPT, h=token)
    return couple, token
