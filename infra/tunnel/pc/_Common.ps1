# Общие функции скриптов запуска на ПК (docs/LOCAL.md). Подключается точкой:  . "$PSScriptRoot\_Common.ps1"
# Windows PowerShell 5.1 и PowerShell 7. Значения секретов не печатаются никогда.
Set-StrictMode -Version 3.0
$ErrorActionPreference = 'Stop'

$PcDir = $PSScriptRoot
$RepoRoot = (Resolve-Path (Join-Path $PcDir '..\..\..')).Path
$EnvFile = Join-Path $PcDir '.env'
$EnvExample = Join-Path $PcDir '.env.pc.example'
$ProdCompose = Join-Path $RepoRoot 'infra\deploy\docker-compose.prod.yml'
$TunnelCompose = Join-Path $PcDir 'docker-compose.tunnel.yml'
$HelpContacts = Join-Path $RepoRoot 'backend\app\help_contacts.json'

# Переменные, которые оператор вписывает в .env сам.
$ManualVars = @(
    'FEELINGS_DOMAIN', 'VPS_HOST', 'TUNNEL_KEY_DIR',
    'FEELINGS_TELEGRAM_BOT_TOKEN', 'FEELINGS_BOT_USERNAME', 'OPENROUTER_API_KEY'
)

function Write-Step([string]$Text) { Write-Host "==> $Text" -ForegroundColor Cyan }
function Write-Ok([string]$Text) { Write-Host "  OK  $Text" -ForegroundColor Green }
function Write-Bad([string]$Text) { Write-Host "  !!  $Text" -ForegroundColor Red }

function Read-DotEnv {
    # .env -> хеш-таблица имя -> значение (строки «# …» и без «=» пропускаются).
    $values = @{}
    if (-not (Test-Path $EnvFile)) { return $values }
    foreach ($line in [IO.File]::ReadAllLines($EnvFile)) {
        if ($line.StartsWith('#') -or -not $line.Contains('=')) { continue }
        $i = $line.IndexOf('=')
        $values[$line.Substring(0, $i).Trim()] = $line.Substring($i + 1).Trim()
    }
    return $values
}

function Test-Docker {
    if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
        throw 'Нет docker: установите Docker Desktop (WSL2) и запустите его.'
    }
    # Windows PowerShell 5.1 превращает перенаправленный stderr внешней команды в ошибку — здесь
    # это не сбой, поэтому Continue.
    $prev = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try { & docker info --format '{{.ServerVersion}}' *> $null; $code = $LASTEXITCODE }
    finally { $ErrorActionPreference = $prev }
    if ($code -ne 0) { throw 'Docker Desktop не запущен (docker info не отвечает).' }
}

function Invoke-Dc {
    # docker compose с комплектом стенда и дополнением для ПК; ошибка — исключение.
    $dcArgs = @('compose', '--env-file', $EnvFile, '-f', $ProdCompose, '-f', $TunnelCompose) + $args
    & docker @dcArgs
    if ($LASTEXITCODE -ne 0) { throw "docker compose $($args -join ' '): код $LASTEXITCODE" }
}

function Get-PublicBase([hashtable]$Cfg) {
    # https://<FEELINGS_DOMAIN> — тот же адрес, что FEELINGS_WEBAPP_URL у API (без «/» в конце).
    return 'https://' + $Cfg['FEELINGS_DOMAIN']
}

function Hide-Secret([string]$Text, [hashtable]$Cfg) {
    # На случай, если сообщение об ошибке содержит адрес с токеном бота.
    $token = $Cfg['FEELINGS_TELEGRAM_BOT_TOKEN']
    if ($token) { $Text = $Text.Replace($token, '<токен скрыт>') }
    return $Text
}
