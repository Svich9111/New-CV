# Тестовый запуск на ПК оператора с выходом в сеть через VPS

> **Это не стенд и не продуктив.** Тестовый бот, только для проверки на себе и знакомых.
> Проект целиком работает на ПК оператора (Windows 11, Docker Desktop + WSL2). VPS — только точка
> выхода в сеть: принимает HTTPS и пересылает запросы в обратный SSH-туннель, который открывает сам
> ПК. На VPS нет ни данных, ни ключей проекта.

```
Telegram ──HTTPS──▶ VPS: Caddy, сертификат Let's Encrypt на IP (профиль shortlived)
                     │  reverse_proxy → 127.0.0.1:18080 (только локальный интерфейс VPS)
                     ◀══ обратный SSH-туннель (его открывает ПК, исходящее подключение) ══┐
ПК: tunnel ─▶ caddy:8080 (HTTP, Mini App, тот же Caddyfile, что у стенда) ─▶ api ─▶ postgres, redis
                                                                     воркеры ─┘
```

Набор — тот же комплект, что у тестового стенда (`docs/DEPLOY.md`), плюс дополнение для ПК:

| Файл | Что |
| --- | --- |
| `infra/deploy/docker-compose.prod.yml` | Основной комплект: API, воркеры, PostgreSQL + pgvector, Redis, Caddy, разовые `db-init`/`migrate`/`db-roles` |
| `infra/tunnel/pc/docker-compose.tunnel.yml` | Дополнение: Caddy без TLS и без портов 80/443 (только `127.0.0.1:8080`), контейнер `tunnel` |
| `infra/tunnel/pc/caddy-http.sh` | Запускает Caddy ПК с Caddyfile стенда, переведённым на HTTP `:8080` (меняются ровно 2 строки) |
| `infra/tunnel/pc/tunnel.Dockerfile`, `tunnel-entrypoint.sh` | Клиент OpenSSH (alpine), обратный порт, строгая проверка ключа VPS |
| `infra/tunnel/pc/.env.pc.example` | Шаблон `.env` для ПК (без значений секретов) |
| `infra/tunnel/pc/*.ps1` | `New-TunnelKey`, `Start-Local`, `Stop-Local`, `Test-Local`, `Backup-Local` |
| `infra/tunnel/vps/` | Справочно для VPS: `Caddyfile`, `authorized_keys.example`, `sshd_config-feelings-tunnel.conf`, `nginx-acme.conf.example` |
| `docs/VPS_TUNNEL_SETUP.md` | Задание агенту на VPS (настройка VPS — по нему) |

Фиксированные параметры: пользователь туннеля на VPS `feelings-tunnel`, порт туннеля на VPS
`127.0.0.1:18080`, порт SSH VPS — `VPS_SSH_PORT` (по умолчанию 22).

## 0. До начала

1. **Контакты помощи (АР-33) — обязательно.** На ПК работает тот же режим, что на стенде
   (`FEELINGS_ENV=staging`): API **не стартует**, пока в `backend/app/help_contacts.json` не
   внесены и не проверены линии помощи (`"verified_by_operator": true`), — ТЗ §9.3, принцип 7.
   Порядок — `docs/DEPLOY.md` §0, `docs/ADMIN.md` §8. `Start-Local.ps1` проверяет это до запуска.
   Режимы `dev`/`local` здесь не используются: точка входа контейнеров их отклоняет.
2. **Тестовый бот** в @BotFather — отдельный, не продуктивный (§1).
3. **Ключ OpenRouter.** Режима «без модели» у сервиса нет (см. «Без ключа модели» ниже).
4. **Windows 11:** Docker Desktop (бэкенд WSL2), Git for Windows, «Клиент OpenSSH» (обычно уже
   установлен: `ssh-keygen -?` в PowerShell).

## 1. BotFather

1. `/newbot` → имя и `username` тестового бота (например, `feelings_test_xxx_bot`). Токен — только
   в `.env` на ПК (§4), никуда не пересылать.
2. Mini App: `/mybots` → бот → **Bot Settings → Configure Mini App → Enable Mini App**, URL —
   `https://203.0.113.10/` (ваш IP VPS; с доменом — `https://домен/`). Кнопку меню и вебхук скрипт
   задаёт сам (`Start-Local.ps1 -RegisterWebhook`).

## 2. VPS

Настройку делает агент на VPS по **`docs/VPS_TUNNEL_SETUP.md`** (пользователь туннеля, sshd,
Caddy ≥ 2.10 с сертификатом на IP — сначала staging Let's Encrypt, затем боевой). Справочные
файлы для сверки — `infra/tunnel/vps/`:

- `Caddyfile` — сайт `{$FEELINGS_PUBLIC_HOST}` (IP, позже домен), `issuer acme` с
  `profile shortlived`, каталог ACME — `dir` (staging задаётся переменной `FEELINGS_ACME_DIR`),
  `reverse_proxy 127.0.0.1:18080`, без журнала доступа, журнал ошибок без адреса и заголовков
  запроса (там токены приглашений и секрет вебхука — при выключенном ПК каждый вебхук даёт 502 и
  строку в журнале). Проверен `caddy adapt` (Caddy 2.10.0): для IP без явного `issuer acme`
  Caddy выдаёт собственный (недоверенный) сертификат — указывать issuer обязательно;
- `authorized_keys.example` — строка ключа: `restrict,port-forwarding,permitlisten="127.0.0.1:18080",command="/bin/false"`
  (OpenSSH ≥ 7.8);
- `sshd_config-feelings-tunnel.conf` — блок `Match User feelings-tunnel` (второй уровень:
  `AllowTcpForwarding remote` и `PermitOpen none` запрещают прямые пробросы `-L`, которые
  `port-forwarding` в authorized_keys разрешил бы, `GatewayPorts no`, `ClientAliveInterval 15` — порт
  оборванного туннеля освобождается за ~45 с).

Проверка staging перед боевым: на VPS `FEELINGS_ACME_DIR=https://acme-staging-v02.api.letsencrypt.org/directory`
(`sudo systemctl edit caddy` → `[Service]` `Environment=…`), `sudo caddy validate …`, `reload`, в
журнале — выпуск сертификата staging для IP; затем переменную убрать, `reload` — боевой.
`Test-Local.ps1` на staging-сертификате честно скажет «сертификат НЕ принят Windows».

От агента VPS нужны: внешний IPv4, порт SSH, строка `ssh-keyscan -t ed25519 -p <порт> <IP>` и
отпечаток `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`.

## 3. ПК: код и ключ туннеля

```powershell
# каталог без пробелов и кириллицы; LF в скриптах для контейнеров сохраняет .gitattributes
git clone <адрес репозитория> C:\work\feelings
cd C:\work\feelings
Set-ExecutionPolicy -Scope Process Bypass          # разрешить скрипты в этом окне
.\infra\tunnel\pc\New-TunnelKey.ps1
```

Скрипт создаёт `%USERPROFILE%\.feelings-tunnel\id_ed25519` (вне репозитория, доступ — только вашей
учётной записи; без парольной фразы — туннель поднимается без человека, а на VPS ключ умеет только
открыть `127.0.0.1:18080`) и печатает строку для `authorized_keys`: в ней **только публичный** ключ —
её и передайте агенту VPS.

Когда агент VPS пришлёт строку `ssh-keyscan` и отпечаток:

```powershell
.\infra\tunnel\pc\New-TunnelKey.ps1 -KnownHostsLine '203.0.113.10 ssh-ed25519 AAAA…'
```

Скрипт запишет `known_hosts` рядом с ключом и покажет отпечаток — **сверьте** его с присланным.
Не совпал — не продолжайте. Туннель проверяет ключ VPS строго (`StrictHostKeyChecking=yes`):
незнакомый или изменившийся ключ сервера — отказ подключения.

## 4. ПК: `.env`

```powershell
.\infra\tunnel\pc\Start-Local.ps1      # первый запуск создаст .env и остановится
notepad .\infra\tunnel\pc\.env
```

Первый запуск создаёт `infra\tunnel\pc\.env` из `.env.pc.example` и заполняет случайные секреты
(`infra/deploy/gen_secrets.py` — через `py`, если установлен Python для Windows, иначе в контейнере python: пароли ролей БД, секрет вебхука и сессии,
ключи шифрования, ключ отпечатков памяти; пароль суперпользователя БД — `infra\tunnel\pc\secrets\`).
Значения не печатаются. `.env` и `secrets\` в Git не попадают (`.gitignore`).

Вписать вручную:

| Переменная | Значение |
| --- | --- |
| `FEELINGS_DOMAIN` | IP VPS: `203.0.113.10` (без `https://` и `/`) |
| `VPS_HOST` | тот же IP — адрес для SSH (при переходе на домен не меняется) |
| `VPS_SSH_PORT` | порт SSH VPS (22) |
| `TUNNEL_KEY_DIR` | путь из вывода `New-TunnelKey.ps1`, прямые слеши: `C:/Users/<имя>/.feelings-tunnel` |
| `FEELINGS_TELEGRAM_BOT_TOKEN`, `FEELINGS_BOT_USERNAME` | тестовый бот (§1), имя без `@` |
| `OPENROUTER_API_KEY` | ключ OpenRouter |

Копию `.env` и `secrets\` сохраните отдельно (менеджер паролей, зашифрованный носитель): без
`FEELINGS_ENCRYPTION_KEYS` резервная копия базы бесполезна.

## 5. Запуск

```powershell
.\infra\tunnel\pc\Start-Local.ps1                    # сборка, база, миграции, сервисы, туннель
.\infra\tunnel\pc\Test-Local.ps1                     # п.6: всё ли отвечает
.\infra\tunnel\pc\Start-Local.ps1 -NoBuild -NoMigrate -RegisterWebhook   # бот: кнопка меню, команды, вебхук
```

`Start-Local.ps1` поднимает PostgreSQL и Redis, выполняет `db-init`, миграции и роли входа — только
в **локальной базе этого ПК** (том Docker `feelings-pc_pgdata`), затем API, воркеры, Caddy и туннель,
и ждёт, пока все станут `healthy`. Повторный запуск безопасен. `-RegisterWebhook` — после того как
`https://<IP>/` отвечает (п.6, шаг 4): Telegram проверяет сертификат при регистрации.

**Автозапуск:** Docker Desktop → Settings → General → «Start Docker Desktop when you sign in to your
computer». У всех сервисов `restart: unless-stopped`: после входа в Windows поднимаются база, API,
воркеры и туннель сами. Docker Desktop стартует только после входа пользователя в Windows — без
входа (после перезагрузки) сервис недоступен.

## 6. Проверка

`.\infra\tunnel\pc\Test-Local.ps1`:

1. `docker compose ps` — все сервисы `healthy` (туннель — `running`);
2. `http://127.0.0.1:8080/api/v1/health` и `/` — 200 (этот адрес доступен только с самого ПК);
3. контейнер `tunnel` работает, в журнале нет `Permission denied`, `Host key verification failed`,
   `remote port forwarding failed`;
4. `https://<IP>/` — TLS-сертификат принят Windows (издатель, срок), `/api/v1/health` и `/` — 200;
   502 — VPS жив, туннель до ПК не поднят;
5. `getWebhookInfo` — адрес вебхука `https://<IP>/api/v1/telegram/webhook`, очередь, последняя
   ошибка доставки. Токен не печатается.

Затем в Telegram: `/start` у тестового бота → кнопка «Открыть» → Mini App.

**Если не работает:**

| Признак | Причина и что делать |
| --- | --- |
| `docker compose logs tunnel`: `Host key verification failed` | нет/не тот `known_hosts`: §3, сверить отпечаток. Ключ VPS сменился без вашего ведома — не обходить, выяснить |
| `Permission denied (publickey)` | строка ключа не в `authorized_keys` на VPS, неверный `TUNNEL_USER`/права файла на VPS |
| `remote port forwarding failed for listen port 18080` | порт 18080 на VPS занят прежним подключением: с `ClientAliveInterval 15` из `sshd_config-feelings-tunnel.conf` освобождается за ~45 с, без него — может держаться часами. Либо не совпал `permitlisten` |
| `https://<IP>/` — 502 | туннель не поднят или ПК выключен |
| API `Exited`/`Restarting` | `docker compose … logs api`: контакты помощи (§0) или пустая переменная (имя — в журнале) |
| Воркеры `Restarting (78)` | ошибка настройки — `docs/DEPLOY.md` §4, таблица причин |

Команда `docker compose` для ручных действий (из корня репозитория):

```powershell
docker compose --env-file infra/tunnel/pc/.env -f infra/deploy/docker-compose.prod.yml -f infra/tunnel/pc/docker-compose.tunnel.yml <команда>
```

`config`, `docker inspect` и `env` в контейнере показывают секреты из `.env` — вывод никуда не
прикладывать.

## 7. Остановка

```powershell
.\infra\tunnel\pc\Stop-Local.ps1 -TunnelOnly   # закрыть выход в сеть; локально всё работает
.\infra\tunnel\pc\Stop-Local.ps1               # остановить всё; данные (том pgdata) сохраняются
```

## 8. Когда ПК выключен (или спит, или нет сети)

- `https://<IP>/` отвечает **502**: Mini App не открывается, сообщения отправить нельзя.
- Вебхуки Telegram не доставляются (502) — Telegram хранит необработанные обновления и повторяет
  их около **суток**; после включения ПК команды `/start` дойдут с опозданием, более старые
  пропадут. Боту ничего не теряется из данных пар — их на VPS нет.
- Уведомления партнёру и обработка отправленных сообщений (воркеры) продолжатся с места
  остановки после включения: очередь в базе на ПК.
- После включения: вход в Windows → Docker Desktop → контейнеры и туннель сами. Отключите
  спящий режим ПК на время теста.

## 9. Переход на домен

1. DNS: `A домен → IP VPS`.
2. VPS: `FEELINGS_PUBLIC_HOST=домен` (`sudo systemctl edit caddy`), `validate`, `reload`.
   Профиль `shortlived` годится и для домена; вариант «убрать `tls` целиком» из
   `docs/VPS_TUNNEL_SETUP.md` тоже рабочий (обычный 90-дневный сертификат).
3. ПК: в `infra\tunnel\pc\.env` — `FEELINGS_DOMAIN=домен` (единственная правка на ПК; `VPS_HOST` и
   `known_hosts` остаются с IP), затем `Start-Local.ps1 -NoBuild -NoMigrate -RegisterWebhook`
   (новый адрес Mini App у API и воркера уведомлений, вебхук и кнопка меню бота).
4. BotFather: URL Mini App → `https://домен/`.

## 10. Если на VPS 80/443 уже заняты (nginx)

Порт 80 (или 443) нужен Let's Encrypt для проверки. Вариант без перестройки nginx —
`infra/tunnel/vps/nginx-acme.conf.example`: nginx на 80 передаёт в Caddy только
`/.well-known/acme-challenge/`, Caddy слушает HTTPS на **8443** (`CADDY_HTTP_PORT=8081`,
`CADDY_HTTPS_PORT=8443`; 8443 — разрешённый Telegram порт вебхуков), на ПК
`FEELINGS_DOMAIN=203.0.113.10:8443`. Справочно, на живом VPS не проверялось.

## Без ключа модели

Режима «без модели» в работающем сервисе нет: `app.ai.stub` и `python -m app.ai.demo --offline` —
только для тестов и консольного прототипа, в API и воркеры не подключаются. Без
`OPENROUTER_API_KEY` комплект не запускается (`:?` в compose), а сервис без ключа отвечал бы
ошибкой и не запускал бы воркер памяти. Если нужен показ интерфейса без модели — это продуктовая
задача ИИ-ядра (переключатель поставщика на `ScriptedProvider` только при `staging`/`dev`), её
решает оператор и делает A3, не A7.

## Безопасность

- **VPS не хранит данных и ключей проекта**: только Caddy (сертификат VPS) и публичный ключ
  туннеля. Токен бота, ключи шифрования, база, `.env` — только на ПК. Журнал Caddy на VPS — без
  адресов запросов и заголовков, IP укорочены.
- **Туннель слушает только `127.0.0.1:18080` на VPS** (`-R 127.0.0.1:…`, `permitlisten`,
  `GatewayPorts no`); снаружи порт закрыт. Ключ туннеля на VPS умеет только это: ни консоли, ни
  других портов, ни прямых пробросов.
- **ПК не открывает входящих портов**: туннель — исходящее подключение. Caddy ПК опубликован только
  на `127.0.0.1:8080`; PostgreSQL и Redis — во внутренней сети Docker без портов.
- **Ключ VPS проверяется строго** (known_hosts, сверка отпечатка) — подменённый VPS не получит
  трафик.
- Ключ туннеля без парольной фразы — храните каталог `.feelings-tunnel` только у себя; утечка ключа
  = возможность принимать трафик на 127.0.0.1:18080 VPS вместо ПК (при выключенном ПК). Смена:
  удалить ключ, `New-TunnelKey.ps1`, новая строка в `authorized_keys`, старую удалить.
- **Данные лежат на ПК** (том Docker). Это тексты реальных людей — **только тест на себе и
  знакомых**, с их согласия; не продуктив (152-ФЗ: продуктив — задача 4.7). Диск ПК — с
  шифрованием (BitLocker), учётная запись Windows — с паролем.
- **Резервные копии:** `.\infra\tunnel\pc\Backup-Local.ps1` → `%USERPROFILE%\feelings-backups`
  (`pg_dump -Fc`, копии старше 30 дней удаляются). Копию `.env`/`secrets\` хранить отдельно от
  копий базы. Восстановление — как на стенде (`docs/DEPLOY.md` §10) с командой `docker compose`
  из п.6; на ПК не проверялось.
- Удаление всего: `Stop-Local.ps1`, затем `docker volume rm feelings-pc_pgdata feelings-pc_caddy_data feelings-pc_caddy_config`;
  на VPS — откат из `docs/VPS_TUNNEL_SETUP.md`.
