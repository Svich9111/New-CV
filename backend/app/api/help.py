"""Контакты служб помощи — `GET /help` (ФТ-17; ТЗ §9.3, §11 п.5; АР-33; Б-110).

Публичный путь (контракт `security: []`, Б-58, задача 2.0v): без сессии, без онбординга и без
подписки — помощь открывается и с истёкшей сессией, и у пользователя, которому отказано по
возрасту (§9.3). Заголовок `Authorization` не читается вовсе (негодный токен — тоже 200), в
ответе нет данных пользователя. Источник — `app/help_contacts.json` (`app.help`), БД не нужна.
`Cache-Control: no-store` оставлен: список меняет оператор (проверка до запуска, АР-33), и
устаревшая копия в кешах клиента или прокси не должна пережить правку номеров.

Ответ — список и признак проверки оператором с пометкой для пользователя
(`verified_by_operator`, `unverified_note`). Прежний `GET /help/contacts` (массив без пометки)
удалён после перехода клиента на `GET /help` (Б-110): путь отвечает 404."""

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from app.help import help_payload
from app.schemas import HelpContactList

router = APIRouter(tags=["help"])


@router.get("/help", response_model=None)
async def get_help() -> JSONResponse:
    """Б-110. Тело проверяется схемой `HelpContactList`, но отдаётся как есть: `unverified_note`
    выводится и при `null` (в контракте поле обязательное), а `round_the_clock` без значения —
    не выводится (поле не допускает null)."""
    payload = help_payload()
    HelpContactList.model_validate(payload)
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})
