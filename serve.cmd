@echo off
rem Restart the mailmgr server: stop a server of this repository that is still running,
rem then start a new one. Arguments are passed to "mailmgr serve" (e.g. --port 8800).
rem See docs/design-docs/initial-build-design.md ("serve.cmd").
setlocal
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\stop-server.ps1"
if errorlevel 1 exit /b 1
uv run mailmgr serve %*
