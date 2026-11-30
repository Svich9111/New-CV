# Ревью A6: запуск на ПК оператора с выходом в сеть через обратный SSH-туннель на VPS — раунд 1

Ветка `claude/nifty-maxwell-7geamm`, коммиты `ab8c99b`, `3adfdae` (`git diff fe0d111 3adfdae`).
Карточки `docs/tasks/NN.md` нет: набор сделан по решению оператора (проект на ПК, VPS — только
точка выхода, сертификат Let's Encrypt на IP, профиль `shortlived`).

## Что прогнано

| Проверка | Результат |
| --- | --- |
| `pytest tests/test_local_tunnel.py` (кластер 5433, scram, свежая БД `feelings_test_a6t` + `vector`) | 32 passed, 2 skipped: `test_vps_caddy_adapts` пропущен, caddy в PATH нет |
| `pytest -k "deploy or gen_secrets"` (существующие `test_deploy_a8.py` и др.) | 78 passed |
| `docker compose config` в тестах (CLI v5.7.1, без демона) | прошёл: `!override` принимается, порты только у caddy на 127.0.0.1:8080, `data` internal, env-guard у всех сервисов приложения |
| `ruff check` / `ruff format --check` / `mypy` для нового теста | чисто (E501 в `gen_secrets.py:133` был и до изменений, файл вне области линтера) |
| `sh -n` для `tunnel-entrypoint.sh`, `caddy-http.sh` | чисто |
| `caddy adapt` для Caddyfile из `docs/VPS_TUNNEL_SETUP.md` | **не выполнен**: caddy в PATH нет, скачать бинарник не разрешено, демона Docker нет. Синтаксис сверен вручную со стендовым `infra/deploy/Caddyfile`; расхождений нет |
| PowerShell (pwsh нет) | проверка по чтению: UTF-8 с BOM у всех 6 `.ps1`, в индексе LF, при выгрузке CRLF (`.gitattributes`), пробелов после обратных кавычек переноса нет |
| Существующие тесты | не менялись (в диффе из тестов только новый `test_local_tunnel.py`) |

## Сверка с ТЗ и правилами CLAUDE.md

| Требование | Где реализовано | Статус |
| --- | --- | --- |
| ТЗ §9.1 п.3: передача только по HTTPS | Внешний TLS на VPS (`VPS_TUNNEL_SETUP.md:160-179`); участок VPS→ПК идёт по SSH (`tunnel-entrypoint.sh:37-56`); HTTP только на loopback VPS и внутри сети Docker | ✅ |
| ТЗ §9.1 п.3: шифрование при хранении | Тот же backend и тот же `FEELINGS_ENCRYPTION_KEYS` (`.env.pc.example:56-59`) | ✅ |
| ТЗ §9.1 п.1: данные россиян хранятся в РФ (152-ФЗ) | Данные хранятся на ПК, на VPS их нет. Но расшифрованный трафик проходит через VPS, а где VPS находится — не указано | ⚠️ (MINOR-5) |
| Принцип 7 / АР-33: проверенные контакты помощи | `Start-Local.ps1:67-72`, плюс защита в API (`help.py:66`), `FEELINGS_ENV=staging` (`.env.pc.example:15`), env-guard стенда сохранён | ✅ |
| CLAUDE.md: в журналах нет текстов и токенов | Фильтр журнала Caddy на VPS совпадает со стендовым (`VPS_TUNNEL_SETUP.md:139-156`, тест `:493`); Caddy на ПК использует тот же Caddyfile; `Hide-Secret` в `Test-Local.ps1:92` | ✅ |
| CLAUDE.md: секреты только в `.env` вне Git | `infra/tunnel/pc/.gitignore`, `.dockerignore` туннеля, ключ хранится вне репозитория (`New-TunnelKey.ps1:28-31`); тесты `:549`, `:611` | ✅ |
| CLAUDE.md / RoadMap §4 / АР-4: миграции только с подтверждением оператора | `Start-Local.ps1:80-85` запускает миграции по умолчанию, без подтверждения и без резервной копии | ❌ (MAJOR-2) |
| CLAUDE.md: решения оператора записываются в DECISIONS.md | Решения «ПК плюс VPS-выход» и «сертификат на IP» в `DECISIONS.md` не записаны | ⚠️ (MINOR-8) |
| Решение оператора: пользователь `feelings-tunnel`, `127.0.0.1:18080`, Caddy ≥ 2.10, `issuer acme {dir; profile shortlived}` | `VPS_TUNNEL_SETUP.md:29-37, 163-168`, `infra/tunnel/vps/*`, `tunnel-entrypoint.sh:55` | ✅ |
| Сверх решения | Вариант с nginx (`nginx-acme.conf.example`), `Backup-Local.ps1` | ✅ (справочно, помечено «не проверялось») |

## Замечания

### MAJOR

**[MAJOR-1] docs/LOCAL.md:58-59, 71-73, 204 — расходятся с docs/VPS_TUNNEL_SETUP.md:132-196, 254-256.** В двух
документах описаны две разные процедуры настройки VPS. `VPS_TUNNEL_SETUP.md`, по которому агент VPS
действует буквально, пишет Caddyfile с подставленным IP и меняет строку `dir` вручную. `LOCAL.md`
описывает справочный шаблон `infra/tunnel/vps/Caddyfile` с переменными окружения
(`FEELINGS_PUBLIC_HOST`, `FEELINGS_ACME_DIR` через `systemctl edit caddy`). Последствия:
  - §9.2 (переход на домен) велит «VPS: `FEELINGS_PUBLIC_HOST=домен` (`sudo systemctl edit caddy`)».
    На VPS, настроенном по `VPS_TUNNEL_SETUP.md`, эта переменная ни на что не влияет: адрес сайта
    записан в Caddyfile буквально, а оператор будет считать, что переключил адрес;
  - §2 (staging): `sudo caddy validate …` запускается из оболочки и не видит `Environment=` юнита.
    Для шаблона это означает пустой адрес сайта: проверка упадёт или проверит другой конфиг;
  - вариант с nginx (§10, `CADDY_HTTP_PORT`/`CADDY_HTTPS_PORT`) работает только с шаблоном, а агент
    ставит буквальный конфиг.

  Ожидание: одна процедура. Либо `LOCAL.md` §2 и §9 описывают буквальный Caddyfile из
  `VPS_TUNNEL_SETUP.md`, а шаблон с переменными помечен как альтернатива, либо наоборот. Тест
  должен сверять Caddyfile из `VPS_TUNNEL_SETUP.md` (после подстановки 203.0.113.10) с шаблоном
  (см. MINOR-9).

**[MAJOR-2] infra/tunnel/pc/Start-Local.ps1:80-85; docs/LOCAL.md:138-140 — миграции идут по умолчанию при каждом запуске, без подтверждения и без резервной копии.**
По `LOCAL.md:16-17` и `:244` в базе ПК лежат тексты реальных людей, то есть это не «локальная БД
разработчика» из АР-4, а общий тестовый контур с живыми данными. АР-4 к тому же ещё «ждёт
подтверждения оператора». `Start-Local.ps1` нужен «после обновления кода» (`:16-17`), то есть ровно
тогда, когда приходят новые миграции. Они применяются молча, `Backup-Local.ps1` перед этим не
вызывается. Ожидание (CLAUDE.md «Миграции БД… только после подтверждения оператора», RoadMap §4):
  - по умолчанию миграции не запускаются: явный ключ `-Migrate` или `Read-Host`-подтверждение с
    выводом `alembic current`/`heads`;
  - перед `migrate` делается резервная копия (`Backup-Local.ps1`);
  - толкование АР-4 для базы ПК записано в `DECISIONS.md`.

### MINOR

**[MINOR-1] docs/VPS_TUNNEL_SETUP.md:74-77 против :117 — инструкцию легко прочесть как «включи пересылку для всех».**
Строка «`allowtcpforwarding` должен быть `yes`, или хотя бы `remote`» при глобальном `no` подтолкнёт
агента, который выполняет всё буквально, включить пересылку портов для всех пользователей VPS. На деле
блок `Match` и так переопределяет глобальное значение для `feelings-tunnel`. Ожидание: «глобальные
`AllowTcpForwarding`/`GatewayPorts` не менять — блок Match задаёт их сам». Проверять стоит только
`DisableForwarding yes` (его Match не отменяет): добавить `disableforwarding` в grep на `:71`.

**[MINOR-2] docs/VPS_TUNNEL_SETUP.md:61 — заблокированная учётная запись при `UsePAM no`.** `useradd` без
пароля ставит в shadow `!`. Если в sshd `UsePAM no` (Alpine, усиленные образы), sshd отказывает
такой учётной записи и при входе по ключу. Ожидание: `sudo usermod -p '*' feelings-tunnel` (вход по
паролю по-прежнему невозможен) или проверка `usepam` в шаге 3.

**[MINOR-3] docs/VPS_TUNNEL_SETUP.md:224 — `ssh-keyscan` по собственному внешнему IP с самого VPS.** Если у
хостера NAT без hairpin, команда ничего не вернёт. Ожидание: запасной вариант, например
`ssh-keyscan -t ed25519 -p <порт> 127.0.0.1`, с заменой имени хоста на `<IP>` (или `[<IP>]:<порт>`).
Сверка по отпечатку остаётся.

**[MINOR-4] docs/VPS_TUNNEL_SETUP.md:246-250 — откат.** `userdel -r` падает, пока туннель подключён
(процесс sshd от имени пользователя). Ожидание: сначала `sudo pkill -u feelings-tunnel`. Удаление
блока `Match` стоит назвать явно, а не «по записям».

**[MINOR-5] docs/LOCAL.md:229-233 — формулировка «VPS не хранит данных» неполна.** TLS завершается на
VPS, поэтому через память VPS в открытом виде проходят `initData`, тексты сообщений, токены
приглашений и `X-Telegram-Bot-Api-Secret-Token`. Root на VPS (и хостер) может их читать. Ожидание:
сказать это явно, плюс требование к расположению VPS (ТЗ §9.1 п.1, 152-ФЗ; на стенде — сервер в РФ,
Д1) либо осознанное решение оператора в `DECISIONS.md`.

**[MINOR-6] infra/tunnel/pc/docker-compose.tunnel.yml:23-37 (Caddy ПК) — API видит схему `http`.**
Caddy на ПК не доверяет входящему `X-Forwarded-Proto: https` от VPS (пир — контейнер туннеля) и
передаёт API `X-Forwarded-Proto: http`. Uvicorn с `--proxy-headers` считает запросы HTTP-запросами.
Сейчас абсолютных адресов из запроса не строится, но автоматические переадресации Starlette (лишний
`/` в конце) уйдут на `http://<IP>/…` и сломаются в Mini App. Ожидание: в `caddy-http.sh` добавить
`trusted_proxies` для сети `edge` либо `header_up X-Forwarded-Proto https` в варианте для ПК. Или
записать это как известное ограничение.

**[MINOR-7] infra/tunnel/pc/Start-Local.ps1:33-49; docs/LOCAL.md:83 — права `.env` и `secrets\` в Windows.**
`gen_secrets.py` делает `chmod 600`, но в Windows это ничего не даёт. Каталог `C:\work\…`, который
рекомендует `LOCAL.md`, наследует от `C:\` правило «Прошедшие проверку: изменение». Значит, токен
бота и ключи шифрования доступны любой другой учётной записи на ПК. Для каталога ключа и копий это
уже учтено (`icacls /inheritance:r`). Ожидание: такой же `icacls` для `.env` и `secrets\` после
`gen_secrets`. Попутно: в Windows `gen_secrets.py:111-113` при каждом запуске печатает «права
исправлены».

**[MINOR-8] docs/DECISIONS.md — нет записи о решении оператора.** Не записаны: проект на ПК с реальными
данными, VPS как точка выхода, сертификат на IP с профилем `shortlived`, толкование АР-4 для базы ПК.
Ожидание: строка АР-NN (CLAUDE.md: «Решения оператора и архитектурные выборы»). Там же — ссылки из
`ROADMAP.md`, если набор входит в план.

**[MINOR-9] backend/tests/test_local_tunnel.py:430-442, 508-529 — то, что агент VPS выполняет буквально, тестами не покрыто.**
Из `VPS_TUNNEL_SETUP.md` проверяется только строка `authorized_keys`. Caddyfile (`:135-180`) и блок
`Match` (`:83-98`) в документе ни с чем не сверяются. `caddy adapt` проверяет только шаблон, и тот
пропускается, если caddy нет (в этой среде его нет). Ожидание: тест извлекает блоки ```` ```caddyfile ````
и Match из документа и сравнивает их с шаблонами (после подстановки IP и значений по умолчанию).
`caddy adapt` должен быть обязательным в CI: образ `caddy:2.10-alpine` или бинарник в job.

**[MINOR-10] infra/tunnel/pc/Test-Local.ps1:47 — ложные срабатывания.** `timed out` и `Connection refused`
ищутся в последних 50 строках журнала. После кратковременного обрыва, когда туннель уже
восстановился, проверка всё равно сообщает о сбое. Ожидание: искать только строки после последнего
`tunnel: …` (момент старта) или смотреть свежесть по `docker inspect .State.StartedAt`.

**[MINOR-11] infra/tunnel/pc/docker-compose.tunnel.yml:24; docs/LOCAL.md:41 — минимальная версия Compose.**
`!override` поддерживается с Docker Compose 2.24.4. В требованиях §0 версия не указана. Ожидание:
указать «Docker Desktop с Compose ≥ 2.24.4» (`docker compose version`).

**[MINOR-12] docs/LOCAL.md:48-50 — URL Mini App на голом IP.** Примет ли BotFather или Telegram адрес
`https://<IP>/` для Mini App, на практике не проверено (вебхук на IP Telegram поддерживает).
Ожидание: оговорка и запасной путь, если BotFather отклонит IP, — домен (§9).

## Что проверено и в порядке

- Туннель слушает только loopback: `-R 127.0.0.1:${PORT}:caddy:8080` (`tunnel-entrypoint.sh:55`), а
  `permitlisten="127.0.0.1:18080"`, `PermitListen`, `GatewayPorts no` на VPS дают ещё два уровня
  защиты. Прямые пробросы закрыты `AllowTcpForwarding remote` + `PermitOpen none`. Для `ssh -N`
  `ForceCommand`/`command="/bin/false"` корректны. `ClientAlive*` в `Match` допустимы.
- `StrictHostKeyChecking=yes` по `known_hosts` из каталога ключа, `GlobalKnownHostsFile=/dev/null`,
  `UpdateHostKeys=no`, `BatchMode`, `IdentitiesOnly`, `ExitOnForwardFailure`, `ServerAlive*`. Ключ из
  тома Windows (права 0777) копируется в tmpfs с правами 600 и `umask 077`. Процесс не root,
  `read_only`, `cap_drop ALL`, только сеть `edge`, доступа к `data` нет.
- `known_hosts` пишется без BOM и с LF (`New-TunnelKey.ps1:63`). Формат строки проверяется, в том
  числе вариант `[IP]:порт`.
- Compose-дополнение: снимает 80/443 через `!override`, оставляет только `127.0.0.1:8080`; образ,
  env-guard, `read_only` и сети стенда не тронуты (подтверждено `docker compose config`). Пути
  относительно `infra/deploy` разрешаются верно. `FEELINGS_SECRETS_DIR` указывает на
  `infra/tunnel/pc/secrets`.
- `caddy-http.sh` меняет ровно две строки и отказывает с кодом 78 при любом изменении стендового
  Caddyfile. CRLF допускается. Заголовки безопасности, пределы тела и фильтр журнала стенда
  сохраняются.
- Caddyfile на VPS: `flush_interval -1` для SSE, `request_body 22MiB` (наибольший предел
  приложения), `default_sni` для клиентов без SNI, явный `issuer acme` (иначе для IP будет внутренний
  центр), сначала staging, затем боевой.
- В Git нет секретов, приватных ключей и настоящих IP (тест `:611`). Контексты сборки не захватывают
  `.env`/`secrets`.
- `.env.pc.example`: только `staging`, секреты пустые, набор переменных включает все переменные
  стенда. `FEELINGS_TLS=tls-on-vps` — техническая заглушка под `:?`; строка удаляется, а со стендовым
  compose отдельно такое значение отказывает, а не подставляет «боевое».
- `gen_secrets.py --example`: обратно совместим, стендовые тесты зелёные.
- Тесты проверяют суть: настоящий `sh` с подставным `ssh` (аргументы и права копии ключа), отказ без
  ключа, `known_hosts` и каждой переменной, отказ `caddy-http.sh` на изменённом Caddyfile. Ничего не
  ослаблено.

## Итог

BLOCKER — 0, MAJOR — 2 (MAJOR-1: две несовместимые процедуры настройки VPS в документации; MAJOR-2:
миграции на базе с реальными данными без подтверждения и резервной копии), MINOR — 12.

ВЕРДИКТ: НА ИСПРАВЛЕНИЕ
