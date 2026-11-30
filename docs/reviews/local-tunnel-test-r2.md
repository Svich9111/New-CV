# Проверка A8: запуск на ПК оператора через обратный SSH-туннель на VPS — раунд 2

Ветка `claude/nifty-maxwell-7geamm`, коммит `ba07ecb` (`git diff f99edc9 ba07ecb`). Раунд 1 —
`docs/reviews/local-tunnel-test-r1.md`. Карточки `docs/tasks/NN.md` нет (набор по решению
оператора, АР-59); критерии — из задания A0, замечаний раунда 1, ТЗ §9, §10 и CLAUDE.md.

Изменён только файл тестов A8 `backend/tests/test_local_tunnel_a8.py` (136 случаев, 41 функция).
Продуктовый код, документы и тесты A7 (`test_local_tunnel.py`) не менялись. Данные выдуманные
(203.0.113.0/24, 192.0.2.0/24, 127.0.0.x). Не закоммичено.

## Окружение

| Что | Значение |
| --- | --- |
| PostgreSQL | кластер `/var/tmp/feelings-pgdata`, порт 5432, trust; свежая БД `feelings_test_a8t2` + `CREATE EXTENSION vector` |
| caddy | v2.10.0, `FEELINGS_TEST_CADDY=…/scratchpad/gopath/bin/caddy`, `FEELINGS_TEST_REQUIRE_CADDY=1` |
| ssh | OpenSSH 9.6p1, `FEELINGS_TEST_SSH=…/scratchpad/sshx/usr/bin/ssh` — только `ssh -G` |
| docker CLI | есть (демона нет) — `docker compose config` выполняется |

## Итоги команд

| Команда | Результат |
| --- | --- |
| `make lint` (ruff check, ruff format --check, mypy app + evals, eslint, tsc, check-api-types) | чисто: `Success: no issues found in 98 source files`, `Типы API соответствуют api/openapi.yaml` |
| `ruff check .` / `ruff format --check .` (backend) | `All checks passed!`, `230 files already formatted` |
| `mypy app` | `Success: no issues found in 92 source files` |
| `mypy tests/test_local_tunnel_a8.py` | `Success: no issues found in 1 source file` |
| `pytest tests/test_local_tunnel.py tests/test_local_tunnel_a8.py tests/test_deploy*.py` (caddy, ssh, REQUIRE_CADDY=1) | **283 passed** за 34 с (71 + 136 + 76) — ни одного skip/xfail |
| `pytest tests/test_local_tunnel_a8.py` с caddy/ssh | 136 passed |
| то же без caddy/ssh и без REQUIRE_CADDY | 128 passed, 8 skipped (запуски caddy) |
| `pytest -q` весь backend (caddy, ssh, REQUIRE_CADDY=1) | **7011 passed, 2 skipped, 16 xfailed**, 0 failed (806 с) |
| `npm test` (frontend) | 75 файлов, 1841 passed |

## Задание 1. Переписанный тест MAJOR-1 и `"--"` в эталоне

- `test_local_md_vps_variables_exist_in_vps_instruction_caddyfile` (strict xfail A7) заменён на
  `test_local_md_vps_settings_only_via_vps_instruction` **без xfail**. Новый смысл (АР-59, единая
  процедура):
  1. в `LOCAL.md` нет `FEELINGS_PUBLIC_HOST`, `FEELINGS_ACME_DIR`, `CADDY_HTTP(S)_PORT`,
     `systemctl edit caddy`, `--environ`, `Environment=`, `{$`;
  2. в блоках кода `LOCAL.md` нет команд VPS (`sudo`, `systemctl`, `caddy`, `sshd`, `apt`,
     `useradd`, `usermod`, `ufw`) — только ПК;
  3. каждый абзац/пункт, где VPS что-то меняет (`/etc/caddy/Caddyfile`, «агент VPS …» как
     исполнитель, «на VPS — откат»), ссылается на `VPS_TUNNEL_SETUP.md`;
  4. названные рядом разделы («Переход на домен позже», «Если 80/443 заняты nginx», «Если 443
     занят на другом адресе», «Откат») и шаги («шаг 4», «шаг 6») в `VPS_TUNNEL_SETUP.md` есть;
  5. команды `sudo …` из `LOCAL.md` дословно есть в `VPS_TUNNEL_SETUP.md`;
  6. `LOCAL.md` называет документ «**единственной** процедурой», справочный Caddyfile — тоже.
- Строгость `_template` с `"--"`: эталон сравнивается со всем argv через `==` (длина и позиция
  каждого аргумента), `"--"` добавлен ровно перед назначением, как в `tunnel-entrypoint.sh:81`.
  Ни одна проверка не ослаблена; дополнительно `test_tunnel_destination_after_double_dash`
  требует ровно один `--` и именно предпоследним. Мутация «убрать `--` из точки входа» — 2 теста
  падают.
- Устаревшая подстановка переменных (`FEELINGS_PUBLIC_HOST`, `FEELINGS_ACME_DIR`) в моём
  `test_doc_and_template_caddyfile_adapt_equal` убрана: шаблон адаптируется как есть.

## Критерии → тест/команда → результат (раунд 2)

| # | Критерий (источник) | Тест / команда | Результат |
| --- | --- | --- | --- |
| 1 | MAJOR-1 A6: LOCAL.md не управляет VPS переменными/`systemctl edit caddy`, все пути настройки VPS — через `VPS_TUNNEL_SETUP.md`, ссылки на разделы/шаги действительны (АР-59; ТЗ §9.1 п.3, §10) | `test_local_md_vps_settings_only_via_vps_instruction`; A7: `test_vps_caddy_has_no_environment_variables`, `test_vps_template_is_doc_caddyfile` | ✅ (xfail снят) |
| 2 | MAJOR-2 A6: миграции только по `-Migrate`/подтверждению и после `Backup-Local` (CLAUDE.md, RoadMap §4, АР-4, АР-59 п.2) | `test_start_local_migrations_are_opt_in_with_backup` (без xfail); A7: `test_start_local_migrations_only_with_switch_confirmation_and_backup` | ✅ закрыт (статически, pwsh нет) |
| 3 | Эталон argv ssh с `--`, строгость не снижена (ТЗ §9) | `test_tunnel_reference_argv_exact`, `test_tunnel_destination_after_double_dash` | ✅ |
| 4 | Формат .env в точке входа: порт `0`, `65536`, 20 цифр, буквы, `-22`, `+22`, ` 22`, `0x16`, `127.0.0.1:18080`; хост с пробелом/табуляцией, начальным `-`, `@`, `;`, `$(id)`, `_`; пользователь `-…`, `-`, пробел, `@`, `:`, кириллица, перевод строки → код 78, переменная названа, ssh не запускается, копии ключа нет (ТЗ §9) | `test_tunnel_entrypoint_validates_format` ×29 | ✅ |
| 5 | Контроль: граничные допустимые значения (порты 1 и 65535, IPv6, имя хоста с `-`, пользователь с `._-`) проходят, argv эталонный, единственный `-R 127.0.0.1:…:caddy:8080` | `test_tunnel_entrypoint_accepts_boundary_values` ×8 | ✅ |
| 6 | known_hosts только из комментариев (`#…`, `# …`), пустых строк, CRLF, пробельных строк или строки без ключа → 78, сообщение «нет строки ключа», ssh не запускается | `test_tunnel_known_hosts_comments_only_refused` ×6; контроль `test_tunnel_known_hosts_comment_plus_key_accepted` | ✅ |
| 7 | `gen_secrets.py --example <нет>` → код 2, без трассировки, в каталоге ни одного файла (ни `.env`, ни `secrets/`); шаблон-каталог → то же; при существующем `.env` отсутствие шаблона не мешает и `.env` не меняется (CLAUDE.md: секреты) | `test_gen_secrets_missing_example_exit_2_creates_nothing`, `test_gen_secrets_example_is_directory_exit_2`, `test_gen_secrets_missing_example_ok_when_env_exists`; r1 `test_gen_secrets_missing_example_fails_without_env` | ✅ |
| 8 | `bind`: настоящий Caddy со справочным Caddyfile VPS и `bind 127.0.0.3`/`127.0.0.7` слушает HTTP- и HTTPS-порт только на этом адресе (по `/proc/net/tcp*`: ни `0.0.0.0`, ни `::`), на 127.0.0.1 порты закрыты (connect отклонён), HTTP на заданном адресе — переадресация на `https://203.0.113.10…`; admin — только 127.0.0.1 (АР-59; ТЗ §9.1 п.3) | `test_vps_caddy_bind_listens_only_given_address` ×2 | ✅ (caddy 2.10.0) |
| 9 | Контроль к 8: без `bind` тот же Caddy слушает wildcard — проверка различает | `test_vps_caddy_without_bind_is_wildcard_control` | ✅ |
| 10 | Admin по умолчанию (в справочном Caddyfile и в документе `admin` не задан): настоящий Caddy слушает 2019 только на loopback | `test_vps_caddy_default_admin_only_loopback` | ✅ (2019 → только 127.0.0.1) |
| 11 | `trusted_proxies` на Caddy ПК: клиент (127.0.0.5) шлёт поддельные `X-Forwarded-Proto: http`, `X-Forwarded-For: 10.66.0.1, 192.0.2.66`, `X-Forwarded-Host: evil.example` через цепочку Caddy VPS (справочный Caddyfile, `tls internal`) → «туннель» → Caddy ПК (итог `caddy-http.sh` из Caddyfile стенда) → подставной API. API видит `https`, XFF = настоящий адрес клиента (+ только 127.0.0.1), Host VPS; поддельных значений нет; ответ совпадает с запросом без подделки (ТЗ §9.1 п.3; MINOR-6 A6) | `test_forwarded_headers_spoofed_by_client_do_not_pass_chain` | ✅ |
| 12 | HTTP на VPS с поддельным `X-Forwarded-Proto: https` до API не доходит — переадресация на https (ТЗ §9.1 п.3) | `test_plain_http_on_vps_with_spoofed_proto_is_redirected_not_proxied` | ✅ |
| 13 | Тесты раунда 1 (эталон argv, враждебные значения ×21 с `ssh -G`, `caddy-http.sh`, compose, VPS-документ ↔ шаблоны, секреты) | `test_local_tunnel_a8.py` целиком | ✅ 136 passed |
| 14 | Тесты A7 и стенда | `test_local_tunnel.py`, `test_deploy*.py` | ✅ (в 283 passed) |

### Мутационная проверка новых тестов (в копии репозитория в scratchpad, продукт не тронут)

| Мутация | Ловится |
| --- | --- |
| Caddy VPS доверяет `private_ranges` (подделка XFF клиента проходит) | `test_forwarded_headers_spoofed…` падает |
| Caddy ПК доверяет только 192.0.2.1/32 (не доверяет туннелю) | оба теста цепочки падают |
| Убрана проверка `VPS_SSH_PORT` | 9 случаев `validates_format` падают |
| Убран запрет начального `-` у `TUNNEL_USER` | 2 случая падают |
| Убрана проверка строки ключа в known_hosts | 6 случаев падают |
| В LOCAL.md добавлено `sudo systemctl edit caddy` / `Environment=…`; убрана ссылка на документ в §9; переименован раздел «Переход на домен позже» в документе VPS | `test_local_md_vps_settings…` падает в каждом из трёх случаев |
| `gen_secrets.py` создаёт `secrets/` до проверки шаблона | 2 теста падают |
| Убран `--` перед назначением | 2 теста падают |

## Сверка с ТЗ

| Требование | Проверено | Статус |
| --- | --- | --- |
| ТЗ §9.1 п.3 — передача только по HTTPS | TLS только на VPS; HTTP → переадресация, без прокси (12); API получает истинную схему `https`, подделка клиента не проходит (11); `bind` не открывает лишних адресов (8–10) | ✅ |
| ТЗ §9 — защита от подмены/инъекций в конфигурации туннеля | формат .env (4–5), `--` (3), known_hosts (6), r1 ×21 враждебных значений (13) | ✅ |
| ТЗ §10, АР-59 — единая процедура VPS | 1 | ✅ |
| CLAUDE.md, RoadMap §4, АР-4, АР-59 п.2 — миграции только с подтверждением и копией | 2 | ✅ (статически) |
| CLAUDE.md — секреты только в `.env`, файлов без шаблона нет | 7 | ✅ |
| ТЗ §9.1 п.5 — журналы без текстов/токенов | r1 (фильтр журнала VPS = стенда), A7 | ✅ |

## Дефекты

Новых дефектов в коде набора не найдено. MAJOR-1 и MAJOR-2 раунда 1 закрыты: соответствующие
тесты проходят без xfail.

Нестабильный `test_workers_a8.py::test_stop_releases_every_unsent_lease` (MINOR раунда 1, не
этого набора) в полном прогоне раунда 2 прошёл; отдельной задачей остаётся.

## Наблюдения (не дефекты)

- Н-1. Проверка known_hosts в точке входа — по форме «поле, поле, base64»: строки `@revoked …`
  или произвольные три слова её проходят. Безопасно — ssh с `StrictHostKeyChecking=yes` и
  `GlobalKnownHostsFile=/dev/null` такой VPS не примет; сообщение будет от ssh.
- Н-2. `VPS_HOST` допускает `:` (для IPv6); значение вида `203.0.113.10:2222` пройдёт проверку,
  а ssh не найдёт хост — отказ ssh, не привязка. Порт с ведущими нулями (`00022`) принимается
  как 22 — безвредно.
- Н-3. Цепочка проверена на одном хосте: «туннель» — прямое подключение Caddy VPS к Caddy ПК по
  127.0.0.1 (настоящего SSH-туннеля нет), TLS — `tls internal` вместо Let's Encrypt. На
  поведение заголовков это не влияет: в тесте источник для Caddy ПК — 127.0.0.1, в продуктиве —
  контейнер туннеля в сети `edge`; оба адреса входят в `private_ranges`.
- Н-4. Не проверено: PowerShell-скрипты (pwsh нет — MAJOR-2 закрыт статически по тексту
  `Start-Local.ps1`), живой VPS, выпуск сертификата на IP, сборка образа туннеля (демона Docker нет).
- Н-5. АР-59 в `docs/DECISIONS.md` — «Ждёт решения оператора» (п.1–3). Это вопрос процесса
  (A0/оператор), не тестов; готовность набора к слиянию зависит от этого решения.

ВЕРДИКТ: ПРИНЯТО
