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
     стартует).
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
$missing = @($ManualVars | Where-Object { -not $cfg[$_] })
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
if (-not $contacts.verified_by_operator) {
    Write-Bad 'backend\app\help_contacts.json не проверен оператором (verified_by_operator: false).'
    Write-Bad 'При FEELINGS_ENV=staging API с ним не стартует (АР-33): внесите и проверьте линии помощи — docs/LOCAL.md, шаг 0.'
    exit 2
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
