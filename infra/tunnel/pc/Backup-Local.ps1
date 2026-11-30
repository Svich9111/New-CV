<#
.SYNOPSIS
  Резервная копия базы запуска на ПК (docs/LOCAL.md, «Резервные копии»): pg_dump -Fc из контейнера
  postgres в каталог вне репозитория, копии старше -KeepDays удаляются.

.DESCRIPTION
  Тексты в копии зашифрованы ключами из infra\tunnel\pc\.env (FEELINGS_ENCRYPTION_KEYS): без
  .env копия бесполезна, а .env без копии — не страшен. Храните .env (и secrets\) отдельно от
  копий. Копия — данные пользователей: только на этом ПК или на зашифрованном носителе.
#>
param(
    [string]$Dir = (Join-Path $env:USERPROFILE 'feelings-backups'),
    [int]$KeepDays = 30
)
. "$PSScriptRoot\_Common.ps1"
Set-Location $RepoRoot
Test-Docker

New-Item -ItemType Directory -Force -Path $Dir | Out-Null
& icacls $Dir /inheritance:r /grant:r "$($env:USERNAME):(OI)(CI)F" | Out-Null
$id = (Invoke-Dc ps -q --status running postgres | Out-String).Trim()
if (-not $id) { throw 'postgres не запущен (Start-Local.ps1).' }

$name = 'feelings-' + (Get-Date -Format 'yyyyMMdd-HHmmss') + '.dump'
$inContainer = "/tmp/$name"
Write-Step "pg_dump -> $Dir\$name"
# Дамп пишется внутри контейнера и копируется docker cp: перенаправление «>» в PowerShell 5.1
# портит двоичный вывод.
Invoke-Dc exec -T postgres pg_dump -U postgres -d feelings -Fc -f $inContainer
try {
    & docker cp "${id}:$inContainer" (Join-Path $Dir $name)
    if ($LASTEXITCODE -ne 0) { throw "docker cp: код $LASTEXITCODE" }
} finally {
    Invoke-Dc exec -T postgres rm -f $inContainer
}
Get-ChildItem $Dir -Filter 'feelings-*.dump' |
    Where-Object { $_.LastWriteTime -lt (Get-Date).AddDays(-$KeepDays) } |
    Remove-Item -Force
Write-Ok "копия: $Dir\$name"
