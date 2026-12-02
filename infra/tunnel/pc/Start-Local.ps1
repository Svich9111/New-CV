<#
.SYNOPSIS
  Поднимает «Чувства AI» на ПК оператора и туннель на VPS одной командой (docs/LOCAL.md, шаг 5).

.DESCRIPTION
  1. Нет infra\tunnel\pc\.env — создаёт его из .env.pc.example и заполняет случайные секреты
     (infra/deploy/gen_secrets.py — через лаунчер py, если Python для Windows установлен, иначе в
     контейнере python; значения не печатаются). Права .env и secrets\ — только текущей учётной
     записи Windows (icacls).
  2. Проверяет: Docker Compose 2.24.4 или новее; заполнены переменные, которые вписывает оператор;
     есть ключ туннеля и known_hosts; контакты помощи проверены оператором (АР-33, иначе API не
     стартует) — или, временно, включён FEELINGS_HELP_CONTACTS_UNVERIFIED_ACK (АР-60: тогда
     вместо отказа заметное предупреждение с напоминанием Б-109). Модель-заглушка
     (FEELINGS_LLM_PROVIDER=stub, задача 5.0-stub): ключ OpenRouter не нужен, но нужен
     FEELINGS_LLM_STUB_ACK=true и не production; заметное предупреждение — только для проверки
     интерфейса на себе, не для людей.
  3. Собирает образы, поднимает PostgreSQL и Redis.
  4. Схема базы. По умолчанию миграции НЕ выполняются (CLAUDE.md, RoadMap §4, DECISIONS АР-4 и
     АР-59): скрипт сверяет ревизию базы с кодом и, если база отстаёт или пуста, останавливается.
     С -Migrate: показывает текущую и целевую ревизию, спрашивает подтверждение, делает резервную
     копию базы (резервная копия обязательна; не получилась — отказ) и только затем выполняет db-init,
     миграции и роли входа в ЛОКАЛЬНОЙ базе этого ПК. Первый запуск на пустой базе — тоже с -Migrate.
  5. Поднимает API, воркеры, Caddy и туннель; ждёт готовности.
  6. С -RegisterWebhook — задаёт боту кнопку меню Mini App, команды и вебхук
     https://<FEELINGS_DOMAIN>/api/v1/telegram/webhook (секреты берутся внутри контейнера API).

  Повторный запуск безопасен. После перезагрузки Windows Docker Desktop с автозапуском поднимает
  контейнеры сам (restart: unless-stopped) — скрипт нужен только после обновления кода.

.PARAMETER Migrate
  Применить миграции: показать ревизии, запросить подтверждение («да»), сделать копию базы
  и выполнить db-init, миграции и роли входа.
.PARAMETER RegisterWebhook
  Зарегистрировать вебхук и кнопку меню бота (после того как https://<адрес>/ отвечает).
.PARAMETER NoBuild
  Не пересобирать образы.
#>
param(
    [switch]$Migrate,
    [switch]$RegisterWebhook,
    [switch]$NoBuild
)
. "$PSScriptRoot\_Common.ps1"
Set-Location $RepoRoot
Test-Docker
Test-ComposeVersion

if (-not (Test-Path $EnvFile)) {
    Write-Step 'создаю infra\tunnel\pc\.env и заполняю секреты (значения не печатаются)'
    $prev = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        if (Get-Command py -ErrorAction SilentlyContinue) {
            # Python для Windows (лаунчер py) — без Docker.
            & py -3 -I infra/deploy/gen_secrets.py --dir infra/tunnel/pc --example infra/tunnel/pc/.env.pc.example
        } else {
            & docker run --rm -v "${RepoRoot}:/repo" -w /repo python:3.12-slim `
                python -I infra/deploy/gen_secrets.py --dir infra/tunnel/pc --example infra/tunnel/pc/.env.pc.example
        }
        $code = $LASTEXITCODE
    } finally { $ErrorActionPreference = $prev }
    # Код 1 — секреты созданы, но остались переменные для ручного ввода.
    if ($code -gt 1) { throw "gen_secrets.py: код $code" }
}
# Токен бота, ключи шифрования, пароли БД — только этой учётной записи Windows (при каждом
# запуске: права могли сбросить копированием или распаковкой).
Protect-UserOnly $EnvFile
Protect-UserOnly (Join-Path $PcDir 'secrets')

$cfg = Read-DotEnv
# Модель (задача 5.0-stub): openrouter (по умолчанию) — нужен ключ; stub — заглушка без сети и без
# ключа, только с FEELINGS_LLM_STUB_ACK=true и не в production (те же правила проверяет сервер).
$llmProvider = "$($cfg['FEELINGS_LLM_PROVIDER'])"
if ($llmProvider -eq '') { $llmProvider = 'openrouter' }
if (@('openrouter', 'stub') -cnotcontains $llmProvider) {
    Write-Bad 'FEELINGS_LLM_PROVIDER: допустимы только openrouter и stub.'
    exit 2
}
$stubAck = "$($cfg['FEELINGS_LLM_STUB_ACK'])" -match '^(?i:1|on|t|true|y|yes)$'
$required = $ManualVars
if ($llmProvider -ceq 'stub') {
    if ($cfg['FEELINGS_ENV'] -ceq 'production') {
        Write-Bad 'FEELINGS_LLM_PROVIDER=stub запрещён при FEELINGS_ENV=production (модель-заглушка).'
        exit 2
    }
    if (-not $stubAck) {
        Write-Bad 'FEELINGS_LLM_PROVIDER=stub при staging — только вместе с FEELINGS_LLM_STUB_ACK=true (docs/LOCAL.md, «Без ключа модели»).'
        exit 2
    }
    $required = @($ManualVars | Where-Object { $_ -ne 'OPENROUTER_API_KEY' })
}
$missing = @($required | Where-Object { -not $cfg[$_] })
if ($missing.Count -gt 0) {
    Write-Bad "впишите в $EnvFile : $($missing -join ', ')"
    exit 2
}
if ($cfg['FEELINGS_DOMAIN'] -match '[/\s]' -or $cfg['FEELINGS_DOMAIN'] -match '^https?:') {
    throw 'FEELINGS_DOMAIN — только адрес без схемы и пути: 203.0.113.10 (или домен, или 203.0.113.10:8443).'
}
$keyDir = $cfg['TUNNEL_KEY_DIR']
foreach ($f in @('id_ed25519', 'known_hosts')) {
    if (-not (Test-Path (Join-Path $keyDir $f))) {
        Write-Bad "нет $keyDir\$f — запустите New-TunnelKey.ps1 (docs/LOCAL.md, шаг 3)"
        exit 2
    }
}
$contacts = Get-Content -Raw -Encoding UTF8 $HelpContacts | ConvertFrom-Json
# АР-60 (временно, Б-109): флаг отступления — только при FEELINGS_ENV=staging; те же истинные
# значения, что принимает сервер (pydantic: 1/on/t/true/y/yes без учёта регистра).
$unverifiedAck = "$($cfg['FEELINGS_HELP_CONTACTS_UNVERIFIED_ACK'])" -match '^(?i:1|on|t|true|y|yes)$'
if ($unverifiedAck -and $cfg['FEELINGS_ENV'] -cne 'staging') {
    Write-Bad 'FEELINGS_HELP_CONTACTS_UNVERIFIED_ACK допустим только при FEELINGS_ENV=staging (АР-60): иначе API не стартует.'
    exit 2
}
if (-not $contacts.verified_by_operator) {
    if (-not $unverifiedAck) {
        Write-Bad 'backend\app\help_contacts.json не проверен оператором (verified_by_operator: false).'
        Write-Bad 'При FEELINGS_ENV=staging API с ним не стартует (АР-33): внесите и проверьте линии помощи — docs/LOCAL.md, шаг 0.'
        Write-Bad 'Временное отступление для тестового запуска — FEELINGS_HELP_CONTACTS_UNVERIFIED_ACK=true в .env (АР-60).'
        exit 2
    }
    Write-Host ''
    Write-Host '  ##########################################################################' -ForegroundColor Yellow
    Write-Host '  ВНИМАНИЕ: контакты помощи НЕ проверены оператором (help_contacts.json, только 112).' -ForegroundColor Yellow
    Write-Host '  Запуск разрешён временно: FEELINGS_HELP_CONTACTS_UNVERIFIED_ACK=true (АР-60).' -ForegroundColor Yellow
    Write-Host '  Б-109: до продуктива и до тестирования с людьми вне круга оператора внесите и' -ForegroundColor Yellow
    Write-Host '  проверьте контакты (docs/LOCAL.md, шаг 0), затем удалите флаг из .env.' -ForegroundColor Yellow
    Write-Host '  ##########################################################################' -ForegroundColor Yellow
    Write-Host ''
} elseif ($unverifiedAck) {
    Write-Host '  Контакты помощи проверены — флаг FEELINGS_HELP_CONTACTS_UNVERIFIED_ACK больше не нужен: удалите его из .env (АР-60, Б-109).' -ForegroundColor Yellow
}

if ($llmProvider -ceq 'stub') {
    Write-Host ''
    Write-Host '  ##########################################################################' -ForegroundColor Yellow
    Write-Host '  ВНИМАНИЕ: МОДЕЛЬ-ЗАГЛУШКА (FEELINGS_LLM_PROVIDER=stub). Ответы агента — шаблоны' -ForegroundColor Yellow
    Write-Host '  с пометкой «[тест]», классификатор безопасности — правила по словам, не модель.' -ForegroundColor Yellow
    Write-Host '  Только для проверки интерфейса НА СЕБЕ. НЕ давайте этот запуск другим людям.' -ForegroundColor Yellow
    Write-Host '  Вернуть модель: FEELINGS_LLM_PROVIDER=openrouter и ключ OPENROUTER_API_KEY в .env.' -ForegroundColor Yellow
    Write-Host '  ##########################################################################' -ForegroundColor Yellow
    Write-Host ''
}

if (-not $NoBuild) {
    Write-Step 'сборка образов (первый раз — несколько минут)'
    Invoke-Dc build
}
Write-Step 'PostgreSQL и Redis'
Invoke-Dc up -d --wait postgres redis

# Ревизии схемы: alembic только читает (current/heads), ничего не меняет. На пустой базе (первый
# запуск, роли feelings_owner ещё нет) current завершается ошибкой — это «ревизия не определена».
Write-Step 'схема базы: ревизия базы и ревизия кода (alembic current / heads)'
$heads = Invoke-DcCapture --profile ops run --rm --no-deps -T migrate alembic heads
if ($heads.Code -ne 0) { Write-Host $heads.Text; throw "alembic heads: код $($heads.Code)" }
$target = @([regex]::Matches($heads.Text, '(?m)^(\S+) \(head\)') | ForEach-Object { $_.Groups[1].Value })
$current = Invoke-DcCapture --profile ops run --rm --no-deps -T migrate alembic current
$atHead = ($current.Code -eq 0) -and ($current.Text -match '(?m)^\S+ \(head\)')
if ($current.Code -eq 0) {
    $now = @([regex]::Matches($current.Text, '(?m)^([0-9A-Za-z_]+)( \(head\))?\s*$') | ForEach-Object { $_.Groups[1].Value })
    $nowText = if ($now.Count -gt 0) { $now -join ', ' } else { 'нет (схема не создана)' }
} else {
    $nowText = 'не определена (пустая база или нет роли feelings_owner — первый запуск)'
}
Write-Host "      ревизия базы: $nowText"
Write-Host "      ревизия кода: $($target -join ', ')"

if ($Migrate) {
    if ($atHead) { Write-Ok 'база уже на ревизии кода — миграции не нужны; db-init и роли входа выполню после копии' }
    Write-Host ''
    Write-Host 'Будут выполнены db-init (владелец схемы, расширение vector), миграции до ревизии кода и' -ForegroundColor Yellow
    Write-Host 'роли входа — в локальной базе этого ПК (том feelings-pc_pgdata). Перед этим — резервная копия.' -ForegroundColor Yellow
    $answer = Read-Host 'Применить? Введите «да»'
    if ("$answer".Trim() -ne 'да') {
        Write-Bad 'миграции не подтверждены — ничего не изменено, сервисы не запущены'
        exit 3
    }
    # Резервная копия обязательна: не получилась — миграций нет.
    Write-Step 'резервная копия базы перед миграциями (Backup-Local.ps1)'
    try {
        & (Join-Path $PSScriptRoot 'Backup-Local.ps1')
    } catch {
        Write-Bad "резервная копия не создана: $($_.Exception.Message)"
        Write-Bad 'миграции не выполнены (без копии базы — отказ)'
        exit 3
    }
    Write-Step 'локальная база: владелец схемы, миграции, роли входа'
    Invoke-Dc --profile ops run --rm db-init
    Invoke-Dc --profile ops run --rm migrate
    Invoke-Dc --profile ops run --rm db-roles
} elseif (-not $atHead) {
    Write-Bad 'ревизия базы не совпадает с ревизией кода (или база пуста) — сервисы не запущены.'
    Write-Bad 'Миграции — только с подтверждением и резервной копией: .\infra\tunnel\pc\Start-Local.ps1 -Migrate (docs/LOCAL.md, шаг 5)'
    exit 3
}

Write-Step 'API, воркеры, Caddy, туннель'
Invoke-Dc up -d --wait --wait-timeout 300

if ($RegisterWebhook) {
    $hook = (Get-PublicBase $cfg) + '/api/v1/telegram/webhook'
    Write-Step "бот: кнопка меню, команды и вебхук $hook"
    Invoke-Dc exec api python -m app.bot.setup --webhook-url $hook
}

Write-Host ''
Write-Ok "запущено. Проверка: .\infra\tunnel\pc\Test-Local.ps1   Mini App: $(Get-PublicBase $cfg)/"
