# Проверка A8: запуск на ПК оператора через обратный SSH-туннель на VPS — раунд 1

Ветка `claude/nifty-maxwell-7geamm`, коммиты `ab8c99b`, `3adfdae` (`git diff fe0d111 3adfdae`).
Карточки `docs/tasks/NN.md` нет (набор по решению оператора), критерии — из задания A0, ТЗ §9, §10
и правил CLAUDE.md. Ревью A6 — `docs/reviews/local-tunnel-review-r1.md`.

Новый файл тестов: `backend/tests/test_local_tunnel_a8.py` — 28 функций, 82 случая
(78 passed + 2 strict xfail при наличии caddy/ssh; без них 2 случая caddy adapt пропускаются,
проверки ssh -G внутри параметризованного теста не выполняются). Продуктовый код и чужие тесты
не менялись. Данные выдуманные (203.0.113.0/24, 192.0.2.0/24).

## Окружение

| Что | Значение |
| --- | --- |
| PostgreSQL | кластер `/var/tmp/feelings-pgdata`, порт 5432, trust; свежая БД `feelings_test_a8t` + `CREATE EXTENSION vector` |
| docker CLI | Compose v5.7.1, демона нет — `docker compose config` работает |
| caddy | v2.10.0, собран через Go module proxy в scratchpad (`FEELINGS_TEST_CADDY` или PATH) |
| ssh | OpenSSH_9.6p1 (пакет Ubuntu `openssh-client`, распакован без установки; `FEELINGS_TEST_SSH`) — только `ssh -G`, без подключений |
| sh | dash (`/bin/sh`) — как `sh` в alpine по семантике POSIX |

## Итоги команд

| Команда | Результат |
| --- | --- |
| `make lint` (ruff check, ruff format --check, mypy app + evals, eslint, tsc, check-api-types) | чисто: `250 files already formatted`, `Success: no issues found in 98 source files`, `Типы API соответствуют api/openapi.yaml` |
| `ruff check` / `ruff format --check` / `mypy` для `test_local_tunnel_a8.py` | чисто |
| `pytest tests/test_local_tunnel.py tests/test_deploy*.py` (caddy в PATH) | **110 passed** (в т.ч. `test_vps_caddy_adapts` ×2 и `docker compose config` A7) |
| `pytest tests/test_local_tunnel_a8.py tests/test_local_tunnel.py` (caddy, ssh) | 112 passed, 2 xfailed (strict); без caddy в PATH 2 теста A7 пропускаются |
| `pytest -q` весь backend | **1 failed, 6916 passed, 4 skipped, 16 xfailed** (835 с). Упал `test_workers_a8.py::test_stop_releases_every_unsent_lease` — см. «Нестабильный тест» |
| `test_stop_releases_every_unsent_lease` отдельно ×5 | 5/5 passed |
| `npm test` (frontend) | 75 файлов, 1841 passed |

## Критерии → тест/команда → результат

| # | Критерий (источник) | Тест / команда | Результат |
| --- | --- | --- | --- |
| 1 | Эталон: ssh получает ровно ожидаемые аргументы, ни одного лишнего `-o/-L/-D/-g` (ТЗ §9) | `test_tunnel_reference_argv_exact` | ✅ |
| 2 | Пустые `VPS_SSH_PORT=`, `TUNNEL_USER=`, `TUNNEL_REMOTE_PORT=` → значения по умолчанию, не `127.0.0.1::…` | `test_tunnel_empty_optional_falls_back_to_default` ×3 | ✅ |
| 3 | `VPS_HOST` пуст или не задан → отказ, ssh не запускается | `test_tunnel_empty_or_unset_vps_host_refused` ×2 | ✅ |
| 4 | Пустой `known_hosts` (файл есть) и пустой ключ → код 78, ssh не запускается, копии ключа нет (строгая проверка ключа VPS) | `test_tunnel_empty_key_or_known_hosts_refused` ×2 | ✅ |
| 5 | Нет каталога ключа → 78; нет рабочего tmpfs → остановка до ssh | `test_tunnel_missing_key_dir_refused`, `test_tunnel_unwritable_workdir_stops_before_ssh` | ✅ |
| 6 | Пути ключа/рабочего каталога с пробелами — каждый одним аргументом, копия ключа 600 | `test_tunnel_paths_with_spaces` | ✅ |
| 7 | **Туннель не биндится не на 127.0.0.1 ни при каких значениях `.env`**: 21 враждебное значение `TUNNEL_REMOTE_PORT` (`0.0.0.0:…`, `*:…`, `[::]:…`, `localhost:…`, перевод строки + `-R…`, `-g`), `VPS_HOST` (`-oProxyCommand=…`, пробелы, `\n-g`), `TUNNEL_USER` (`-oRemoteForward=0.0.0.0:…`, `-gR…`, `-oGatewayPorts=yes`), `VPS_SSH_PORT` (`22 -g`, `-g`, `\n-R…`). Форма argv не меняется; единственный `-R` начинается с `127.0.0.1:`; `ssh -G` (OpenSSH 9.6) отвергает строку (`Bad remote forwarding specification`, `Bad port`, `hostname contains invalid characters`, usage) либо видит только `remoteforward [127.0.0.1]:…`, `gatewayports no`, без proxycommand/localforward | `test_tunnel_never_binds_beyond_loopback` ×21 | ✅ (ssh -G выполнялся) |
| 8 | Цель проброса — литерал compose `caddy:8080`, не из `.env`; нет `env_file` | `test_tunnel_target_not_taken_from_env_file` | ✅ |
| 9 | `caddy-http.sh` отказывает (78) на изменённом Caddyfile стенда: tls с пробелами/хвостовым пробелом, `tls internal`, tls дважды, список адресов сайта, пробел после `{`, вложенный `tls`, лишний сайт с `tls`, пустой файл; при отказе команда (`caddy run`) не запускается, временный `.src` удалён | `test_caddy_http_refuses_and_does_not_exec` ×9 | ✅ |
| 10 | `caddy-http.sh`: нет исходного файла / нет аргументов → ненулевой код без exec; при успехе — exec команды | `test_caddy_http_missing_source_or_args`, `test_caddy_http_execs_command_on_success` | ✅ |
| 11 | Итоговый Caddyfile ПК: `caddy adapt` → один сервер `:8080`, приложения `tls` нет, CSP на месте | `test_caddy_http_result_adapts_to_plain_http_8080` | ✅ (caddy 2.10.0) |
| 12 | `docker compose config` с враждебным `.env` (`TUNNEL_REMOTE_PORT=0.0.0.0:18080`, `TUNNEL_TARGET=0.0.0.0:5432`): порты только у caddy на 127.0.0.1; ни у кого `network_mode`/`expose`; postgres, redis, db-init, migrate, db-roles — только `data`; в `edge` только caddy, api, tunnel; `data` internal; окружение туннеля — ровно 5 переменных, цель `caddy:8080` | `test_merged_compose_hostile_env_keeps_loopback` | ✅ |
| 13 | Каталог ключа с пробелами (`C:/Users/Ivan Petrov/.feelings-tunnel`, `/tmp/a b/key`) → один bind-том, только чтение, `/run/tunnel` | `test_merged_compose_key_dir_with_spaces` ×2 | ✅ |
| 14 | Caddyfile в `VPS_TUNNEL_SETUP.md` и `infra/tunnel/vps/Caddyfile`: фильтр журнала идентичен (uri, headers delete, маски IP) | `test_doc_and_template_caddyfile_log_filter_identical` | ✅ |
| 15 | Оба Caddyfile: `issuer acme` с одним `dir` и `profile shortlived`, без `ca`; `reverse_proxy` только `127.0.0.1:18080`, `flush_interval -1`; `default_sni`; нет журнала доступа, `file_server`/`root`/прочих источников | `test_vps_caddyfile_static_rules` ×2 | ✅ |
| 16 | `caddy adapt` обоих Caddyfile (документ — с 203.0.113.10 и staging; шаблон — те же значения переменных) даёт одинаковый JSON, кроме явных `http_port/https_port` шаблона; один upstream `127.0.0.1:18080`; subjects `203.0.113.10`, issuer acme shortlived | `test_doc_and_template_caddyfile_adapt_equal` | ✅ (caddy 2.10.0) |
| 17 | Блок `Match User feelings-tunnel` в документе и шаблоне совпадает построчно; нет `PermitListen/PermitOpen any` | `test_doc_and_template_sshd_match_block_identical` | ✅ |
| 18 | Строка authorized_keys одинакова: `authorized_keys.example`, `VPS_TUNNEL_SETUP.md`, `New-TunnelKey.ps1` (порт по умолчанию 18080), `LOCAL.md` | `test_authorized_keys_line_same_everywhere` | ✅ |
| 19 | Нет реальных IPv4/IPv6, токенов бота, ключей OpenRouter, приватных ключей, настоящих ssh-ed25519 и отпечатков SHA256 в `infra/tunnel/**`, `docs/VPS_TUNNEL_SETUP.md` (у A7 не проверялся), `docs/LOCAL.md`, `gen_secrets.py` (CLAUDE.md «ключи только в env») | `test_no_real_ips_or_tokens` ×21 | ✅ |
| 20 | `.env.pc.example`: пусты все переменные из `GENERATORS` gen_secrets.py (список берётся из скрипта) и ручные секреты; ни одно значение не похоже на секрет | `test_pc_template_has_no_secret_values_by_generator_list` | ✅ |
| 21 | `gen_secrets.py` без `--example` — прежнее поведение: `.env` из `.env.prod.example` построчно (комментарии и непустые значения без изменений, ключи в том же порядке), 600, список ручных переменных | `test_gen_secrets_default_template_unchanged` | ✅ |
| 22 | `--example` при существующем `.env` не перезаписывает его и не меняет секреты | `test_gen_secrets_example_ignored_when_env_exists` | ✅ |
| 23 | Повторный запуск с шаблоном ПК идемпотентен (ни `.env`, ни пароль суперпользователя не меняются), секретов в выводе нет | `test_gen_secrets_pc_template_idempotent` | ✅ |
| 24 | Несуществующий шаблон → ненулевой код, `.env` не создаётся | `test_gen_secrets_missing_example_fails_without_env` | ✅ (см. Н-3) |
| 25 | `caddy adapt` шаблона VPS (prod и staging) | `test_local_tunnel.py::test_vps_caddy_adapts` ×2 (A7) | ✅ (caddy в PATH) |
| 26 | Подтверждение MAJOR-1 A6: переменные, которые `LOCAL.md` велит задать на VPS, Caddyfile из `VPS_TUNNEL_SETUP.md` не читает | `test_local_md_vps_variables_exist_in_vps_instruction_caddyfile` | ❌ strict xfail |
| 27 | Подтверждение MAJOR-2 A6: миграции в `Start-Local.ps1` — только по явному ключу/подтверждению и после резервной копии | `test_start_local_migrations_are_opt_in_with_backup` | ❌ strict xfail |

## Сверка с ТЗ

| Требование | Проверено | Статус |
| --- | --- | --- |
| ТЗ §9.1 п.3 — передача только по HTTPS | Внешний TLS только на VPS (критерии 15–16, 25); ПК не публикует портов наружу, Caddy ПК — только 127.0.0.1:8080 без TLS (11–13); путь VPS→ПК — SSH на loopback VPS (7) | ✅ |
| ТЗ §9.1 п.5, CLAUDE.md — журналы без текстов/токенов | Фильтр журнала VPS = стенда в документе и шаблоне (14, 16) | ✅ |
| CLAUDE.md — секреты только в `.env`, не в репозитории | 19, 20, 21–24 | ✅ |
| ТЗ §9 / §10 — изоляция БД | postgres/redis только во внутренней `data`, туннель только в `edge` (12) | ✅ |
| CLAUDE.md, RoadMap §4, АР-4 — миграции только с подтверждением оператора | 27 | ❌ (MAJOR-2 A6) |
| Решение оператора: `127.0.0.1:18080`, Caddy ≥ 2.10, `issuer acme {dir; profile shortlived}`, пользователь `feelings-tunnel` | 7, 15–18 | ✅ |

## Дефекты

- [MAJOR] (подтверждение MAJOR-1 A6) `docs/LOCAL.md` §2, §9 п.2, §10 управляет VPS через
  переменные `FEELINGS_PUBLIC_HOST`/`FEELINGS_ACME_DIR`/`CADDY_HTTP(S)_PORT`, а Caddyfile, который
  агент VPS ставит по `docs/VPS_TUNNEL_SETUP.md`, содержит буквальный IP и `dir` — переход на домен
  и вариант с nginx по LOCAL.md на таком VPS не сработают. Функционально Caddyfile документа и
  шаблона равны (критерий 16), расходится процедура. Тест:
  `test_local_md_vps_variables_exist_in_vps_instruction_caddyfile` (strict xfail).
- [MAJOR] (подтверждение MAJOR-2 A6) `infra/tunnel/pc/Start-Local.ps1:80-85` — `db-init`,
  `migrate`, `db-roles` выполняются по умолчанию (`-NoMigrate` — отказ, а не согласие), без
  подтверждения и без `Backup-Local.ps1` перед ними. Тест:
  `test_start_local_migrations_are_opt_in_with_backup` (strict xfail).
- [MINOR] (отдельная находка, не этого набора) `tests/test_workers_a8.py::test_stop_releases_every_unsent_lease`
  нестабилен: в полном прогоне упал 1 раз из 1, отдельно — 5/5 passed (0/5 падений). Зависит от
  порядка/нагрузки полного прогона; заводить отдельной задачей.

Новых дефектов в коде набора не найдено.

## Наблюдения (не дефекты, без xfail)

- Н-1. `tunnel-entrypoint.sh` не проверяет формат `TUNNEL_USER`/`VPS_HOST`/портов. Значение
  `TUNNEL_USER`, начинающееся с `-`, ssh разбирает как опцию (последний аргумент `-o…@host`); в
  итоге ssh завершается usage-ошибкой, а прочие враждебные значения отвергает парсер ssh или
  sshd VPS (`permitlisten`, `GatewayPorts no`) — привязки вне 127.0.0.1 нет (критерий 7). Для
  защиты в глубину можно добавить проверку `[0-9]+` для портов и `[A-Za-z0-9._-]+` для имени/хоста
  и `--` перед назначением.
- Н-2. `known_hosts`, состоящий только из комментариев, проходит проверку `-s` точки входа; ssh
  с `StrictHostKeyChecking=yes` затем откажет сам — безопасно, но сообщение будет от ssh, а не
  понятное «нет known_hosts».
- Н-3. `gen_secrets.py --example <нет файла>` падает с трассировкой `FileNotFoundError` и успевает
  создать `secrets/postgres_superuser_password` (`.env` не создаётся; повторный запуск
  идемпотентен).
- Н-4. `test_local_tunnel.py` (A7) ищет caddy только в PATH; в `make test` без caddy
  `test_vps_caddy_adapts` пропускается. Новые тесты A8 принимают и `FEELINGS_TEST_CADDY`/
  `FEELINGS_TEST_SSH`; без них `caddy adapt` и `ssh -G` в CI не выполняются (форма argv проверяется
  всегда).
- Н-5. Не проверено: живой VPS, Windows/PowerShell-скрипты (pwsh нет), реальная сборка образа
  туннеля (демона Docker нет), выпуск сертификата Let's Encrypt на IP.

ВЕРДИКТ: НА ИСПРАВЛЕНИЕ
