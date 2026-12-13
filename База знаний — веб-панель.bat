@echo off
chcp 65001 >nul
cd /d "%~dp0"
title База знаний — веб-панель
rem Поднимает панель/API, если он ещё не запущен: проверка порта и /api/health,
rem поэтому повторный запуск не плодит второй сервер. Порт — project.yaml: runtime.web_port.
".venv\Scripts\python.exe" -X utf8 -m kb.ensure_service web
if errorlevel 1 pause

start "" "http://127.0.0.1:8771/"
