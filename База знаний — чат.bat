@echo off
chcp 65001 >nul
cd /d "%~dp0"
title База знаний — чат (TUI)
".venv\Scripts\python.exe" -m kb.tui
if errorlevel 1 pause
