<#
.SYNOPSIS
  Ключ SSH туннеля ПК -> VPS и known_hosts VPS (docs/LOCAL.md, шаг 3). Ничего не отправляет в сеть.

.DESCRIPTION
  1. Создаёт каталог ВНЕ репозитория (по умолчанию %USERPROFILE%\.feelings-tunnel), доступ — только
     текущему пользователю Windows.
  2. Создаёт ключ ed25519 без парольной фразы (туннель поднимается без человека; ключ на VPS
     ограничен: только обратный порт 127.0.0.1:18080). Повторный запуск ключ не меняет.
  3. Печатает строку для authorized_keys на VPS — в ней только ПУБЛИЧНЫЙ ключ.
  4. С -KnownHostsLine записывает строку ssh-keyscan, полученную с VPS, в known_hosts и печатает её
     отпечаток: сверьте с выводом `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` на VPS.

.EXAMPLE
  .\infra\tunnel\pc\New-TunnelKey.ps1
  .\infra\tunnel\pc\New-TunnelKey.ps1 -KnownHostsLine '203.0.113.10 ssh-ed25519 AAAA...'
#>
param(
    [string]$KeyDir = (Join-Path $env:USERPROFILE '.feelings-tunnel'),
    [string]$KnownHostsLine = '',
    [int]$TunnelPort = 18080
)
. "$PSScriptRoot\_Common.ps1"

if (-not (Get-Command ssh-keygen -ErrorAction SilentlyContinue)) {
    throw 'Нет ssh-keygen: включите «Клиент OpenSSH» (Параметры -> Система -> Дополнительные компоненты).'
}
$full = [IO.Path]::GetFullPath($KeyDir)
if ($full.StartsWith($RepoRoot, [StringComparison]::OrdinalIgnoreCase)) {
    throw "Каталог ключа внутри репозитория ($full) — выберите каталог вне его."
}

Write-Step "каталог ключа: $full"
New-Item -ItemType Directory -Force -Path $full | Out-Null
# Только текущий пользователь: наследование прав отключено.
& icacls $full /inheritance:r /grant:r "$($env:USERNAME):(OI)(CI)F" | Out-Null

$key = Join-Path $full 'id_ed25519'
if (Test-Path $key) {
    Write-Ok 'ключ уже есть — не меняю'
} else {
    Write-Step 'создаю ключ ed25519'
    # Пустая парольная фраза одной строкой аргументов: одинаково в PowerShell 5.1 и 7.
    $p = Start-Process -FilePath 'ssh-keygen' -NoNewWindow -Wait -PassThru `
        -ArgumentList "-q -t ed25519 -N `"`" -C feelings-tunnel -f `"$key`""
    if ($p.ExitCode -ne 0) { throw "ssh-keygen: код $($p.ExitCode)" }
}
& icacls $key /inheritance:r /grant:r "$($env:USERNAME):F" | Out-Null

$pub = ([IO.File]::ReadAllText("$key.pub")).Trim()
Write-Host ''
Write-Host 'Строка для /home/feelings-tunnel/.ssh/authorized_keys на VPS (публичный ключ, не секрет):' -ForegroundColor Yellow
Write-Host "restrict,port-forwarding,permitlisten=`"127.0.0.1:$TunnelPort`",command=`"/bin/false`" $pub"
Write-Host ''

$kh = Join-Path $full 'known_hosts'
if ($KnownHostsLine) {
    $line = $KnownHostsLine.Trim()
    if ($line -notmatch '^(\[[^\]\s]+\]:\d+|[^\s\[\]]+) ssh-ed25519 [A-Za-z0-9+/]+=*$') {
        throw 'Строка не похожа на вывод ssh-keyscan -t ed25519: «<IP> ssh-ed25519 AAAA…» или «[<IP>]:<порт> ssh-ed25519 AAAA…».'
    }
    # Без BOM и с LF — так её читает ssh в контейнере.
    [IO.File]::WriteAllText($kh, $line + "`n", (New-Object Text.UTF8Encoding($false)))
    Write-Ok "known_hosts записан: $kh"
}
if (Test-Path $kh) {
    Write-Host 'Отпечаток ключа VPS в known_hosts — сверьте с присланным агентом VPS:' -ForegroundColor Yellow
    & ssh-keygen -l -f $kh
} else {
    Write-Bad 'known_hosts ещё нет: запустите скрипт с -KnownHostsLine "<строка ssh-keyscan от VPS>".'
}
Write-Host ''
Write-Host "В infra\tunnel\pc\.env: TUNNEL_KEY_DIR=$($full.Replace('\', '/'))"
