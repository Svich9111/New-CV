<#
.SYNOPSIS
  Проверка запуска на ПК (docs/LOCAL.md, шаг 6): сервисы, локальный адрес, туннель, HTTPS на VPS
  с действительным сертификатом, вебхук бота. Токен бота и секреты не печатаются.
#>
. "$PSScriptRoot\_Common.ps1"
Set-Location $RepoRoot
Test-Docker
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12

$cfg = Read-DotEnv
$base = Get-PublicBase $cfg
$failed = 0
function Fail([string]$Text) { Write-Bad $Text; $script:failed++ }

function Get-Status([string]$Url) {
    try {
        return [int](Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec 15 -MaximumRedirection 0).StatusCode
    } catch {
        $r = $_.Exception.Response
        if ($r) { return [int]$r.StatusCode }
        throw
    }
}

Write-Step '1. сервисы (docker compose ps)'
Invoke-Dc ps --format 'table {{.Service}}\t{{.Status}}'

Write-Step '2. локальный адрес http://127.0.0.1:8080 (только этот ПК)'
foreach ($path in @('/api/v1/health', '/')) {
    try {
        $code = Get-Status "http://127.0.0.1:8080$path"
        if ($code -eq 200) { Write-Ok "$path -> 200" } else { Fail "$path -> $code" }
    } catch { Fail "$path -> нет ответа: $($_.Exception.Message)" }
}

Write-Step '3. туннель'
$id = (Invoke-Dc ps -q --status running tunnel | Out-String).Trim()
if (-not $id) {
    Fail 'контейнер tunnel не запущен (docker compose ps tunnel; журнал — docker compose logs tunnel)'
} else {
    $restarts = (& docker inspect -f '{{.RestartCount}}' $id | Out-String).Trim()
    $started = (& docker inspect -f '{{.State.StartedAt}}' $id | Out-String).Trim()
    Write-Ok "tunnel работает, перезапусков: $restarts"
    # Журнал — только текущего запуска контейнера: каждый обрыв (ssh завершается) — новый запуск,
    # поэтому ошибки прошлых, уже восстановленных обрывов здесь не видны и тревоги не дают.
    $prev = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try { $log = (& docker logs --since $started $id 2>&1 | Out-String) } finally { $ErrorActionPreference = $prev }
    try {
        # .NET разбирает не больше 7 знаков дробной части секунд, Docker пишет 9.
        $since = [DateTimeOffset]::Parse(($started -replace '(\.\d{7})\d+', '$1'), [Globalization.CultureInfo]::InvariantCulture)
        $up = [int]([DateTimeOffset]::UtcNow - $since).TotalSeconds
        Write-Host "      текущий запуск: $up с назад"
        if ($up -lt 30) { Write-Host '      туннель только что перезапущен — повторите проверку через минуту' -ForegroundColor Yellow }
    } catch { Write-Host "      время запуска: $started" }
    foreach ($pattern in @('Permission denied', 'Host key verification failed', 'remote port forwarding failed', 'REMOTE HOST IDENTIFICATION HAS CHANGED', 'Connection refused', 'timed out')) {
        if ($log -match [regex]::Escape($pattern)) { Fail "в журнале туннеля: $pattern (docs/LOCAL.md, «Если не работает»)" }
    }
}

Write-Step "4. $base/ — HTTPS через VPS, сертификат"
$hostPort = $cfg['FEELINGS_DOMAIN'].Split(':')
$tlsHost = $hostPort[0]
$tlsPort = 443
if ($hostPort.Count -gt 1) { $tlsPort = [int]$hostPort[1] }
try {
    $tcp = New-Object Net.Sockets.TcpClient
    $tcp.Connect($tlsHost, $tlsPort)
    $script:policyErrors = 'None'
    $cb = [Net.Security.RemoteCertificateValidationCallback] { param($s, $c, $ch, $e) $script:policyErrors = "$e"; return $true }
    $ssl = New-Object Net.Security.SslStream($tcp.GetStream(), $false, $cb)
    $ssl.AuthenticateAsClient($tlsHost)
    $cert = New-Object Security.Cryptography.X509Certificates.X509Certificate2($ssl.RemoteCertificate)
    Write-Host "      выдан: $($cert.Issuer)"
    Write-Host "      действует до: $($cert.NotAfter.ToString('yyyy-MM-dd HH:mm'))"
    if ($script:policyErrors -eq 'None') { Write-Ok 'сертификат действителен для этого адреса' }
    else { Fail "сертификат НЕ принят Windows: $($script:policyErrors) (staging Let's Encrypt? docs/LOCAL.md)" }
    $ssl.Dispose(); $tcp.Close()
} catch { Fail "TLS-соединение с ${tlsHost}:${tlsPort} не установлено: $($_.Exception.Message)" }
foreach ($path in @('/api/v1/health', '/')) {
    try {
        $code = Get-Status "$base$path"
        if ($code -eq 200) { Write-Ok "$path -> 200" }
        elseif ($code -eq 502) { Fail "$path -> 502: VPS работает, но туннель до ПК не поднят" }
        else { Fail "$path -> $code" }
    } catch { Fail "$path -> нет ответа: $($_.Exception.Message)" }
}

Write-Step '5. вебхук бота (getWebhookInfo; токен не печатается)'
$expected = "$base/api/v1/telegram/webhook"
try {
    $info = (Invoke-RestMethod -Uri "https://api.telegram.org/bot$($cfg['FEELINGS_TELEGRAM_BOT_TOKEN'])/getWebhookInfo" -TimeoutSec 20).result
    if ($info.url -eq $expected) { Write-Ok "url = $($info.url)" }
    elseif (-not $info.url) { Fail 'вебхук не задан: Start-Local.ps1 -RegisterWebhook' }
    else { Fail "url = $($info.url), ожидался $expected (Start-Local.ps1 -RegisterWebhook)" }
    Write-Host "      ожидают доставки: $($info.pending_update_count)"
    if ($info.PSObject.Properties['last_error_message']) {
        $when = [DateTimeOffset]::FromUnixTimeSeconds([int64]$info.last_error_date).LocalDateTime
        Write-Host "      последняя ошибка доставки ($when): $($info.last_error_message)" -ForegroundColor Yellow
    }
} catch { Fail ('getWebhookInfo: ' + (Hide-Secret $_.Exception.Message $cfg)) }

Write-Host ''
if ($failed -eq 0) { Write-Ok "всё в порядке. Mini App: $base/" } else { Write-Bad "проблем: $failed"; exit 1 }
