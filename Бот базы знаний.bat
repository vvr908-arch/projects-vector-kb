@echo off
chcp 65001 >nul
title Бот базы знаний
rem Каталог базы — рядом с ярлыком, а не жёсткий путь: набор живёт в разных папках
cd /d "%~dp0"
echo Запуск Telegram-бота базы знаний. Окно можно свернуть, но не закрывать.
echo Лог: kb\data\bot.log
echo.
".venv\Scripts\python.exe" -X utf8 -m kb.bot 2>&1 | ".venv\Scripts\python.exe" -c "import sys,io,datetime;f=open(r'kb\data\bot.log','a',encoding='utf-8');[f.write(f'[{datetime.datetime.now():%%H:%%M:%%S}] '+l) or f.flush() or sys.stdout.write(l) for l in sys.stdin]"
pause
