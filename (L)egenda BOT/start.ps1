$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$botPython = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $botPython)) { throw 'Nejprve spust setup.ps1.' }
if (-not (Test-Path -LiteralPath '.env')) { throw 'Vypln konfiguraci .env podle .env.example.' }
New-Item -ItemType Directory -Force -Path 'logs' | Out-Null
while ($true) {
    & $botPython 'bot.py' *>> 'logs\bot.log'
    # Backoff prevents rapid restart loops. Ctrl+C or stopping the task ends this wrapper.
    Start-Sleep -Seconds 20
}
