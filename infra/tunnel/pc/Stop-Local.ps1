<#
.SYNOPSIS
  Останавливает запуск на ПК (docs/LOCAL.md, шаг 7). Данные (том pgdata) остаются.

.DESCRIPTION
  Без параметров — останавливает и удаляет контейнеры (docker compose down без -v): база, ключи
  и .env не трогаются, следующий Start-Local.ps1 продолжит с теми же данными. Пока контейнеры
  удалены, Docker Desktop после перезагрузки их не поднимет.
  -TunnelOnly — закрыть только выход в сеть: приложение работает локально, снаружи https://<адрес>/
  отвечает 502. Вернуть: Start-Local.ps1 (или docker compose … start tunnel).
#>
param([switch]$TunnelOnly)
. "$PSScriptRoot\_Common.ps1"
Set-Location $RepoRoot
Test-Docker

if ($TunnelOnly) {
    Write-Step 'останавливаю туннель'
    Invoke-Dc stop tunnel
} else {
    # Воркер конвейера дорабатывает начатые сообщения (stop_grace_period до 200 с) — дождитесь.
    Write-Step 'останавливаю все сервисы (данные сохраняются)'
    Invoke-Dc --profile ops down
}
Write-Ok 'готово'
