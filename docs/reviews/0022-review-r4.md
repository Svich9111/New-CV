# Ревью 0022, раунд 4 (A6), узкое

Ветка `claude/nifty-maxwell-7geamm`, коммит `bc582b0`, дифф `git diff df7f6b1 bc582b0`.
Проверено только то, что закрывает MINOR-R3-1…3 (`0022-review-r3.md`) и A8-0022-4…6 (`0022-test-r3.md`).

Прогон (кластер 5433, scram, свежая база `feelings_test_a6r4` с `vector`):
`test_0022_r3_a8.py`, `test_drafts_couple.py`, `test_drafts_api.py`, `test_account_delete.py`,
`test_drafts_ai.py`, `test_isolation_release.py` — 119 passed; `test_account_export_db.py`,
`test_chat_context.py`, `test_chat_round1.py`, `test_memory_worker.py`, `test_rls_isolation.py` — 130 passed.
`ruff check`, `ruff format --check` — чисто; `mypy app` — чисто (ошибки mypy в `tests/` были и раньше,
`tests/` в `make lint` не проверяется). Строгие xfail A8-0022-4/5 сняты, тесты зелёные.

## 1. `reject`: перечитывание после `NotEditable` (`backend/app/repositories/drafts.py:229-239`)

- Повтор читается тем же `_DRAFT` (`drafts.py:40`): `a.user_id = :u`, `u.deleted_at IS NULL`,
  `CURRENT_DRAFT_COUPLE`, всё под `user_scope` (RLS `feelings_app`). Чужой черновик и черновик
  прежней пары или без пары сюда не попадают: `_locked` раньше уже ответил `DraftNotFound`, а если
  пара сменилась между чтениями, `again` будет None и останется 409. Ни 204, ни 404 не раскрывают
  чужие данные. Ответ различает только статус собственного черновика текущей пары.
- Гонки. Двойное нажатие: оба запроса ждут `FOR UPDATE`, первый ставит `rejected`, у второго EPQ
  отбрасывает строку по `drafts_update`, `_locked` бросает `NotEditable`, перечитывание видит
  `rejected`, ответ 204 (`test_concurrent_double_reject_both_204`, зелёный). Если параллельно прошла
  «Отправить» — `sent`, 409 (`test_concurrent_reject_and_send_exactly_one_wins[send]`). Если пара
  распалась — `app_leave_couple` сам закрывает черновики (`rejected`), но `CURRENT_DRAFT_COUPLE`
  уже ложно, поэтому ответ 409 `not_editable`, а не 204/404. Это то же поведение, что было до
  правки (`_locked`), и в карточке оно не оговорено. Замечаний нет.
- Перечитывание повторяет второй `SELECT` из `_locked` (`drafts.py:137`). Оно лишнее, но безвредно:
  при READ COMMITTED каждый оператор берёт свежий снимок.

## 2. `generate_draft`: 42501 → `owner_gone` (`backend/app/ai/drafts.py:246-252`)

- Перехват узкий. Он обёрнут только вокруг `texts.create_draft`, проверяется точный SQLSTATE
  `42501`, всё прочее пробрасывается (`raise`). Откуда здесь может прийти 42501:
  `drafts_insert` (0001:993) `WITH CHECK (EXISTS agents a WHERE a.id = agent_id) AND status = 'draft'`.
  `status` по умолчанию `draft`. `agent_id` взят из `own_agent_id(sm, user_id)` (`drafts.py:225`) —
  это свой агент, и чужим он стать не может: `agent_id` в API не передаётся, а агент у пользователя
  один и не меняется. Значит, единственная штатная причина отказа — агент пропал из `agents_owner`,
  то есть аккаунт удалён. Пустого `app.user_id` под `user_scope` не бывает. Триггер
  `message_drafts_couple` только читает данные, а SELECT под RLS не даёт 42501. Отказ RLS по
  другой причине этим перехватом не маскируется. Остаточный риск — 42501 из-за испорченного GRANT
  после ошибочной миграции превратится в 401 вместо 500. Такую поломку ловят тесты прав, поэтому
  отдельного замечания нет.
- Отказ, пока удаление ещё не зафиксировано, не покрыт (см. MINOR-R4-1). Зонд A6 (временный файл
  тестов, удалён после прогона): `app_delete_account()` выполнена, но транзакция не зафиксирована,
  и в это время идёт `texts.create_draft`. `WITH CHECK` по снимку видит агента и пропускает
  строку, затем проверка FK `message_drafts.agent_id` ждёт удаляемую строку `agents` и после
  фиксации падает с **23503** (`ForeignKeyViolationError`). Это не 42501, поэтому исключение
  пробрасывается, и `POST /drafts` отвечает 500 вместо 401. Данные не страдают: строки нет,
  партнёр ничего не получает.

## 3. `_ACTIVE_COUPLE_OF` и тест совпадения с триггером (`backend/app/repositories/texts.py:294-323`)

- Выражение записано один раз. `CURRENT_DRAFT_COUPLE` и `_CURRENT_COUPLE` получаются из него через
  `.format` с константами (`a.user_id`, `:u`), пользовательского ввода нет, injection невозможен.
  Итоговый SQL совпадает с прежним символ в символ. Фильтры триггера `message_drafts_couple`
  (0022:276-280) те же: `cm.active`, `c.status = 'active'`, участник пары — владелец агента.
- `test_drafts_couple.py::test_current_couple_matches_trigger_in_every_state`. Состояния: нет пары,
  ожидающая пара, активная (оба участника), после выхода, новая пара. В каждом сверяются три
  источника: `current_couple_id`, независимый SQL суперпользователя `_couple_of` и `RETURNING`
  триггера через `_draft_row`. `CURRENT_DRAFT_COUPLE` проверяется на всех накопленных черновиках
  агента: истинно только для черновиков текущей пары, для NULL и прежней пары ложно. Тест добавлен
  в `_isolation_set.py`, `ISOLATION_MIN` 381 → 382. Тест содержательный.
  Мелочь: фильтр `if k in got` в `want` молча пропустит черновик, который владелец перестал видеть.
  Сейчас так не бывает, и строгость теста от этого не меняется.

## 4. Переименование и `_couple_kit.py`

- `_couple` перенесён в `backend/tests/_couple_kit.py` без изменений. Тип параметра стал
  `Protocol HasUser`, и `Person` ему соответствует. Импорты обновлены в пяти файлах
  (`test_account_export_db`, `test_chat_context`, `test_chat_round1`, `test_drafts_ai`,
  `test_memory_worker`) и в `test_account_delete`. Проверки нигде не убраны, ruff чист.
- `test_account_delete.py:1020`: тест переименован в
  `test_send_coupleless_draft_partner_joined_while_waiting_gets_fa003`. Тело не изменилось, docstring
  описывает, что тест проверяет на самом деле, и ссылается на тест ветки
  `v_recipient IS DISTINCT FROM v_locked` (`test_0022_r3_a8.py:594`, подмена пары в обход
  триггера). MINOR-R3-2 и A8-0022-6 закрыты. Старое имя осталось только в исторических отчётах.

## 5. `docs/DEPLOY.md` §6

Окно описано точно. Старый код на схеме 0022 отвечает 409 на повтор «Не отправлять» даже
последовательный, потому что проверяет статус только под блокировкой. Данные не страдают, новый
код отвечает 204. Окно — минуты, и выкладка кода сразу за миграцией уже требуется. MINOR-R3-1 закрыт.

## 6. Сверка с ТЗ (затронутые места)

| Требование | Где | Статус |
| --- | --- | --- |
| ФТ-08, §2 п.2: «Не отправлять» — черновик не уходит; повтор — 204 (контракт `rejectDraft`) | `repositories/drafts.py:218-243`; `test_0022_r3_a8.py:465`, `test_repeat_reject_204_and_reject_after_leave_404` | ✅ |
| §4.5 п.2, §6.1, §9.2: черновик принадлежит текущей паре, прежняя не видна | `texts.py:294-323`, `drafts.py:40`; `test_drafts_couple.py:401` | ✅ |
| §4.5 п.3: удаление аккаунта, пока шла модель — черновика нет, 401 (контракт `createDraft`: 401) | `ai/drafts.py:246-252`; `test_0022_r3_a8.py:254,276` | ⚠️ после фиксации удаления — 401; пока удаление идёт — 500 (MINOR-R4-1) |
| §9.1 п.5: тексты не попадают в журналы | `make_engine(hide_parameters=True)`; новый код ничего не пишет в журнал | ✅ |
| Сверх ТЗ | — | нет |

## Замечания

[MINOR] MINOR-R4-1 `backend/app/ai/drafts.py:246` (и `backend/app/repositories/texts.py:348-362`).
A8-0022-4 закрыт только для удаления, зафиксированного до INSERT. Если `app_delete_account` ещё
идёт, пока создаётся черновик, `drafts_insert` пропускает строку по снимку, а проверка FK после
ожидания даёт 23503. Это не 42501, поэтому вместо 401 получается необработанное исключение (500).
Воспроизведено зондом A6 (результат `RESULT 23503 ForeignKeyViolationError`). Данные не страдают.
Ожидание: 401 `owner_gone` и в этом окне (ТЗ §4.5 п.3; контракт `createDraft` — 401; A8-0022-4;
так же устроены функции 0005, у которых FOR KEY SHARE строки пользователя ждёт удаление).
Вариант исправления: в `create_draft` до INSERT выполнить
`SELECT 1 FROM users WHERE id = :u AND deleted_at IS NULL FOR KEY SHARE`; нет строки → отдельное
исключение «владелец удалён» → `owner_gone`. Тогда INSERT дождётся удаления и не пройдёт ни RLS,
ни FK. Ещё один вариант — переводить в `owner_gone` и 23503 по `agent_id`, но это шире. Нужен тест
с удалением, которое держится открытым (паттерн `holder` из `test_account_delete.py`). Блокером не
считаю: окно — время транзакции удаления (миллисекунды), а исход — отказ без записи.

BLOCKER, MAJOR — нет.

ВЕРДИКТ: ПРИНЯТО
