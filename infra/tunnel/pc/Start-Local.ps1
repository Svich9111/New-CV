<#
.SYNOPSIS
  Поднимает «Чувства AI» на ПК оператора и туннель на VPS одной командой (docs/LOCAL.md, шаг 5).

.DESCRIPTION
  1. Нет infra\tunnel\pc\.env — создаёт его из .env.pc.example и заполняет случайные секреты
     (infra/deploy/gen_secrets.py — через лаунчер py, если Python для Windows установлен, иначе в
     контейнере python; значения не печатаются).
  2. Проверяет: заполнены переменные, которые вписывает оператор; есть ключ туннеля и known_hosts;
     контакты помощи проверены оператором (АР-33, иначе API не стартует).
  3. Собирает образы, поднимает PostgreSQL и Redis, выполняет db-init, миграции и роли входа — в
     ЛОКАЛЬНОЙ базе этого ПК, затем API, воркеры, Caddy и туннель; ждёт готовности.
  4. С -RegisterWebhook — задаёт боту кнопку меню Mini App, команды и вебхук
     https://<FEELINGS_DOMAIN>/api/v1/telegram/webhook (секреты берутся внутри контейнера API).

  Повторный запуск безопасен. После перезагрузки Windows Docker Desktop с автозапуском поднимает
  контейнеры сам (restart: unless-stopped) — скрипт нужен только после обновления кода.

.PARAMETER NoMigrate
  Не выполнять db-init, миграции и роли (база уже в актуальном состоянии).
.PARAMETER RegisterWebhook
  Зарегистрировать вебхук и кнопку меню бота (после того как https://<адрес>/ отвечает).
#>
param(
    [switch]$NoMigrate,
    [switch]$RegisterWebhook,
    [switch]$NoBuild
)
. "$PSScriptRoot\_Common.ps1"
Set-Location $RepoRoot
Test-Docker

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
if (-not $NoMigrate) {
    Write-Step 'локальная база: владелец схемы, миграции, роли входа'
    Invoke-Dc --profile ops run --rm db-init
    Invoke-Dc --profile ops run --rm migrate
    Invoke-Dc --profile ops run --rm db-roles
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
