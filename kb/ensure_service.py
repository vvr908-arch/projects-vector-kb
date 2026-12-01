# -*- coding: utf-8 -*-
"""Запуск службы базы знаний, если она ещё не запущена (идемпотентно).

Зачем: планировщик дёргает этот скрипт по расписанию (каждые 10 минут), чтобы
поднять упавший сервис. Если писать в лаунчере «просто запустить», каждый тик
плодит новый экземпляр: порт уже занят, новый процесс молча умирает или висит —
за неделю набираются сотни pythonw и десятки гигабайт выделенной памяти.

Проверка «уже работает» двойная, потому что по отдельности каждая обманывает:
  1) порт слушается — ловит случай, когда процесс есть, но /api/health ещё не готов;
  2) /api/health отвечает 200 — ловит случай, когда порт занят чужим процессом.

    python ensure_service.py web          # панель (порт из профиля или 8770)
    python ensure_service.py web --check  # только проверить, ничего не запускать
    python ensure_service.py bot          # Telegram-бот (по bot.lock)

Коды выхода: 0 — работает (или запущено), 1 — не работает и поднять не удалось.
"""
from __future__ import annotations

import argparse
import os
import pathlib
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

HOST = "127.0.0.1"
DEFAULT_WEB_PORT = 8770
START_TIMEOUT = 25          # сколько ждать готовности после запуска, с


def log(msg: str) -> None:
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}", flush=True)


# ─── проверки ────────────────────────────────────────────────────────────────
def port_open(port: int, host: str = HOST, timeout: float = 1.5) -> bool:
    """Слушается ли порт. Отличает «занят» от «никто не слушает»."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        return s.connect_ex((host, port)) == 0


def health_ok(port: int, host: str = HOST, timeout: float = 5.0) -> bool:
    """Отвечает ли /api/health кодом 200. Без прокси: localhost через прокси не ходит."""
    url = f"http://{host}:{port}/api/health"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=timeout) as r:
            return r.status == 200
    except (urllib.error.URLError, OSError, TimeoutError):
        return False


def web_port() -> int:
    """Порт панели: из профиля проекта, иначе значение по умолчанию."""
    try:
        sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
        from kb import project_config
        port = (project_config.get("runtime.web_port")
                or project_config.get("web.port") or DEFAULT_WEB_PORT)
        return int(port)
    except Exception:
        return DEFAULT_WEB_PORT


def bot_alive(kb_dir: pathlib.Path) -> bool:
    """Живой ли бот — по pid из bot.lock (его пишет сам kb.bot).

    Каталог данных берём из профиля (`data_dir()`), а не собираем руками:
    он равен `<корень>/kb/data`, и пропущенный сегмент `kb` даёт «бот не работает»
    при живом боте.
    """
    try:
        from kb import project_config
        lock = pathlib.Path(project_config.data_dir()) / "bot.lock"
    except Exception:
        lock = kb_dir / "kb" / "data" / "bot.lock"
    if not lock.exists():
        return False
    try:
        pid = int(lock.read_text(encoding="utf-8").strip())
    except (ValueError, OSError):
        return False
    if pid <= 0:
        return False
    # os.kill(pid, 0) на Windows не годится — проверяем через tasklist
    try:
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                             capture_output=True, text=True, timeout=15,
                             errors="replace").stdout
        return str(pid) in out
    except (OSError, subprocess.SubprocessError):
        return False


# ─── запуск ──────────────────────────────────────────────────────────────────
def spawn(module: str, extra: list[str], kb_dir: pathlib.Path) -> subprocess.Popen:
    """Запустить модуль скрыто, отдельной группой процессов, без консоли."""
    pythonw = pathlib.Path(sys.executable).with_name("pythonw.exe")
    exe = str(pythonw if pythonw.exists() else sys.executable)
    env = dict(os.environ)
    env["PYTHONPATH"] = str(kb_dir)
    # ограничить потоки BLAS: иначе каждый экземпляр резервирует память под ядра
    env.setdefault("OPENBLAS_NUM_THREADS", "1")
    env.setdefault("OMP_NUM_THREADS", "1")
    cmd = [exe, "-X", "utf8", "-m", module, *extra]
    log("запускаю: " + " ".join(cmd))
    flags = 0
    if os.name == "nt":
        # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP: не наследует консоль
        # и не умирает вместе с родителем
        flags = 0x00000008 | 0x00000200
    return subprocess.Popen(cmd, cwd=str(kb_dir), env=env, close_fds=True,
                            creationflags=flags,
                            stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)


def ensure_web(kb_dir: pathlib.Path, check_only: bool) -> int:
    port = web_port()
    if health_ok(port):
        log(f"web: работает (порт {port}, health 200) — запуск не нужен")
        return 0
    if port_open(port):
        # порт занят, но health не ответил: процесс есть, но не готов/завис.
        # Ждём — новый экземпляр всё равно не сможет занять порт.
        log(f"web: порт {port} занят, health не отвечает — жду готовности")
        for _ in range(START_TIMEOUT):
            time.sleep(1)
            if health_ok(port):
                log("web: готов")
                return 0
        log("web: порт занят, но health так и не ответил — нужен ручной разбор")
        return 1
    if check_only:
        log(f"web: не работает (порт {port} свободен)")
        return 1
    spawn("kb.web", ["--no-browser", "--port", str(port)], kb_dir)
    for _ in range(START_TIMEOUT):
        time.sleep(1)
        if health_ok(port):
            log("web: поднят и отвечает")
            return 0
    log("web: запущен, но health не ответил за отведённое время")
    return 1


def ensure_bot(kb_dir: pathlib.Path, check_only: bool) -> int:
    if bot_alive(kb_dir):
        log("bot: работает — запуск не нужен")
        return 0
    if check_only:
        log("bot: не работает")
        return 1
    spawn("kb.bot", [], kb_dir)
    # боту нужно время на подключение к Telegram (через прокси — дольше)
    for _ in range(START_TIMEOUT * 2):
        time.sleep(1)
        if bot_alive(kb_dir):
            log("bot: поднят")
            return 0
    log("bot: запущен, но bot.lock не появился — проверить лог")
    return 1


def main() -> int:
    ap = argparse.ArgumentParser(description="Идемпотентный запуск служб базы знаний")
    ap.add_argument("service", choices=("web", "bot", "both"))
    ap.add_argument("--check", action="store_true", help="только проверить состояние")
    ap.add_argument("--kb-dir", default=None, help="корень проекта (по умолчанию — родитель пакета kb)")
    args = ap.parse_args()

    kb_dir = pathlib.Path(args.kb_dir).expanduser().resolve() if args.kb_dir \
        else pathlib.Path(__file__).resolve().parents[1]
    if not (kb_dir / "kb" / "config.py").exists():
        log(f"! {kb_dir} не похож на корень проекта базы знаний")
        return 1

    rc = 0
    if args.service in ("web", "both"):
        rc |= ensure_web(kb_dir, args.check)
    if args.service in ("bot", "both"):
        rc |= ensure_bot(kb_dir, args.check)
    return rc


if __name__ == "__main__":
    sys.exit(main())
