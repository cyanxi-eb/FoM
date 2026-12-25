$ErrorActionPreference='Stop'
Set-Location (Split-Path $PSScriptRoot -Parent)
python -m PyInstaller --noconfirm --clean desktop/FoM.spec
if ($LASTEXITCODE -ne 0) { throw 'PyInstaller failed' }
