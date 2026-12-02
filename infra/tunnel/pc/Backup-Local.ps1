<#
.SYNOPSIS
  Резервная копия базы запуска на ПК (docs/LOCAL.md, «Резервные копии»): pg_dump -Fc из контейнера
  postgres в каталог вне репозитория, копии старше -KeepDays удаляются.

.DESCRIPTION
  Тексты в копии зашифрованы ключами из infra\tunnel\pc\.env (FEELINGS_ENCRYPTION_KEYS): без
  .env копия бесполезна, а .env без копии — не страшен. Храните .env (и secrets\) отдельно от
  копий. Копия — данные пользователей: только на этом ПК или на зашифрованном носителе.

  Шифрование копии целиком (необязательно; ревью 5.3, Н-5): -AgeRecipients <файл> (или переменная
  окружения FEELINGS_BACKUP_AGE_RECIPIENTS) — файл с ОТКРЫТЫМИ ключами age (строки age1…). Тогда
  копия — feelings-….dump.age, открытый дамп удаляется сразу после шифрования. Закрытый ключ
  держать не на этом ПК (или на отдельном зашифрованном носителе): docs/LOCAL.md, «Резервные
  копии». Нужен age.exe в PATH (winget install FiloSottile.age). Файл с AGE-SECRET-KEY — отказ.
#>
param(
    [string]$Dir = (Join-Path $env:USERPROFILE 'feelings-backups'),
    [int]$KeepDays = 30,
    [string]$AgeRecipients = $env:FEELINGS_BACKUP_AGE_RECIPIENTS
)
. "$PSScriptRoot\_Common.ps1"
Set-Location $RepoRoot
Test-Docker

if ($AgeRecipients) {
    if (-not (Test-Path -LiteralPath $AgeRecipients -PathType Leaf) -or
        (Get-Item -LiteralPath $AgeRecipients).Length -eq 0) {
        throw "Файла открытых ключей age нет или он пуст: $AgeRecipients"
    }
    if (Select-String -LiteralPath $AgeRecipients -SimpleMatch 'AGE-SECRET-KEY-' -Quiet) {
        throw 'В файле -AgeRecipients закрытый ключ age: нужны только открытые (age1…).'
    }
    if (-not (Get-Command age -ErrorAction SilentlyContinue)) {
        throw 'Нет age.exe в PATH (winget install FiloSottile.age) — копия не снята.'
    }
}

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
if ($AgeRecipients) {
    $plain = Join-Path $Dir $name
    try {
        & age -R $AgeRecipients -o "$plain.age" $plain
        if ($LASTEXITCODE -ne 0) { throw "age: код $LASTEXITCODE" }
    } catch {
        Remove-Item -LiteralPath "$plain.age" -Force -ErrorAction SilentlyContinue
        throw
    } finally {
        # Открытый дамп не остаётся ни при успехе, ни при сбое шифрования.
        Remove-Item -LiteralPath $plain -Force -ErrorAction SilentlyContinue
    }
    $name = "$name.age"
}
Get-ChildItem $Dir -File |
    Where-Object { $_.Name -like 'feelings-*.dump' -or $_.Name -like 'feelings-*.dump.age' } |
    Where-Object { $_.LastWriteTime -lt (Get-Date).AddDays(-$KeepDays) } |
    Remove-Item -Force
Write-Ok "копия: $Dir\$name"
