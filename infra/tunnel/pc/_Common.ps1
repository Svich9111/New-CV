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
    # .env -> хеш-таблица имя -> значение так, как .env читает docker compose (A8-АР60-D2, ревью
    # АР-60 MINOR-4), — иначе решение скрипта расходится с тем, что получит api:
    # - имена с учётом регистра (feelings_env и FEELINGS_ENV — разные), последняя запись побеждает;
    # - пустые строки и «# …» пропускаются; «export » в начале и пробелы вокруг имени отбрасываются;
    #   имя — до первого «=» или «:»;
    # - '…' — как есть; "…" — с экранированием \n \r \t \" \\ \$; после закрывающей кавычки — комментарий;
    # - без кавычек — до « #» (пробел и решётка), пробелы по краям отбрасываются.
    # Подстановка ${…} и многострочные значения не поддерживаются (в .env ПК их нет).
    $values = [Collections.Hashtable]::new([StringComparer]::Ordinal)
    if (-not (Test-Path $EnvFile)) { return $values }
    $unescape = [Text.RegularExpressions.MatchEvaluator] {
        param($e)
        switch -CaseSensitive ($e.Groups[1].Value) {
            'n' { "`n" } 'r' { "`r" } 't' { "`t" }
            '"' { '"' } '\' { '\' } '$' { '$' }
            default { $e.Value }
        }
    }
    foreach ($raw in [IO.File]::ReadAllLines($EnvFile)) {
        $line = $raw.Trim()
        if ($line -eq '' -or $line.StartsWith('#')) { continue }
        if ($line -cmatch '^export\s+') { $line = $line.Substring($Matches[0].Length) }
        $i = $line.IndexOfAny([char[]]'=:')
        if ($i -lt 1) { continue }
        $name = $line.Substring(0, $i).Trim()
        $rest = $line.Substring($i + 1).Trim()
        if ($rest.StartsWith("'") -and $rest.IndexOf("'", 1) -gt 0) {
            $value = $rest.Substring(1, $rest.IndexOf("'", 1) - 1)
        } elseif ($rest.StartsWith('"') -and ($m = [regex]::Match($rest, '^"((?:[^"\\]|\\.)*)"')).Success) {
            $value = [regex]::Replace($m.Groups[1].Value, '\\(.)', $unescape)
        } else {
            $c = $rest.IndexOf(' #')
            $value = if ($c -ge 0) { $rest.Substring(0, $c).TrimEnd() } else { $rest }
        }
        $values[$name] = $value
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

function Invoke-DcCapture {
    # Как Invoke-Dc, но без исключения: вывод (stdout и stderr) и код возврата. Для команд только
    # на чтение (alembic current/heads), где ненулевой код — ответ, а не сбой.
    $dcArgs = @('compose', '--env-file', $EnvFile, '-f', $ProdCompose, '-f', $TunnelCompose) + $args
    $prev = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $out = (& docker @dcArgs 2>&1 | ForEach-Object { "$_" }) -join "`n"
        $code = $LASTEXITCODE
    } finally { $ErrorActionPreference = $prev }
    return [pscustomobject]@{ Code = $code; Text = $out }
}

function Test-ComposeVersion {
    # Тег !override в docker-compose.tunnel.yml поддерживается с Docker Compose 2.24.4: в более
    # старых версиях порты 80/443 стенда не снимаются или файл не читается.
    $prev = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try { $raw = (& docker compose version --short 2>$null | Out-String).Trim() }
    finally { $ErrorActionPreference = $prev }
    $m = [regex]::Match($raw, '(\d+)\.(\d+)\.(\d+)')
    if (-not $m.Success) { throw "Не удалось узнать версию Docker Compose ('$raw'): нужна 2.24.4 или новее." }
    $ver = [version]"$($m.Groups[1].Value).$($m.Groups[2].Value).$($m.Groups[3].Value)"
    if ($ver -lt [version]'2.24.4') {
        throw "Docker Compose $ver: нужна 2.24.4 или новее (обновите Docker Desktop), docs/LOCAL.md §0."
    }
}

function Protect-UserOnly([string]$Path) {
    # Доступ только текущей учётной записи Windows: наследование прав от C:\ («Прошедшие проверку:
    # изменение») отключается. chmod 600 из gen_secrets.py в Windows ничего не делает.
    if (-not (Test-Path $Path)) { return }
    $me = [Security.Principal.WindowsIdentity]::GetCurrent().Name
    $targets = @(Get-Item -Force $Path)
    if ($targets[0].PSIsContainer) {
        & icacls $Path /inheritance:r /grant:r "${me}:(OI)(CI)F" | Out-Null
        if ($LASTEXITCODE -ne 0) { throw "icacls $Path : код $LASTEXITCODE" }
        $targets = @(Get-ChildItem -Force -Recurse -File $Path)
    }
    foreach ($f in $targets) {
        & icacls $f.FullName /inheritance:r /grant:r "${me}:F" | Out-Null
        if ($LASTEXITCODE -ne 0) { throw "icacls $($f.FullName) : код $LASTEXITCODE" }
    }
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
