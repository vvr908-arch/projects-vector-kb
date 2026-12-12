@echo off
chcp 65001 >nul
cd /d "%~dp0"
title База знаний — веб-панель
".venv\Scripts\python.exe" -m kb.web
if errorlevel 1 pause
