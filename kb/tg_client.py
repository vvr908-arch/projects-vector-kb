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
    return Client(name=str(path), api_id=int(api_id), api_hash=api_hash)


__all__ = ["make_client", "session_path"]
