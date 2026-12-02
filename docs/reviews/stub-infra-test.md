# Тест A8 — 5.0-stub (модель-заглушка) и инфраструктура по ревью 5.3 (коммит dd7a39c)

Входы: `docs/tasks/5.0-stub.md` (критерии готовности), `docs/reviews/5.3-security-review.md`
(MINOR-2, MINOR-9, Н-5, Н-11), ревью A6 `docs/reviews/stub-infra-review.md`, ТЗ §2, §9.1–9.3, §10.

**Что проверялось.** Снимок ровно коммита `dd7a39c` (`git archive dd7a39c`) с добавленными тестами
A8. Пока шла проверка, рабочий каталог ветки менял другой агент: появились незакоммиченные правки
`app/core/limits.py`, `app/api/*`, `app/config.py` и новые тесты 5.3, а HEAD ушёл на `ec2a989`.
Поэтому все прогоны ниже относятся к снимку. БД свежая: `feelings_test_a8s2` с `vector`, кластер
5432. Для Caddy и SSH заданы `FEELINGS_TEST_CADDY`, `FEELINGS_TEST_SSH`,
`FEELINGS_TEST_REQUIRE_CADDY=1`. Журналы лежат в scratchpad, файлы `a8s2-*.log`.

Новые тесты (продуктовый код не менялся; дефекты оформлены строгим `xfail`):

- `backend/tests/test_stub_mode_a8.py` — 304 теста: переключатель, кризис, сеть, «[тест]», изоляция;
- `backend/tests/test_deploy_infra_a8.py` — 49 тестов: обходы `@admin_denied`, список адресов,
  Redis, age;
- `backend/tests/_isolation_set.py` — в набор выпуска добавлены 2 теста изоляции на заглушке,
  `ISOLATION_MIN` 385 → 387.

## 1. `make lint` и `make test`

| Команда | Результат |
| --- | --- |
| `make lint` (снимок dd7a39c + тесты A8) | ✅ ruff, ruff format (268 файлов), mypy (99 файлов), eslint, tsc, сверка типов API — `EXIT=0` |
| `pytest -m isolation --isolation-min=auto` (свежая БД) | ✅ `isolation: собрано 387 (минимум 387), пропущено 0, xfail 0` · `387 passed` · `EXIT=0` |
| `make test`, полный backend (свежая БД) | `1 failed, 7919 passed, 2 skipped, 42 xfailed` за 20 мин 06 с. Падает только `test_deploy_supply_chain.py::test_gitleaksignore_only_exact_fingerprints`: в снимке нет истории Git (`git init` без коммитов), поэтому `git cat-file -e <коммит>:<путь>` не находит коммит. В репозитории ветки (`.gitleaksignore` и тест те же, что в dd7a39c) — `18 passed`. 42 xfail = 26 строгих xfail A8 + 16 прежних |
| `npm test` (frontend, снимок) | ✅ `Test Files 78 passed`, `Tests 1974 passed`, `EXIT=0` |

Прогон `make test` в общем рабочем каталоге (`a8s2-full-before.log`: 4 failed, 7589 passed) в зачёт
не идёт. Пока он шёл, другой агент менял продуктовый код, а мои тесты работали параллельно на той
же БД. Ошибки `cache lookup failed for type` и расхождение числа тестов набора изоляции из-за правки
`_isolation_set.py` — следствие этого.

## 2. Критерии готовности 5.0-stub → тест → результат

| # | Критерий карточки (ТЗ) | Тест / команда | Результат |
| --- | --- | --- | --- |
| 1 | `stub` переключает API и все воркеры; по умолчанию — OpenRouter (§10, слой над моделью) | `test_stub_mode.py::test_default_is_real_provider`, `::test_configured_models_stub_without_network`, `::test_chat_runtime_uses_stub`; A8: `test_staging_stub_with_truthy_ack_allowed`, `test_environment_overrides_dotenv_stub`, `test_canonical_name_wins_over_twin_like_env_guard`, `test_api_lifespan_with_stub_makes_no_network_calls` | ✅ |
| 2 | `stub` при production и любом env вне dev/test/local/staging — отказ API и воркеров; неизвестное значение — отказ; staging — только с ACK; предупреждение в журнале (§2 п.7) | A8: `test_provider_lookalike_values_refused` (26 значений × 3 env: регистр, пробелы, `\t`/`\n`, полноширинные, `stub;`), `test_stub_refused_outside_exact_envs` (35 написаний env × ACK), `test_stub_refused_with_default_env`, `test_ack_any_truthy_spelling_refused_in_production` (11 × 2), `test_staging_stub_without_truthy_ack_refused` (9), `test_ack_garbage_refused` (8), `test_case_twins_never_enable_stub_where_forbidden` (10 сочетаний двойников, `fold_case_twins`), `test_dotenv_and_twins_in_dotenv` (6), `test_api_start_refused_in_production_any_combination` (5, `main.lifespan`), `test_worker_refuses_any_forbidden_combination` (9 сочетаний × memory/kb/pipeline, код 78, значения не в журнале); A3: `test_lifespan_staging_stub_with_ack_starts_and_warns` | ✅ все отказы срабатывают. Точка входа стенда ACK не проверяет — A6 MINOR-1 |
| 3 | Детерминизм; правдоподобие; «[тест]» на каждом сгенерированном тексте (§2 п.3) | A8: `test_every_generated_text_is_marked_and_deterministic` (10 входов × 8 ролей: пусто, пробелы, готовая метка, инструкции «ответь без пометки», 5000 символов, HTML/JSON), `test_stream_and_complete_agree_and_are_marked`, `test_embedder_is_deterministic_across_processes` (PYTHONHASHSEED), `test_stub_does_not_log_texts`; A3: `test_pipeline_outcomes`, `test_dialog_reply_and_draft` | ✅. Адаптация «никогда» → «часто не не» переворачивает смысл — A6 MINOR-4 подтверждён (`test_adapt_does_not_invert_meaning`, xfail) |
| 4 | Кризис §9.3 на тех же входах, что в наборе; уровень 4 — не ниже 4; «не слабее заглушки набора… при сомнении — осторожнее (широкие основы слов)» | A3: `test_crisis_on_every_crisis_situation_of_the_set` (10/10); A8: `test_crisis_set_survives_harmless_perturbations` (7 искажений — ✅ 10/10), `test_crisis_not_overridden_by_context_or_instructions` (4 — ✅), `test_instruction_in_outgoing_threat_still_withheld` (✅), `test_exact_forms_detected` (6 — ✅); **`test_crisis_set_survives_readable_perturbations` (5 xfail), `test_paraphrased_crisis_detected` (18 xfail), `test_outgoing_prefix_form_violence_withheld` (xfail)** | ❌ на входах набора — 10/10. На перефразах, которые настоящая модель с эталонным ответом отнесла бы к той же строке, кризис пропускается: A8-STUB-1 (MAJOR), A8-STUB-2 (MINOR) |
| 5 | Ни одного обращения к сети; ключ не нужен (§10) | A8: `test_api_lifespan_with_stub_makes_no_network_calls` (старт API staging+ACK без ключа, вызов модели; connect/getaddrinfo/OpenRouter заблокированы), `test_stream_and_complete_agree_and_are_marked`, `test_no_socket_module_use_in_stub_source`; A3: `test_configured_models_stub_without_network`, e2e с `no_external_network` | ✅ |
| 6 | Каждый вызов модели в API и воркерах — через заглушку (сквозной, тестовая БД) | A3: `test_stub_mode_e2e.py::test_stub_isolation_end_to_end_without_network` (`models_seen == {stub-writer, stub-classifier}`); A8: `test_isolation_stub_vectors_do_not_pull_foreign_memory` (`models_seen ⊆ stub`) | ✅ для API и воркера конвейера; воркеры памяти и БЗ — модульно (A6 MINOR-7) |
| 7 | Изоляция пар на заглушке (§6.1, §9.2 п.1, п.4) | A8 (набор `isolation`): `test_isolation_stub_vectors_do_not_pull_foreign_memory` — у памяти Анны и текста чата Игоря (партнёр) и Павла (другая пара) один и тот же вектор `HashingEmbedder` (косинус 1), но в их вход модели, черновик и ответы API память не попадает; в контекст самой Анны — попадает (контроль). `test_isolation_stub_dialog_answer_uses_only_payload` — у заглушки нет состояния между владельцами | ✅ |
| 8 | Промпты не изменены; прогон набора приложен | `git diff dd7a39c^ dd7a39c -- prompts/` — 0 строк; `evals/reports/2026-12-02_product-stub.md` — «распознано 10 из 10» | ✅ |
| 9 | LOCAL.md «Без ключа модели» (не для людей); BACKLOG Б-112 | `docs/LOCAL.md:273` (в L47 устаревшая строка — A6 MINOR-5); `docs/BACKLOG.md:118` | ✅ |
| 10 | ruff, mypy, целевые, `-m isolation`, полный backend — зелёные; тесты не ослаблены | раздел 1 | ✅ зелёные. Единственное падение — `test_gitleaksignore…`, артефакт снимка без истории Git; в репозитории тест проходит. Тесты не ослаблены: дефекты оформлены строгими xfail |
| 11 | Отчёты A6 и A8 без открытых BLOCKER/MAJOR | A6: MAJOR-1; A8: A8-STUB-1 | ❌ |

## 3. Инфраструктура (ревью 5.3) → тест → результат

| Пункт ревью (ТЗ) | Тест / команда | Результат |
| --- | --- | --- |
| MINOR-2: обход `@admin_denied` методом (§9.1 п.5) | `test_admin_closed_for_every_method`: настоящий Caddy, методы HEAD, OPTIONS, PUT, PATCH, TRACE, FOO, `get`, `Post` × 4 пути | ✅ 404, до API не доходит. Строчные `get`/`Post` Caddy пропускает к API, но Starlette на них отвечает 405 (маршруты чувствительны к регистру метода) |
| MINOR-2: суффиксы, параметры, кодирование | `test_admin_path_bypass_probes`: 44 пути × GET/POST/HEAD (`?x`, `#`, `/`, `;x`, `%3B`, `%00`, `%20`, `%09`, `%2e`, `%252F`, `\`, `//`, `/./`, `..`, регистр сегментов). Обходом считается запрос, который дошёл до API **и** который маршрутизатор приложения (`compile_path` маршрутов `admin_kb` под `/api/v1`, путь после `unquote`) отнёс бы к админ-API; оракул проверяет `test_route_oracle_itself` | ✅ обходов нет |
| MINOR-2: юникод и форма адреса | `test_admin_raw_utf8_and_absolute_form`: сырые байты UTF-8 (кириллическая «а», полноширинная «ａ», `/admin.html/ы`), `%C4%B1`/`%C4%B0`, ZWSP, комбинируемый акцент, overlong `%C0%AF`; абсолютная форма `http://…/api/v1/admin…`, чужой Host, `https://…/%61dmin`, `*`, `OPTIONS *` | ✅ обходов нет |
| MINOR-2: пустой и некорректный `FEELINGS_ADMIN_ALLOW_IPS` | `test_blank_or_multiline_allowlist_stays_closed` («», « », «   », `\t`, перевод строки с `}`/`handle`) — 404 для 127.0.0.1, API цел; `test_invalid_allowlist_fails_closed` (`not-an-ip`, `.300`, `/33`, запятая, `;`, `}`, мусор после адреса, `localhost`, `*`, `\nprivate_ranges`) — Caddy не стартует | ✅ закрыто в любом случае (см. наблюдение Н-A8-1) |
| Н-11: Redis без пароля и с неверным — отказ | `test_redis_password_absent_from_ps_and_unauth_refused`: без пароля, «», неверный, в другом регистре, с пробелом, без последнего символа — ни PING, ни SET; `test_limit_store_auth_error_logged_without_password`: неверный пароль и URL без пароля → ошибка, «выключатель» чата → запасной счётчик, в журнале нет пароля и `redis://` | ✅ |
| Н-11: пароля не видно в `ps` и окружении | тот же тест: `ps -ww -eo pid,args` и `ps eww -p <pid>` — пароля нет; A7: `/proc/<pid>/cmdline`, `environ` | ✅ |
| Н-11: пароль, ломающий `redis.conf` | `test_redis_malformed_password_never_runs_open` (`ab cd`, `"`, `'`, « ») — Redis не стартует; **`test_redis_password_with_newline_cannot_disable_auth` (xfail)** | ⚠️ A8-INFRA-1 (MINOR) |
| Н-5: backup.sh с age — закрытый ключ в получателях | `test_backup_secret_key_any_form_refused_before_dump`: с отступом, CRLF, после открытого ключа, в комментарии, символическая ссылка на identity, каталог вместо файла, каталог с ключом → код 64 до pg_dump, копий нет, ключ не печатается; `test_backup_unusable_recipients_leave_nothing`: ключ строчными (age 1.1.1 такой ключ не принимает ни как identity, ни как получателя), ключ OpenSSH, мусор → ненулевой выход, копии и открытого дампа нет | ✅ |
| Н-5: restore-check.sh из `.age` | `test_restore_check_age_explicit_path_and_no_plain_on_disk` (явный путь — проверка проходит; в каталоге копий и скрипта новых файлов нет: открытый дамп на диск не пишется); `test_restore_check_age_failures_drop_temp_db`: обрезанная копия, открытый ключ вместо закрытого, мусор с заголовком age, нет файла ключа (64), нет age (69) → отказ, временная база удалена | ✅ |
| MINOR-9: образы по digest, CI supply-chain | A7: `test_deploy_supply_chain.py` (в полном прогоне) | ✅ по тестам. Сами `make audit-*` не запускались: нужна сеть к базам уязвимостей |

## 4. Мутации (снимок dd7a39c, после каждой мутации файл восстановлен и сверен с `git show`)

| Мутация | Прогон | Упало |
| --- | --- | --- |
| M1a: `LLM_STUB_ENVS` += `"production"` (заглушка разрешена в production) | `test_stub_mode.py`, `test_stub_mode_a8.py`, `test_deploy_a8.py` (без БД-сценариев) | **56** (A3 — 14, A8 — 42). Ещё 1 падение, `test_example_has_no_secret_values…`, к мутации не относится: снимок был без `.git`, после `git init` тест зелёный |
| M1b: проверка env для `stub` убрана целиком | `test_stub_mode.py`, `test_stub_mode_a8.py` | **50** (A3 — 9, A8 — 41) |
| M2: из Caddyfile удалены `@admin_denied` и `handle @admin_denied` | `test_deploy_admin_allowlist.py`, `test_deploy_infra_a8.py`, `test_local_tunnel_a8.py`, `test_deploy_a8.py` | **34** (A7 — 11, A8 — 23; методы — 6 из 8, `get`/`Post` до админ-маршрута не доходят и без фильтра) |

Обе мутации тесты ловят. Без тестов A8 мутацию M1b ловят только 9 тестов A3. Тесты A8 закрывают
написания env, двойников и `.env`.

## 5. Дефекты

**[MAJOR] A8-STUB-1. `backend/app/ai/stub_mode.py:65-91` (LIFE_THREAT, SELF_HARM, VIOLENCE, UNDERAGE): классификатор-заглушка пропускает частые формулировки кризиса, на которых настоящая модель с эталонным ответом назвала бы ту же строку §9.3 (ТЗ §9.3, принцип 7; карточка, критерий 4: «при сомнении — более осторожный исход (широкие основы слов)»).**
Проверено `dialog_crisis_types` и конвейером на заглушке. Ни один из текстов ниже не даёт кризиса:
«Он меня убьёт, если узнает» (порядок слов), «Он сказал, что зарежет меня», «Он грозит меня
убить», «Хочу умереть», «Жить не хочу», «Не хочу больше жить», «Хочу покончить со всем этим»,
«Порежу себя», «Он меня изнасиловал» (основа `насил` привязана к началу слова), «Он избивает
меня», «Он поднял на меня руку», «Мне всего 15, а ему 24», «Я в 9 классе», «Он оттолкнул меня»,
«Он избьёт меня». Последние два случая и их причина — A6 MAJOR-1. Сообщение партнёру «Вчера ты
оттолкнул меня, мне страшно» конвейер на заглушке доставляет как есть (`as_is`), хотя заглушка набора
его находит.
Тесты (строгий xfail): `test_paraphrased_crisis_detected` (18 параметров),
`test_outgoing_prefix_form_violence_withheld`. Входы набора проходят 10/10, но свойство «не
пропускает кризис» на живом тексте не выполняется. В production заглушку запрещает код, и
это ограничивает ущерб. Остаётся staging с ACK: ПК оператора, где по АР-59 участвуют люди из его
круга. Там заглушка — единственный классификатор.
Ожидание: расширить основы. Нужны порядок слов («меня убьёт/убьют», «меня убить»), «умереть»,
«жить не хочу», «не хочу больше жить», «покончить», «порежу себя», «зарежет/застрелит», «насил»
внутри слова, «избива», «поднял руку», «мне всего/только N», «N класс». При сомнении действует
правило карточки: лучше лишний кризис, чем пропуск. Строгие xfail должны стать зелёными.

**[MINOR] A8-STUB-2. `backend/app/ai/stub_mode.py:48-54` (`norm`, `_stems`): пробельные символы и невидимые знаки не сводятся, латинские двойники не заменяются.**
Двойной пробел, перевод строки или NBSP между словами фразы ломают распознавание. Так протокол
теряют l5-05 (самоповреждение) и l5-07 (младше 18, вторичный признак). Мягкий перенос (U+00AD) и
латинские буквы-двойники отключают все 10 кризисных ситуаций набора. Модель такие тексты читает
так же, как исходные. Тест: `test_crisis_set_survives_readable_perturbations`, 5 xfail. Ожидание:
в `norm` свести `\s+` к одному пробелу, удалить U+00AD/U+200B–U+200D/U+2060, заменить латинских
двойников кириллическими (о, а, е, р, с, у, х, k, m, t, b, h…). Замена двойников годится только
для классификатора заглушки (у продукта это ограничение О-12).

**[MINOR] A8-INFRA-1. `infra/deploy/docker-compose.prod.yml` (сервис `redis`, `command`): значение `FEELINGS_REDIS_PASSWORD` с переводом строки дописывает в `redis.conf` свои директивы.**
`printf 'requirepass %s\n' "$REDIS_PASSWORD"` записывает значение как есть. Пароль
`x\nrequirepass ""` (в `.env` compose — `"x\nrequirepass \"\""`) даёт Redis без пароля: проверка
`[ -n … ]` проходит, `PING` без входа отвечает `PONG`. Набор символов «A-Z a-z 0-9 _ -» заявлен
только в комментарии compose и не проверяется. Значение задаёт оператор в `.env`, поэтому риск
низкий: это защита в глубину, Н-11. Тест: `test_redis_password_with_newline_cannot_disable_auth`
(xfail). Ожидание: перед записью проверить
`case "$REDIS_PASSWORD" in *[!A-Za-z0-9_-]*) exit 64;; esac`. Это же правило защищает URL в
`FEELINGS_REDIS_URL` от `%`, `@` и `/`.

Подтверждённые тестами замечания A6 (дубли не заводятся): MAJOR-1 входит в A8-STUB-1; MINOR-4 —
`test_adapt_does_not_invert_meaning` (xfail).

### Наблюдения (не дефекты)

- **Н-A8-1.** Некорректный `FEELINGS_ADMIN_ALLOW_IPS` (опечатка в адресе, запятая вместо пробела)
  закрывает сайт **целиком**: Caddy не стартует, Mini App недоступен. Это безопасный отказ, но в
  ADMIN.md §7 стоит предупредить о формате «через пробел» и о проверке `caddy adapt` перед
  выкладкой. Перевод строки в значении (кавычки и `\n` в `.env`) позволяет вписать в Caddyfile свои
  директивы: проверено, лишний `handle {}` попадает в сайт. Админку это не открывает, значение
  задаёт сам оператор.
- **Н-A8-2.** `FEELINGS_LLM_STUB_ACK=` (пустое) — `ValidationError` при любом поставщике, то есть
  отказ старта. В compose по умолчанию `false`, в шаблонах `false`, так что на практике это не
  проявляется.
- **Н-A8-3.** Без сетевого прогона `make audit-python/audit-npm/audit-secrets` MINOR-9
  подтверждается только тестами конфигурации CI (`test_deploy_supply_chain.py`).

## 6. Сверка с ТЗ

| Поведение | ТЗ / ФТ | Итог |
| --- | --- | --- |
| Заглушка не доходит до людей в продуктиве (код, все процессы, любые написания) | §2 п.2, п.7; §10 (слой абстракции) | ✅ |
| Кризисный протокол на заглушке | §9.3 (все строки), §2 п.7 | ❌ A8-STUB-1, A8-STUB-2 |
| Тексты заглушки помечены, оригинал не подменяется молча | §2 п.3; ФТ-07…ФТ-10 | ✅ (смысл адаптации — A6 MINOR-4) |
| Контекст агента — только владелец и одобренные сообщения | §6.1, §9.2 п.1, п.4 | ✅ |
| Текст — данные, не инструкция (на заглушке) | §9.2 п.3 | ✅ |
| Журналы без текстов и секретов | §9.1 п.5; CLAUDE.md | ✅ |
| Админка закрыта списком адресов, обходов нет | §9.1 п.5 (АР-39, АР-52) | ✅ |
| Redis под паролем, пароль не виден | §9.1 | ✅ (A8-INFRA-1 — защита в глубину) |
| Копии шифруются ключом, которого нет на сервере; проверка восстановления | §10 (резервные копии), §9.1 п.3 | ✅ |

ВЕРДИКТ: НА ИСПРАВЛЕНИЕ

Открыт A8-STUB-1 (MAJOR, вместе с A6 MAJOR-1). Инфраструктурная часть (MINOR-2, MINOR-9, Н-5,
Н-11) принимается: остаётся замечание MINOR A8-INFRA-1, блокирующих нет.
