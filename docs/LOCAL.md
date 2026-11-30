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
| `infra/tunnel/pc/caddy-http.sh` | Запускает Caddy ПК с Caddyfile стенда, переведённым на HTTP `:8080` (ровно три правки: адрес сайта, без `tls`, доверие заголовкам от туннеля) |
| `infra/tunnel/pc/tunnel.Dockerfile`, `tunnel-entrypoint.sh` | Клиент OpenSSH (alpine), обратный порт, строгая проверка ключа VPS |
| `infra/tunnel/pc/.env.pc.example` | Шаблон `.env` для ПК (без значений секретов) |
| `infra/tunnel/pc/*.ps1` | `New-TunnelKey`, `Start-Local`, `Stop-Local`, `Test-Local`, `Backup-Local` |
| `docs/VPS_TUNNEL_SETUP.md` | Задание агенту на VPS — **единственная** процедура настройки VPS |
| `infra/tunnel/vps/` | Справочные копии для сверки с `VPS_TUNNEL_SETUP.md`: `Caddyfile`, `authorized_keys.example`, `sshd_config-feelings-tunnel.conf`, `nginx-acme.conf.example` |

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
4. **Windows 11:** Docker Desktop (бэкенд WSL2) с **Docker Compose 2.24.4 или новее**
   (`docker compose version`: тег `!override` в дополнении для ПК читается только с этой версии;
   `Start-Local.ps1` проверяет сам), Git for Windows, «Клиент OpenSSH» (обычно уже установлен:
   `ssh-keygen -?` в PowerShell).
5. **Решение оператора** о запуске на ПК с выходом через VPS — `docs/DECISIONS.md`, АР-59 (ждёт
   подтверждения): там же толкование АР-4 для базы ПК и вопрос о расположении VPS (раздел
   «Безопасность»).

## 1. BotFather

1. `/newbot` → имя и `username` тестового бота (например, `feelings_test_xxx_bot`). Токен — только
   в `.env` на ПК (§4), никуда не пересылать.
2. Mini App: `/mybots` → бот → **Bot Settings → Configure Mini App → Enable Mini App**, URL —
   `https://203.0.113.10/` (ваш IP VPS; с доменом — `https://домен/`). Кнопку меню и вебхук скрипт
   задаёт сам (`Start-Local.ps1 -RegisterWebhook`).
3. **Голый IP не проверен на практике.** Вебхук на IP-адрес Telegram поддерживает, а примет ли
   BotFather адрес Mini App вида `https://<IP>/` (и откроет ли его клиент Telegram), не
   проверялось. Если BotFather отклонит адрес или Mini App не откроется — запасной путь: домен
   (§9), затем URL Mini App `https://домен/`.

## 2. VPS

Настройку делает агент на VPS **только** по `docs/VPS_TUNNEL_SETUP.md` — других процедур нет:
пользователь туннеля, блок `Match` в sshd, Caddy ≥ 2.10 с сертификатом Let's Encrypt на IP
(профиль `shortlived`), сначала staging, затем боевой. Файл `/etc/caddy/Caddyfile` на VPS записан
**буквально**: адрес сайта, `default_sni`, каталог ACME (`dir`), при необходимости `bind`, порты.
Переменных окружения у Caddy на VPS нет; всё, что меняется позже (staging → боевой, переход на
домен, вариант с nginx, `bind`), — правка этих строк в `/etc/caddy/Caddyfile`, затем
`sudo caddy validate --config /etc/caddy/Caddyfile` и `sudo systemctl reload caddy` (разделы
`VPS_TUNNEL_SETUP.md`). Справочные копии в `infra/tunnel/vps/` — тот же текст с адресом
203.0.113.10; совпадение с документом проверяют тесты.

Что важно знать о настройке VPS (подробности — в `VPS_TUNNEL_SETUP.md`):

- для IP нужен явный `issuer acme` (иначе Caddy выдаёт собственный недоверенный сертификат),
  `reverse_proxy 127.0.0.1:18080` без буферизации, журнала доступа нет, журнал ошибок — без адреса
  и заголовков запроса (там токены приглашений и секрет вебхука: при выключенном ПК каждый
  вебхук даёт 502 и строку в журнале);
- если 80/443 на VPS уже слушает другой процесс на **другом** адресе (например, Tailscale на
  адресе tailnet), Caddy слушает только внешний адрес — директива `bind` (шаг 4, «Если 443 занят на
  другом адресе»); если 80/443 заняты на всех адресах — §10;
- строка ключа в `authorized_keys`: `restrict,port-forwarding,permitlisten="127.0.0.1:18080",command="/bin/false"`
  (OpenSSH ≥ 7.8); блок `Match User feelings-tunnel` запрещает прямые пробросы `-L`
  (`AllowTcpForwarding remote`, `PermitOpen none`), `GatewayPorts no`, `ClientAliveInterval 15` —
  порт оборванного туннеля освобождается за ~45 с. Глобальные настройки sshd не меняются.

`Test-Local.ps1` на staging-сертификате честно скажет «сертификат НЕ принят Windows» — это
ожидаемо до перехода на боевой каталог.

От агента VPS нужны: внешний IPv4, порт SSH, строка `ssh-keyscan` и отпечаток
`ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` (шаг 6 `VPS_TUNNEL_SETUP.md`).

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
Значения не печатаются. `.env` и `secrets\` в Git не попадают (`.gitignore`). Права на них
`Start-Local.ps1` при каждом запуске оставляет только вашей учётной записи Windows (`icacls`,
наследование от `C:\` отключено): иначе токен бота и ключи шифрования читала бы любая учётная
запись ПК.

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
.\infra\tunnel\pc\Start-Local.ps1 -Migrate           # первый запуск: база пуста — схема с подтверждением и копией
.\infra\tunnel\pc\Test-Local.ps1                     # п.6: всё ли отвечает
.\infra\tunnel\pc\Start-Local.ps1 -NoBuild -RegisterWebhook   # бот: кнопка меню, команды, вебхук
```

`Start-Local.ps1` поднимает PostgreSQL и Redis, сверяет ревизию базы с ревизией кода
(`alembic current` / `alembic heads`, только чтение), затем API, воркеры, Caddy и туннель и ждёт,
пока все станут `healthy`. Повторный запуск безопасен. `-RegisterWebhook` — после того как
`https://<IP>/` отвечает (п.6, шаг 4): Telegram проверяет сертификат при регистрации.

**Миграции — только с ключом `-Migrate`** (CLAUDE.md, RoadMap §4; толкование АР-4 для базы ПК —
`docs/DECISIONS.md`, АР-59, ждёт подтверждения оператора). В базе ПК лежат тексты реальных людей,
поэтому:

- без `-Migrate` скрипт схему не меняет. Если база отстаёт от кода или пуста, он останавливается до
  запуска сервисов и просит запустить с `-Migrate`;
- с `-Migrate` скрипт показывает ревизию базы и ревизию кода и спрашивает подтверждение (ввести
  `да`). Затем **обязательно** делает резервную копию базы (`Backup-Local.ps1`); не получилась —
  отказ, миграций нет. Только после этого выполняются `db-init`, миграции и роли входа — в
  **локальной базе этого ПК** (том Docker `feelings-pc_pgdata`);
- **первый запуск** на пустой базе — тоже с `-Migrate`: ревизия базы будет «не определена», копия
  пустой базы всё равно делается;
- после `git pull` с новыми миграциями обычный запуск остановится с подсказкой: перед `-Migrate`
  убедитесь, что копия `.env` и `secrets\` сохранена (§4).

**Автозапуск:** Docker Desktop → Settings → General → «Start Docker Desktop when you sign in to your
computer». У всех сервисов `restart: unless-stopped`: после входа в Windows поднимаются база, API,
воркеры и туннель сами. Docker Desktop стартует только после входа пользователя в Windows — без
входа (после перезагрузки) сервис недоступен.

## 6. Проверка

`.\infra\tunnel\pc\Test-Local.ps1`:

1. `docker compose ps` — все сервисы `healthy` (туннель — `running`);
2. `http://127.0.0.1:8080/api/v1/health` и `/` — 200 (этот адрес доступен только с самого ПК);
3. контейнер `tunnel` работает, в журнале **текущего запуска** контейнера (с момента последнего
   перезапуска; каждый обрыв — новый запуск, давние восстановленные обрывы не учитываются) нет
   `Permission denied`, `Host key verification failed`, `remote port forwarding failed`;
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
2. VPS: агент VPS по разделу «Переход на домен позже» `docs/VPS_TUNNEL_SETUP.md` заменяет IP на
   домен в `/etc/caddy/Caddyfile` — в адресе сайта и в `default_sni` (`bind`, если включён, не
   меняется), затем `validate` и `reload`. Профиль `shortlived` годится и для домена; вариант
   «убрать `tls` целиком» тоже рабочий (обычный 90-дневный сертификат).
3. ПК: в `infra\tunnel\pc\.env` — `FEELINGS_DOMAIN=домен` (единственная правка на ПК; `VPS_HOST` и
   `known_hosts` остаются с IP), затем `Start-Local.ps1 -NoBuild -RegisterWebhook`
   (новый адрес Mini App у API и воркера уведомлений, вебхук и кнопка меню бота).
4. BotFather: URL Mini App → `https://домен/`.

## 10. Если на VPS 80/443 уже заняты (nginx)

Если 80/443 заняты только на другом адресе (Tailscale и т. п.), достаточно `bind` (§2). Если они
заняты на всех адресах, агент VPS выполняет раздел «Если 80/443 заняты nginx»
`docs/VPS_TUNNEL_SETUP.md`: в общий блок `/etc/caddy/Caddyfile` добавляются строки `http_port 8081` и
`https_port 8443`, nginx на 80 передаёт в Caddy только `/.well-known/acme-challenge/`
(`infra/tunnel/vps/nginx-acme.conf.example`), Caddy принимает HTTPS на **8443** (разрешённый
Telegram порт вебхуков). На ПК — `FEELINGS_DOMAIN=203.0.113.10:8443`. Справочно, на живом VPS не
проверялось.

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
- **Но трафик через VPS идёт в открытом виде.** TLS завершается на VPS: в памяти Caddy на VPS
  расшифрованы `initData` Telegram, тексты сообщений, токены приглашений и заголовок
  `X-Telegram-Bot-Api-Secret-Token`. Root на VPS и хостер VPS технически могут их прочитать (дальше
  к ПК они идут уже внутри SSH). Поэтому VPS — только ваш собственный, с доступом только у вас, и
  его расположение — часть решения о данных: ТЗ §9.1 п.1 и 152-ФЗ требуют хранить данные
  россиян в РФ (на стенде — сервер в РФ, допущение Д1). Хранения на VPS нет, но обработка
  (пересылка) идёт там; VPS вне РФ — только осознанным решением оператора
  (`docs/DECISIONS.md`, АР-59).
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
- Перед каждой миграцией `Start-Local.ps1 -Migrate` делает копию сам (§5).
- Удаление всего: `Stop-Local.ps1`, затем `docker volume rm feelings-pc_pgdata feelings-pc_caddy_data feelings-pc_caddy_config`;
  на VPS — откат из `docs/VPS_TUNNEL_SETUP.md`.
