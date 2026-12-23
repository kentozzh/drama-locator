$ErrorActionPreference = "Stop"
$python = Join-Path $PSScriptRoot ".venv/Scripts/python.exe"
if (-not (Test-Path -LiteralPath $python)) { $python = "python" }
$entry = Join-Path $PSScriptRoot ".agents/skills/drama-locator/scripts/run.py"
if (-not (Test-Path -LiteralPath $entry)) { $entry = Join-Path $PSScriptRoot "scripts/run.py" }
& $python -X utf8 $entry @args
exit $LASTEXITCODE
