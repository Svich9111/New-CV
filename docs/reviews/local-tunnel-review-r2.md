# Ревью A6: запуск на ПК оператора с выходом в сеть через обратный SSH-туннель на VPS — раунд 2

Ветка `claude/nifty-maxwell-7geamm`, коммит `ba07ecb` (`git diff f99edc9 ba07ecb`). Проверены
замечания раунда 1 (`docs/reviews/local-tunnel-review-r1.md`: MAJOR-1, MAJOR-2, MINOR-1…12),
наблюдения A8 (`docs/reviews/local-tunnel-test-r1.md`: Н-1…Н-4) и новые правки. Карточки
`docs/tasks/NN.md` нет: набор сделан по решению оператора, теперь оно записано как АР-59.

Во время ревью в рабочем дереве появилась незакоммиченная правка `backend/tests/test_local_tunnel_a8.py`
(+516/−24, судя по всему, A8 раунда 2: снимает xfail MAJOR-1 и добавляет проверки). Её я не
ревьюировал. Всё ниже относится к `ba07ecb`; прогоны тестов сделаны до появления этой правки.

## Что прогнано

| Проверка | Результат |
| --- | --- |
| `pytest tests/test_local_tunnel.py tests/test_local_tunnel_a8.py` с `FEELINGS_TEST_CADDY` (caddy 2.10.0), `FEELINGS_TEST_SSH` (OpenSSH 9.6), `FEELINGS_TEST_REQUIRE_CADDY=1`; кластер 5433 (scram), свежая БД `feelings_test_a6t2` + `vector` | **151 passed, 1 xfailed** (strict xfail MAJOR-1 у A8, см. MINOR-B) |
| То же без caddy и ssh | 144 passed, 7 skipped (caddy), 1 xfailed |
| `FEELINGS_TEST_REQUIRE_CADDY=1` без caddy, `test_local_tunnel.py` | 6 failed: проверки caddy падают, а не пропускаются. Требование работает |
| `pytest -k "deploy or gen_secrets"` | 84 passed |
| `ruff check`, `ruff format --check`, `mypy` для обоих тестовых файлов; `sh -n` для `tunnel-entrypoint.sh`, `caddy-http.sh` | чисто |
| CI для `ba07ecb` (`gh api …/check-runs`, шаги job) | frontend — success. В backend шаг «Caddy 2.10 для тестов туннеля» — **success** (бинарник из `caddy:2.10-alpine` запускается на раннере), `make backend-lint` — success, `make backend-test` на момент отчёта ещё выполнялся |
| Ручной запуск Caddy с Caddyfile VPS, `bind 127.0.0.2`, свободные порты (`/proc/net/tcp`, журнал) | TCP: сайт и переадресация HTTP→HTTPS — только `127.0.0.2`. HTTP/3 (UDP): «enabling HTTP/3 listener addr 127.0.0.2:…». В `caddy adapt` у issuer ACME `challenges.bind_host = 127.0.0.2`: решатели http-01 и tls-alpn-01 тоже слушают только этот адрес (`httpcaddyfile/tlsapp.go:203-228` Caddy 2.10.0). Админ-интерфейс по умолчанию — `localhost:2019` |
| `caddy reload`: конфиг пакета по умолчанию (`:80`, все адреса) → Caddyfile с `bind` | прошёл: после reload остались только `127.0.0.2:http` и `127.0.0.2:https`, слушатель на всех адресах освобождён. Для VPS, где Caddy из apt уже запущен с конфигом по умолчанию, это важно |
| Подмена `X-Forwarded-*` извне: Caddy без `trusted_proxies` (как на VPS) → эхо-сервер, клиент шлёт `X-Forwarded-For: 6.6.6.6`, `-Proto: gopher`, `-Host: evil.example`, `Forwarded: for=6.6.6.6` | `X-Forwarded-For/Proto/Host` **перезаписаны** Caddy (адрес клиента, `http`, Host запроса). `Forwarded` (RFC 7239) проходит как есть, но его не читают ни uvicorn (`ProxyHeadersMiddleware` смотрит только `x-forwarded-proto`/`-for`), ни приложение (`grep` по `backend/app`: `request.client`/`Forwarded` не используются) |
| PowerShell (pwsh нет) | проверено чтением и статическими тестами. Живой запуск под Windows не делался |

## Закрытие замечаний раунда 1

| Замечание | Что сделано | Статус |
| --- | --- | --- |
| MAJOR-1: две процедуры настройки VPS | Единственная процедура — `docs/VPS_TUNNEL_SETUP.md` с буквальным Caddyfile. Переменных окружения нет нигде: в шаблоне, документе и `LOCAL.md` (§2, §9 п.2, §10 переписаны под правку `/etc/caddy/Caddyfile`). `infra/tunnel/vps/Caddyfile` — тот же текст с 203.0.113.10, отличаются только явные `http_port 80`/`https_port 443`. Тесты: `test_vps_template_is_doc_caddyfile` (строка в строку после подстановки IP), `test_vps_caddy_has_no_environment_variables`, совпадение блока Match у A8 (`test_doc_and_template_sshd_match_block_identical`) | ✅ |
| MAJOR-2: миграции по умолчанию | `Start-Local.ps1:113-140`: без `-Migrate` схема не меняется. `alembic current`/`heads` только читают. Если база отстаёт или пуста — `exit 3` до `up`. С `-Migrate`: показ ревизий → `Read-Host` «да» → `Backup-Local.ps1` в `try/catch` (`$ErrorActionPreference='Stop'` в `_Common.ps1:4`, поэтому `throw` из копии ловится) → `db-init`/`migrate`/`db-roles`. Первый запуск: база `feelings` создаётся `POSTGRES_DB`, значит `pg_dump` пустой базы проходит и тупика нет. Толкование АР-4 для базы ПК — АР-59 п.2. Тест `test_start_local_migrations_only_with_switch_confirmation_and_backup` проверяет порядок и единственность операций | ✅ |
| MINOR-1: «включи пересылку для всех» | `VPS_TUNNEL_SETUP.md`, шаг 3: глобальные значения не менять; `disableforwarding yes` → остановиться; `disableforwarding` добавлен в grep (и в шаблоне sshd) | ✅ |
| MINOR-2: `UsePAM no` | `usermod -p '*'`, проверка `passwd -S`, `usepam` в grep | ✅ |
| MINOR-3: `ssh-keyscan` без hairpin | запасной путь через `127.0.0.1` с заменой адреса (`sed` для обоих форматов) | ✅ |
| MINOR-4: откат | `pkill -u` до `userdel -r`, блок Match назван, `AllowUsers` и копия `sshd_config.before-feelings` упомянуты | ✅ |
| MINOR-5: открытый трафик на VPS, 152-ФЗ | `LOCAL.md`, «Безопасность»; АР-59 п.3 (вопрос о расположении VPS вынесен оператору) | ✅ |
| MINOR-6: API видит `http` | `caddy-http.sh` добавляет `servers { trusted_proxies static private_ranges }` в глобальный блок (третья правка, привязана к единственной строке `{`). Тест с настоящим Caddy (`test_pc_caddy_passes_forwarded_proto_from_tunnel`) с контролем «без правки — `http`», плюс переадресация FastAPI → `https://` (`test_api_redirect_follows_forwarded_proto`). Безопасность — ниже | ✅ |
| MINOR-7: права `.env`/`secrets\` | `Protect-UserOnly` (`_Common.ps1`; `icacls /inheritance:r /grant:r <user>:F`, коды проверяются) при каждом запуске (`Start-Local.ps1:63-64`). `gen_secrets.py` в Windows не пишет «права исправлены» | ✅ (под Windows не проверено) |
| MINOR-8: запись в DECISIONS | АР-59, статус «Ждёт решения оператора» (п.1–3) | ✅ |
| MINOR-9: документ не сверяется, `caddy adapt` пропускается | Сверка текста Caddyfile и Match. В CI: `FEELINGS_TEST_REQUIRE_CADDY=1` и бинарник из `caddy:2.10-alpine` (шаг в CI прошёл). `test_caddy_required_when_requested` падает, если caddy нет | ✅ |
| MINOR-10: ложные срабатывания `Test-Local` | `docker logs --since <StartedAt>`, только текущий запуск; предупреждение о свежем перезапуске | ✅ |
| MINOR-11: версия Compose | `Test-ComposeVersion` (≥ 2.24.4) до сборки; `LOCAL.md` §0 п.4 | ✅ |
| MINOR-12: Mini App на голом IP | `LOCAL.md` §1 п.3, запасной путь через домен | ✅ |
| A8 Н-1: формат переменных туннеля | `tunnel-entrypoint.sh:21-33`: порты — только цифры 1–65535; `VPS_HOST`/`TUNNEL_USER`/`TUNNEL_TARGET` — белые списки символов, без ведущего `-`; `--` перед назначением (`:81`). Код отказа 78. Тесты: `test_tunnel_refuses_malformed_values`, IPv6 и имя хоста — `test_tunnel_accepts_ipv6_and_hostname`, у A8 — `ssh -G` с `--` | ✅ |
| A8 Н-2: `known_hosts` из одних комментариев | `tunnel-entrypoint.sh:50-53`, понятный отказ (тест `test_tunnel_refuses_known_hosts_without_key_line`; `[IP]:порт` с CRLF принимается) | ✅ |
| A8 Н-3: трассировка `gen_secrets` | отказ с кодом 2 до создания любых файлов (`gen_secrets.py:101-104`) | ✅ |
| A8 Н-4: caddy в CI | см. MINOR-9 | ✅ |

## Новые правки — разбор

**Процедура VPS и `bind` (VPS с Tailscale на 443 tailnet-адреса).** Требование оператора: Caddy
слушает только публичный IPv4, без wildcard на 80/443, админ-интерфейс — `127.0.0.1:2019`. Как оно
выполнено:
- Шаг 1 различает два случая: порт занят «на всех адресах / внешнем IP» (остановиться) и «на другом
  конкретном адресе» (тогда `bind`). Без `bind` Caddy в такой ситуации не запустится — документ
  велит включить `bind` до запуска и предлагает `restart`, если запуск уже упал.
- `bind <IP>` закомментирован в блоке сайта документа и шаблона. Раскомментировать его можно
  только после проверки, что IP назначен интерфейсу (`ip -4 -br addr | grep -F ' <IP>/'`). При NAT —
  остановиться: выбор частного адреса остаётся за владельцем.
- Проверено фактом (см. «Что прогнано»): с `bind` сайт, переадресация :80, HTTP/3 (UDP) и решатели
  ACME (`bind_host`) слушают только заданный адрес. Wildcard-сокетов у Caddy нет. Админ-интерфейс
  — `localhost:2019`. Reload с конфига пакета на `*:80` на конфиг с `bind` проходит и освобождает
  wildcard. В документе после `bind` есть проверка `ss -ltnp`/`ss -lunp` с явным «ни одной строки
  `*:80`, `*:443`, `0.0.0.0:`, `[::]:`» и требование «админ только 127.0.0.1:2019 / [::1]:2019».
- Переход на домен: `bind` не меняется, и это верно — в нём адрес интерфейса, а не имя сайта.
- Тесты: `test_vps_caddy_bind_adapts_to_single_address` (adapt) и
  `test_vps_caddy_bind_redirect_not_on_wildcard` (настоящий запуск, `/proc/net/tcp`). UDP 443 в тесте
  не проверяется, вручную — в порядке (см. наблюдение 2).

**`trusted_proxies` в `caddy-http.sh` — открывает ли подмену `X-Forwarded-*` извне?** Нет.
- Цепочка: клиент → Caddy VPS (без `trusted_proxies`) → SSH-туннель → Caddy ПК (доверяет
  `private_ranges`) → uvicorn (`--forwarded-allow-ips=*`, доверял и раньше).
- Caddy VPS для недоверенного клиента **перезаписывает** `X-Forwarded-For/Proto/Host` (проверено
  запуском). Значит, до Caddy ПК доходят только значения, которые поставил сам VPS.
- Напрямую к Caddy ПК подключаются только участники сети `edge` (tunnel, api, caddy) и сам ПК
  через `127.0.0.1:8080` (опубликован только на loopback).
- Пропускается `Forwarded` (RFC 7239), но его не читают ни uvicorn, ни приложение. Адрес клиента
  приложение не использует вовсе. Остаточный риск — локальный пользователь ПК может подставить
  схему или адрес в запросы к `127.0.0.1:8080`. Это не меняет ни прав, ни данных (см. наблюдение 1).

**`icacls`.** `/inheritance:r` + `/grant:r <DOMAIN\user>:F` на файл и каталог с `(OI)(CI)`, коды
возврата проверяются, запуск при каждом старте. Под Windows не проверено. Остаточный риск: доступ
Docker Desktop (WSL2) к `secrets\` при монтировании (см. наблюдение 3).

**Правки чужих тестов A8 (в `ba07ecb`).**
- `"--"` в `_template` (`test_local_tunnel_a8.py:131`) отражает изменённый argv продукта: ожидание
  точное, не ослаблено.
- Снят strict xfail с `test_start_local_migrations_are_opt_in_with_backup`: MAJOR-2 исправлен, тест
  проходит. Без снятия был бы XPASS(strict), то есть красный прогон. Правка корректна.
- Strict xfail MAJOR-1 оставлен с новой причиной «неприменим». См. MINOR-B. В рабочем дереве A8 его
  уже переписывает.

## Сверка с ТЗ и правилами CLAUDE.md

| Требование | Где реализовано | Статус |
| --- | --- | --- |
| ТЗ §9.1 п.3: передача только по HTTPS | TLS на VPS (`VPS_TUNNEL_SETUP.md`, шаг 4); VPS→ПК — SSH (`tunnel-entrypoint.sh:74-81`); HTTP только на loopback VPS и внутри Docker | ✅ |
| ТЗ §9.1 п.1 / 152-ФЗ / Д1: данные в РФ | `LOCAL.md`, «Безопасность»; АР-59 п.3 — расположение VPS на решении оператора | ⚠️ (допущение, АР-59 ждёт решения) |
| CLAUDE.md, RoadMap §4, АР-4: миграции с подтверждением оператора | `Start-Local.ps1:113-140`; АР-59 п.2 | ✅ (толкование ждёт подтверждения, АР-59) |
| CLAUDE.md: журналы без текстов и токенов | Фильтр журнала VPS совпадает со стендовым (`test_vps_caddy_log_filtered_like_stand`); `trusted_proxies` журнал ПК не меняет (`client_ip` маскируется /24) | ✅ |
| CLAUDE.md: секреты только в `.env` вне Git, без печати | `Protect-UserOnly`; `gen_secrets` без печати значений; `test_kit_has_no_secrets_and_no_real_ips` | ✅ |
| CLAUDE.md: решения оператора — в DECISIONS.md | АР-59 | ✅ (статус «ждёт решения оператора») |
| Решение оператора: VPS слушает только публичный IPv4 при занятом 443 на tailnet; админ на 127.0.0.1:2019 | `bind <IP>` (`VPS_TUNNEL_SETUP.md:185`, подраздел «Если 443 занят на другом адресе»); проверено запуском | ✅ |
| Сверх решения | `Test-ComposeVersion`, проверки формата в точке входа туннеля, `known_hosts` без строки ключа | ✅ (защита в глубину) |

## Замечания

### BLOCKER

Нет.

### MAJOR

Нет.

### MINOR

**[MINOR-A] infra/tunnel/vps/nginx-acme.conf.example:13-14 — посторонние строки вне комментария.** При
правке текст комментария продублирован, и строка 13
`location — в server{} nginx, который отвечает на порт 80 …` осталась **без `#`**. Это директива
nginx с мусорными аргументами. Если агент VPS скопирует файл целиком в `server {}` (документ велит
«добавь блок location из `infra/tunnel/vps/nginx-acme.conf.example`»), `nginx -t` упадёт, а при
невнимательном чтении может появиться лишний блок. Ожидание: удалить строки 13-14. В тесте
(`test_vps_caddy_has_no_environment_variables` или отдельном) проверять, что после удаления
комментариев и пустых строк в файле остаётся ровно блок `location ^~ /.well-known/acme-challenge/ { … }`.

**[MINOR-B] backend/tests/test_local_tunnel_a8.py:691-698 (в `ba07ecb`) — strict xfail неприменимого теста.**
`test_local_md_vps_variables_exist_in_vps_instruction_caddyfile` теперь «ожидаемо падает» на
`assert wanted` (в `LOCAL.md` переменных больше нет), а не на дефекте, который он подтверждал. В
отчётах он выглядит как открытый MAJOR-1, хотя тот закрыт. Strict-маркер к тому же зажжёт красный
прогон по случайной причине: например, если в `LOCAL.md` снова упомянут имя переменной в другом
контексте, а `{$…}` в документе появится по иной причине. Исполнитель правку честно пометил и
проверку ничем не ослабил: замена — `test_vps_caddy_has_no_environment_variables`,
`test_vps_template_is_doc_caddyfile`. Ожидание: A8 удаляет тест или переписывает его в позитивный
(«в `LOCAL.md` и документе нет переменных Caddy VPS»). Судя по рабочему дереву, это уже делается.
Закрыть до слияния.

## Наблюдения (не дефекты)

1. `infra/tunnel/pc/caddy-http.sh:14-16` — обоснование «к Caddy ПК подключаются только контейнер
   туннеля и сам ПК» неполно: в `edge` есть ещё `api`. Это не уязвимость (свои контейнеры; uvicorn и
   так доверяет всем `X-Forwarded-*`; адрес клиента приложением не используется). Формулировку
   стоит уточнить при следующей правке файла.
2. Тест `test_vps_caddy_bind_redirect_not_on_wildcard` проверяет только TCP. Слушатель HTTP/3 (UDP 443)
   с `bind` вручную в порядке. В документе есть `ss -lunp`. При желании добавить `/proc/net/udp`.
3. Не проверено (нет Windows/pwsh, живого VPS, демона Docker): `Start-Local.ps1 -Migrate` целиком
   (разбор вывода `alembic current`/`heads`, ввод «да» в PowerShell 5.1); доступ Docker Desktop к
   `secrets\` после `icacls /inheritance:r` (ожидается, что WSL2 читает от имени пользователя);
   выпуск сертификата на IP. До первого боевого запуска оператору стоит прогнать `Start-Local.ps1`
   (без `-Migrate`, затем с ним) и `Test-Local.ps1`.
4. АР-59 «ждёт решения оператора». Набор можно сливать как инструменты, но реальные данные на ПК —
   только после подтверждения п.1–3 (особенно п.3 — расположение VPS).
5. `make backend-test` в CI для `ba07ecb` на момент отчёта ещё выполнялся. A0 должен убедиться, что
   он зелёный.

## Итог

Оба MAJOR раунда 1 закрыты и закреплены тестами, все 12 MINOR и наблюдения A8 Н-1…Н-4 закрыты.
Требование оператора о `bind` (только публичный IPv4, без wildcard, админ на loopback) выполнено и
проверено запуском Caddy 2.10.0. `trusted_proxies` на ПК не открывает подмену `X-Forwarded-*` извне:
Caddy VPS перезаписывает эти заголовки.

BLOCKER — 0, MAJOR — 0, MINOR — 2 (MINOR-A: мусорная строка в `nginx-acme.conf.example`; MINOR-B:
strict xfail неприменимого теста A8). Оба исправить до слияния или перенести в бэклог с пометкой
(PROCESS §4).

ВЕРДИКТ: ПРИНЯТО
