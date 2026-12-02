# A8: проверка АР-60 (флаг `FEELINGS_HELP_CONTACTS_UNVERIFIED_ACK`)

Ветка `claude/nifty-maxwell-7geamm`, коммит `669e0a4` (A2). Записи: DECISIONS АР-60, BACKLOG Б-109, Б-110.
Отчёт ревьювера: `docs/reviews/ar60-review.md`.

Окружение: кластер 5432 (trust), свежая база `feelings_test_a8w` с `vector`. Для мутаций отдельная база
`feelings_test_a8w_mut`. Полный прогон backend шёл на чистой копии `HEAD` (`git archive HEAD`) с
добавленным файлом A8. Причина: пока шла проверка, в рабочем дереве появились чужие незакоммиченные
правки (`backend/app/ai/drafts.py`, `api/drafts.py`, `repositories/drafts.py`, `repositories/texts.py`,
`tests/test_0022_r4_a8.py`, `test_drafts_owner_gone.py`, `docs/BACKLOG.md`). К АР-60 они не относятся,
и я их не трогал. Продуктовый код не менял. Добавлен только `backend/tests/test_help_contacts_waiver_a8.py`
(168 тестов). Ничего не закоммичено.

## make lint / make test

| Команда | Результат |
| --- | --- |
| `make lint` (рабочее дерево с файлом A8) | код 0: ruff `All checks passed!`, mypy `Success: no issues found in 98 source files`, eslint + tsc, «Типы API соответствуют api/openapi.yaml.» |
| `pytest test_help_contacts_waiver.py` (A2) | `61 passed` |
| `test_help_contacts_waiver.py test_chat_api*.py test_deploy*.py test_local_tunnel*.py` с `FEELINGS_TEST_CADDY`, `FEELINGS_TEST_SSH`, `FEELINGS_TEST_REQUIRE_CADDY=1` | `484 passed`, пропусков нет |
| `test_help_contacts_waiver_a8.py` + `test_help_contacts_waiver.py` | `227 passed, 2 xfailed` (оба xfail строгие: D1, D2) |
| `ruff check` / `ruff format --check` / `mypy` для файла A8 | чисто |
| backend целиком, свежая `feelings_test_a8w`, копия `HEAD` + файл A8, с caddy/ssh | `1 failed, 7244 passed, 2 skipped, 18 xfailed, 1 error in 960s`. Оба сбоя не связаны с АР-60, разбор ниже |
| frontend (`npm test`) | `75 files, 1841 passed` |

Разбор двух сбоев полного прогона. Одновременно на том же кластере шёл чужой pytest (база
`feelings_test_a8d`, 6 подключений).
- `test_vector_search_db.py::test_memory_search_on_10k_rows_uses_hnsw_and_falls_back`: планировщик выбрал
  bitmap scan, а не HNSW. При повторном отдельном запуске тест прошёл.
- `test_login_roles_a8.py` — ошибка при teardown: `snapshot()` общих ролей `feelings_*` отличается хешем
  пароля. Роли общие для кластера, параллельный прогон меняет их пароль (conftest: `ALTER ROLE ... PASSWORD`).
  Повтор при работающем чужом прогоне — снова 1 error, но на другом параметре. Это помеха от одновременных
  прогонов, а не дефект АР-60. Повторить, когда кластер свободен.

Сообщение A0 «7 тестов падают с `FEELINGS_ADMIN_TOKEN_SHA256 must be comma-separated SHA-256 hex`»
относится к промежуточной версии файла A8. В ней `_write_env` заполнял пустые поля шаблона заглушкой
`x*40`, в том числе `FEELINGS_ADMIN_TOKEN_SHA256`. Исправлено до сдачи: теперь передаётся явное
`FEELINGS_ADMIN_TOKEN_SHA256=""` (админ-API закрыт). Текущая версия в рабочем дереве совпадает с той, что
прошла полный прогон (`diff` пустой). Группа compose/точка входа: `12 passed`.

## Критерий → тест/команда → результат

| Критерий (АР-60) | ТЗ / решение | Тест / команда | Результат |
| --- | --- | --- | --- |
| Флаг действует только при `FEELINGS_ENV=staging`, в prod — отказ старта | АР-60, АР-33; ТЗ §9.3, принцип 7 | A2: `test_flag_outside_staging_refused`, `test_lifespan_refused`. A8: `test_flag_truthy_values`, `test_flag_name_any_case_outside_staging_refused`, `test_flag_from_dotenv_file_outside_staging_refused` | passed |
| Все способы задать флаг: имя в любом регистре (pydantic-settings без учёта регистра); имя с пробелом, без префикса, с опечаткой — не флаг (в staging остаётся отказ АР-33) | АР-60 | `test_flag_name_any_case_*`, `test_flag_name_misspelled_is_not_the_flag` (6 вариантов) | passed |
| Значения `1/yes/on/TRUE/t/Y/…` — включено; `false/0/no/off/f/n` — выключено; пустое, `" true"`, `"true "`, `"\ttrue"`, `"true\n"`, `"１"`, `да`, `вкл`, `2` — ошибка настройки (отказ старта) | АР-60 | `test_flag_truthy_values` (10), `test_flag_falsy_values_keep_ar33` (8), `test_flag_invalid_values_refuse_settings` (11) | passed |
| `FEELINGS_ENV` — двойники staging: регистр, пробелы, `\t`, кириллические «а» и «ѕ», латинская «ɡ», пробел нулевой ширины, полноширинные буквы, `staging-pc`, `staging,production` — флаг отклоняется, нормализации нет | АР-60 | `test_lookalike_env_from_environment_refused` (12 × проверенный/непроверенный) | passed |
| Настоящий процесс API (`python -m uvicorn app.main:app`, пустой рабочий каталог): `production`/`prod`/без FEELINGS_ENV + флаг (`true`/`yes`/`1`) + непроверенный список — отказ, код ≠ 0 | АР-60, АР-33 | `test_process_production_with_flag_unverified_refused` (9) | passed |
| То же с проверенным списком (копия `app/`, `verified_by_operator: true`) — отказ; без флага — старт без предупреждений АР-60 | АР-60 | `test_process_production_with_flag_verified_refused`, `test_process_production_verified_without_flag_starts` | passed |
| Процесс: production без флага, список не проверен — отказ АР-33, как раньше | АР-33 | `test_process_production_unverified_without_flag_refused` | passed |
| Процесс: staging + флаг (`true/1/yes/on/TRUE`) — старт; в журнале одно предупреждение; по HTTP `GET /help/contacts` = `help_contacts()`, только 112, `no-store` | АР-60; ФТ-17 | `test_process_staging_with_flag_starts_one_warning_same_list` (5), `test_process_staging_lowercase_flag_name_also_works` | passed |
| Процесс: двойники staging + флаг; staging + флаг `""`/`" true"`/`"true "` — отказ | АР-60 | `test_process_lookalike_env_with_flag_refused` (5), `test_process_staging_invalid_flag_value_refused` (3) | passed |
| Флаг из `.env` рабочего каталога при production — отказ; строчное имя при production — отказ | АР-60 | `test_process_dotenv_in_cwd_with_flag_production_refused`, `test_process_lowercase_flag_name_production_refused` | passed |
| Точка входа стенда (`env-guard`) + окружение `api` из `docker compose config` для ПК: production + флаг — точка входа пропускает, API отказывает; `dev/local/test/Staging` — код 64; staging + флаг — старт, одно предупреждение, 112 | АР-60, АР-59; DEPLOY §12 | `test_pc_production_with_flag_passes_guard_but_api_refuses`, `test_pc_non_stand_env_stopped_by_entrypoint` (4), `test_pc_staging_with_flag_starts_through_entrypoint` | passed |
| ПК: строку флага удалили (Б-109), имя строчными буквами, пустое значение — api получает `false`, отказ АР-33 | АР-60, Б-109 | `test_pc_without_effective_flag_refused_ar33` (3) | passed |
| Стенд: флаг в `.env` стенда (обычное и строчное имя), staging и production — ни один сервис его не получает; процесс через точку входа — отказ АР-33 | АР-60 («только `.env` ПК») | `test_stand_flag_in_dotenv_does_not_reach_api` (2), `test_stand_compose_has_no_env_file`, `test_backend_image_excludes_dotenv` | passed |
| Проверку контактов делает только старт API, а флаг передаётся только api | АР-60 | `test_only_api_checks_help_contacts`; A2 `test_merged_compose_flag_reaches_only_pc_api` | passed |
| С флагом не меняется событие `crisis` чата (классификатор `self_harm`/`violence`, staging + флаг): контакты = `help_contacts()` = `GET /help/contacts`, 112, полей `verified_by_operator`/`note` нет | АР-60 («кризисный протокол не меняется»); ТЗ §9.3; ФТ-17; Б-110 | `test_chat_crisis_event_with_flag_unchanged` (2), `test_help_contacts_with_flag_equals_without` | passed |
| Журнал: на каждый запуск одно WARNING (не ERROR) без телефонов, названий, описаний, пометки и аргументов | АР-60; CLAUDE.md (журналы без текстов) | `test_repeated_checks_one_warning_each_without_contacts`; процессные тесты (`_assert_no_list_content` по всему выводу) | passed |
| Start-Local.ps1 (pwsh нет, разбор по тексту и модель): литералы `-match '^(?i:1\|on\|t\|true\|y\|yes)$'`, `-cne 'staging'`, `Read-DotEnv` с `Trim()` и `@{}`; набор истинных значений совпадает с сервером; флаг вне staging — `exit 2` до проверки списка, даже если список проверен | АР-60 | `test_ps_regex_literal_matches_model`, `test_ps_truthy_set_equals_server` (21), `test_ps_guard_rejects_flag_with_verified_list_outside_staging` | passed |
| Инвариант для 11 вариантов `.env` ПК (пробелы, кавычки, комментарий, `export`, двойной FEELINGS_ENV, строчные двойники, кириллица): ни скрипт, ни API (через настоящий `docker compose config`) не допускают непроверенный список вне точного staging | АР-60 | `test_ps_and_api_never_open_unverified_outside_staging` (22) | passed |
| Решение скрипта совпадает с решением API | АР-60 | `test_ps_decision_agrees_with_api` | 4 passed, 1 strict xfail (D2) |

## Мутационная проверка (копия `HEAD` в scratchpad)

| Мутант `app/help.py` | Упавших тестов A2 (`test_help_contacts_waiver.py`) | Упавших тестов A8 | Итог |
| --- | --- | --- | --- |
| M1: флаг разрешён и в production — `settings.env not in (UNVERIFIED_ACK_ENV, "production")` | 3 (`test_flag_outside_staging_refused[*-production]` ×2, `test_lifespan_refused[production-true]`) | 31 (в т. ч. процессные под production, через точку входа ПК, инвариант Start-Local/compose) | убит. Прогон также включал `test_local_tunnel.py`, `test_deploy*.py`: 37 failed; ещё 3 падения — артефакт копии без `.git`, на немутированной копии они тоже падали и прошли после `git init` |
| M2: нормализация окружения — `.strip().lower()` перед сравнением | 8 | 12 | убит |

Тесты A2 ловят M1 лишь тремя тестами, и только для `production`. Тесты A8 закрывают процесс, точку
входа, compose, значения из `.env` и двойники.

## Дефекты

- [MINOR] A8-АР60-D1. `backend/app/config.py:12` (`SettingsConfigDict` без `case_sensitive=True`) и
  `backend/app/help.py:81`. В окружении процесса `FEELINGS_ENV=production`, а после неё есть строчная
  `feelings_env=staging`. pydantic-settings берёт последнюю, и приложение видит `staging`: флаг действует,
  непроверенный список допускается. Точка входа `env-guard` и операторские скрипты смотрят только на
  `$FEELINGS_ENV` и видят production. Это противоречит формулировке АР-60 «в `prod` флаг не действует».
  В комплекте стенда путь закрыт: `environment` задан явным списком, `env_file:` нет, `.env` в образ не
  попадает. Поэтому дефект только для запуска процесса вне compose. Строгий xfail:
  `test_upper_feelings_env_production_wins_over_lowercase_twin[upper-production-then-lower-staging]`.
  Ожидание: `case_sensitive=True` в `Settings` либо отказ старта, если в окружении есть `FEELINGS_ENV` в
  разных регистрах.
- [MINOR] A8-АР60-D2. `infra/tunnel/pc/_Common.ps1:26` (`$values = @{}`, ключи без учёта регистра)
  против `docker-compose.tunnel.yml` (подстановка с учётом регистра). При строчном имени
  `feelings_help_contacts_unverified_ack=true` в `.env` ПК Start-Local выводит «Запуск разрешён временно»,
  а compose передаёт api `false`. API не стартует по АР-33, и скрипт этого не предупредил. Расхождение
  в безопасную сторону, страдает только понятность. Строгий xfail: `test_ps_decision_agrees_with_api[lowercase-flag]`.
  Ожидание: `Read-DotEnv` в `[ordered]`/`New-Object Collections.Hashtable` с учётом регистра, или
  предупреждение о ключе не в верхнем регистре. Дополняет MINOR-4 ревью (кавычки).
- Для сведения, не дефекты. Другие расхождения скрипта и compose тоже ведут к отказу, они покрыты
  инвариантом: кавычки, комментарий после значения, `export`, кавычки вокруг `staging`, второй
  `FEELINGS_ENV` в конце файла. Ещё одно: если флаг включён и список проверен, staging стартует с
  предупреждением «флаг не нужен». Так и задумано (A2), тест `test_staging_verified_with_flag_warns_flag_not_needed`.

BLOCKER и MAJOR нет. Ни один из дефектов не открывает запуск с непроверенным списком в продуктиве через
комплект стенда или ПК.

## Сверка с ТЗ

Проверено против DECISIONS АР-60 (флаг только в staging, только `.env` ПК; ответы клиенту и кризисный
протокол без изменений; Б-109 — снять до 4.7), АР-33 (без флага прежний отказ), ТЗ §9.3 и принципа 7
(контакты помощи в кризисном ответе; 112 на месте в `GET /help/contacts` и событии `crisis`), ФТ-17
(раздел «Помощь», публичный путь). Отступление от АР-33 оформлено решением оператора. D1 сужает
отступление в редком случае запуска вне compose: решение — у A0/A2.

ВЕРДИКТ: ПРИНЯТО
