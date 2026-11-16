# -*- coding: utf-8 -*-
"""Замок на запись индекса: одновременно работает только одна сборка.

Зачем: `build()` делает `store.reset()` (DROP chunks) и вставляет всё заново, `add_source`
дописывает строки и `vectors.npy`. Две параллельные сборки (наблюдалось: одна сессия
пересобирала с локальными эмбеддингами 4 часа, другая запускала свою) перемешивают
поколения чанков — в базе оказываются дубли и пропавшие корпуса, а id перестают
соответствовать строкам `vectors.npy`.

Замок — файл `kb/data/index.lock` с JSON {"pid","started","what"}. Захват атомарный
(O_CREAT|O_EXCL), как у службы бота: проверка «файла нет» и запись иначе проходят обе.
Если владелец умер (процесс убили, как в инциденте 13.11), замок перехватывается —
иначе после аварийного завершения сборка была бы заблокирована навсегда.
"""
from __future__ import annotations

import contextlib
import json
import os
import time
from datetime import datetime
from pathlib import Path

from . import config

LOCK = config.KB_DIR / "index.lock"


def _alive(pid: int) -> bool:
    """Жив ли процесс (WinAPI: любой внешний tasklist под pythonw мигает окном)."""
    if pid <= 0:
        return False
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)   # QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259                        # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        # не Windows/нет прав — консервативно считаем живым, чтобы не смешать сборки
        return True


def holder() -> dict | None:
    """Кто держит замок: {"pid","started","what"} или None."""
    try:
        data = json.loads(LOCK.read_text(encoding="utf-8") or "{}")
    except (OSError, ValueError):
        return None
    return data if data.get("pid") else None


def busy() -> bool:
    """Держит ли замок ЖИВОЙ процесс (мёртвый владелец замком не считается)."""
    h = holder()
    return bool(h and _alive(int(h.get("pid") or 0)))


def describe() -> str:
    h = holder()
    if not h:
        return "индекс свободен"
    pid = int(h.get("pid") or 0)
    started = h.get("started") or "?"
    what = h.get("what") or "сборка"
    state = "работает" if _alive(pid) else "не отвечает (процесс завершён)"
    return f"{what}: pid {pid}, начато {started}, сейчас {state}"


@contextlib.contextmanager
def index_lock(what: str = "build"):
    """Держит замок на время работы. Второй процесс получает отказ, а не гонку."""
    if config.KB_DIR.exists() is False:
        config.KB_DIR.mkdir(parents=True, exist_ok=True)
    mine = {"pid": os.getpid(), "started": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "what": what}
    for _ in range(3):
        try:
            fd = os.open(LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            h = holder()
            if h and int(h.get("pid") or 0) == os.getpid():
                break                      # повторный вход из того же процесса — не блокируем
            if h and _alive(int(h.get("pid") or 0)):
                raise SystemExit(
                    f"индекс занят: {describe()}\n"
                    f"вторая сборка перемешает поколения чанков — дождитесь завершения. "
                    f"Если уверены, что процесс не пишет (завис), удалите {LOCK}")
            LOCK.unlink(missing_ok=True)   # владелец мёртв — перехватываем
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(mine, ensure_ascii=False))
        break
    else:
        raise SystemExit(f"не удалось взять замок индекса: {LOCK} — {describe()}")
    t0 = time.time()
    try:
        yield mine
    finally:
        h = holder()
        if h and int(h.get("pid") or 0) == os.getpid():
            LOCK.unlink(missing_ok=True)
        if os.environ.get("KB_LOCK_TRACE"):
            print(f"[lock] {what}: держали {time.time() - t0:.1f} с, отпущен", flush=True)


if __name__ == "__main__":
    print(describe())
