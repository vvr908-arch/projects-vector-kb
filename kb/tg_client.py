# -*- coding: utf-8 -*-
"""Клиент Telegram (MTProto/Pyrogram) — без привязки к конкретной машине.

Порядок получения клиента:
1. внешний модуль `tg_api_auth` с функцией `make_client()` — если он есть
   в `KB_HOME`, в рабочем каталоге или в PYTHONPATH (совместимость с готовыми
   установками, где сессия и учётные данные уже настроены);
2. самостоятельная сборка клиента из профиля проекта:
   api_id/api_hash берутся из секретов (`sources.telegram.api_id_env`,
   `api_hash_env`), файл сессии — из `sources.telegram.session_dir`.

Интерактивный вход (первый запуск: телефон и код) выполняется один раз самим
Pyrogram; дальше используется сохранённый файл сессии.
"""
from __future__ import annotations

import importlib
import os
import pathlib
import sys

from . import config, project_config


def _external_factory():
    """Готовый `make_client()` из внешнего модуля tg_api_auth, если он доступен."""
    for base in (str(config.BASE), str(pathlib.Path.cwd())):
        if base not in sys.path:
            sys.path.insert(0, base)
    try:
        mod = importlib.import_module("tg_api_auth")
    except Exception:
        return None
    factory = getattr(mod, "make_client", None)
    return factory if callable(factory) else None


def session_path() -> pathlib.Path:
    conf = project_config.source("telegram")
    raw = conf.get("session_dir") or ""
    if raw:
        return pathlib.Path(str(raw)).expanduser()
    return config.KB_DIR / "tg_session"


def _proxy_from_conf() -> dict | None:
    """Прокси для MTProto: `TG_PROXY` (env) или `sources.telegram.proxy` в профиле.

    Telegram из корпоративной/российской сети напрямую не отвечает: pyrogram висит на
    «Unable to connect due to network issues: Connection timed out». Формат —
    `socks5://127.0.0.1:9050` (Tor) или `http://host:port`, допустимо и без схемы.
    """
    import urllib.parse

    raw = (os.environ.get("TG_PROXY")
           or str(project_config.source("telegram").get("proxy") or "")).strip()
    if not raw:
        return None
    parsed = urllib.parse.urlparse(raw if "://" in raw else "socks5://" + raw)
    if not parsed.hostname:
        return None
    proxy = {"scheme": parsed.scheme or "socks5", "hostname": parsed.hostname,
             "port": parsed.port or 1080}
    if parsed.username:
        proxy["username"] = parsed.username
    if parsed.password:
        proxy["password"] = parsed.password
    return proxy


def _check_proxy_alive(proxy: dict | None) -> None:
    """Проверка, что прокси слушает, ДО подключения к Telegram.

    Иначе pyrogram минуту висит на «Unable to connect due to network issues» и причина
    не видна: при выключенном Tor ночной ингест молча деградирует.
    """
    if not proxy:
        return
    import socket

    host, port = proxy.get("hostname"), int(proxy.get("port") or 0)
    if not host or not port:
        return
    try:
        with socket.create_connection((host, port), timeout=5):
            return
    except OSError as exc:
        raise RuntimeError(
            f"прокси {host}:{port} недоступен ({exc}). Telegram из этой сети напрямую "
            f"не проходит — запустите Tor (D:\\AI\\tor\\Browser\\TorBrowser\\Tor\\tor.exe) "
            f"или укажите рабочий прокси в sources.telegram.proxy / TG_PROXY")


def _session_lock_path() -> pathlib.Path:
    return pathlib.Path(str(session_path()) + ".lock")


def _pid_alive(pid: int) -> bool:
    try:
        import subprocess
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                             capture_output=True, text=True, encoding="cp866",
                             errors="replace").stdout
        return str(pid) in out
    except Exception:
        return False


def _acquire_session_lock() -> pathlib.Path:
    """Запрет второго клиента на ту же сессию.

    Pyrogram при открытии занятой сессии перезаписывает ключ авторизации, и Telegram
    отвечает `401 AUTH_KEY_UNREGISTERED`: проверка «жив ли вход» вторым процессом
    обнуляет рабочую сессию. Поэтому клиент берёт файловый замок рядом с сессией.
    """
    import atexit
    import json as _json
    import time as _time

    lock = _session_lock_path()
    lock.parent.mkdir(parents=True, exist_ok=True)
    if lock.exists():
        try:
            info = _json.loads(lock.read_text(encoding="utf-8"))
        except Exception:
            info = {}
        pid = int(info.get("pid") or 0)
        if pid and pid != os.getpid() and _pid_alive(pid):
            raise RuntimeError(
                f"сессия Telegram уже открыта процессом pid {pid} "
                f"(с {info.get('started')}). Дождитесь его завершения или закройте окно "
                f"входа: второй клиент на той же сессии обнуляет ключ авторизации.")
    lock.write_text(_json.dumps({"pid": os.getpid(),
                                 "started": _time.strftime("%Y-%m-%d %H:%M:%S")},
                                ensure_ascii=False), encoding="utf-8")
    atexit.register(lambda: lock.unlink(missing_ok=True))
    return lock


def make_client(name: str = "kb"):
    """Pyrogram-клиент: внешний модуль, иначе конфиг проекта."""
    external = _external_factory()
    if external is not None:
        return external()

    conf = project_config.source("telegram")
    api_id = project_config.secret(conf.get("api_id_env") or "TG_API_ID")
    api_hash = project_config.secret(conf.get("api_hash_env") or "TG_API_HASH")
    if not api_id or not api_hash:
        raise SystemExit(
            "нет доступа к Telegram: задайте TG_API_ID и TG_API_HASH "
            f"(окружение или {config.BASE}/.env) либо положите модуль tg_api_auth "
            "с функцией make_client() в KB_HOME")

    try:
        from pyrogram import Client
    except ImportError as e:
        raise SystemExit("нужен pyrogram: pip install pyrogram tgcrypto") from e

    path = session_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    _acquire_session_lock()
    proxy = _proxy_from_conf()
    _check_proxy_alive(proxy)
    kwargs = {"proxy": proxy} if proxy else {}
    return Client(name=str(path), api_id=int(api_id), api_hash=api_hash, **kwargs)


__all__ = ["make_client", "session_path"]
