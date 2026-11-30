@echo off
rem Restart the mailmgr server: stop a server of this repository that is still running,
rem then start a new one. Arguments are passed to "mailmgr serve" (e.g. --port 8800).
rem The server exits with code 75 when it asks to be restarted (e.g. after "reset imported mail");
rem this script then starts it again. See docs/design-docs/initial-build-design.md ("serve.cmd")
rem and docs/design-docs/import-reset-design.md.
setlocal
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\stop-server.ps1"
if errorlevel 1 exit /b 1
set MAILMGR_RESTARTABLE=1
:start
uv run mailmgr serve %*
if errorlevel 75 if not errorlevel 76 goto start
exit /b %errorlevel%
