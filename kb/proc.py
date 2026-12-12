# -*- coding: utf-8 -*-
"""Проверка «жив ли процесс» без запуска внешних программ.

Зачем отдельный модуль: `tasklist` — консольная программа, и под `pythonw.exe`
(а под ним живут все стражи планировщика) она получает СВОЮ консоль, которую
Windows 11 показывает как мелькающее окно Windows Terminal. Ровно это и
происходило с `kb.ensure_service` (задача NTZ_KB_Bot_Guard, каждые 10 минут):
ловушка на видимые консольные окна поймала
`tasklist /FI "PID eq 432" /NH` с родителем `pythonw.exe -m kb.ensure_service bot`.

`CREATE_NO_WINDOW` подавляет окно, но всё равно платит за создание процесса
(30–80 мс) на каждый тик. WinAPI `OpenProcess` + `GetExitCodeProcess` дешевле и
не создаёт окна в принципе, поэтому он здесь основной путь; `tasklist` остаётся
запасным для не-Windows и на случай отказа прав.
"""
from __future__ import annotations

import os
import subprocess

STILL_ACTIVE = 259
QUERY_LIMITED_INFORMATION = 0x1000
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def pid_alive(pid: int) -> bool:
    """Жив ли процесс с таким pid (не создаёт окон и не запускает внешних программ)."""
    if not pid or pid <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return _pid_alive_tasklist(pid)


def _pid_alive_tasklist(pid: int) -> bool:
    """Запасной путь: tasklist, но обязательно со скрытой консолью."""
    try:
        out = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
            capture_output=True, text=True, timeout=15, errors="replace",
            creationflags=CREATE_NO_WINDOW,
        ).stdout
        return str(pid) in out
    except (OSError, subprocess.SubprocessError):
        return False
