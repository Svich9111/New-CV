"""Контакты служб помощи — `GET /help` и `GET /help/contacts` (ФТ-17; ТЗ §9.3, §11 п.5; АР-33).

Публичные пути (контракт `security: []`, Б-58, задача 2.0v): без сессии, без онбординга и без
подписки — помощь открывается и с истёкшей сессией, и у пользователя, которому отказано по
возрасту (§9.3). Заголовок `Authorization` не читается вовсе (негодный токен — тоже 200), в
ответе нет данных пользователя. Источник — `app/help_contacts.json` (`app.help`), БД не нужна.
`Cache-Control: no-store` оставлен: список меняет оператор (проверка до запуска, АР-33), и
устаревшая копия в кешах клиента или прокси не должна пережить правку номеров.

`GET /help` (Б-110) — тот же список и признак проверки оператором с пометкой для пользователя
(`verified_by_operator`, `unverified_note`). `GET /help/contacts` — прежний массив без пометки,
оставлен для совместимости (в контракте `deprecated`), пока клиент не перейдёт на `GET /help`."""

from fastapi import APIRouter, Response
from fastapi.responses import JSONResponse

from app.help import help_contacts, help_payload
from app.schemas import HelpContact, HelpContactList

router = APIRouter(tags=["help"])


@router.get("/help", response_model=None)
async def get_help() -> JSONResponse:
    """Б-110. Тело проверяется схемой `HelpContactList`, но отдаётся как есть: `unverified_note`
    выводится и при `null` (в контракте поле обязательное), а `round_the_clock` без значения —
    не выводится (поле не допускает null)."""
    payload = help_payload()
    HelpContactList.model_validate(payload)
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


@router.get("/help/contacts", response_model=list[HelpContact], response_model_exclude_none=True)
async def get_help_contacts(response: Response) -> list[HelpContact]:
    """Ответ проверяется схемой `HelpContact` (ревью MINOR-9); `round_the_clock` без значения
    не выводится (в контракте поле не допускает null)."""
    response.headers["Cache-Control"] = "no-store"
    return [HelpContact(**c) for c in help_contacts()]
