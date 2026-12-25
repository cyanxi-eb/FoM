@echo off
setlocal DisableDelayedExpansion
python -X utf8 "%~dp0fom_cli.py" %*
exit /b %errorlevel%
