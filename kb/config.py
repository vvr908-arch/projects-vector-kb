# -*- coding: utf-8 -*-
"""Конфигурация базы знаний — вычисляется из профиля проекта (`project.yaml`).

Здесь НЕТ ни одного проектного значения: корень данных выводится из расположения
пакета (или `KB_HOME`), модели, провайдер, пороги поиска и метка проекта — из
`kb/project.yaml`. Менять проектную настройку нужно там, а не в этом файле.

Переменные окружения, перебивающие профиль:
    KB_HOME            корень проекта (данные, исходники)
    KB_DATA            каталог данных (по умолчанию $KB_HOME/kb/data)
    KB_PROJECT_CONFIG  путь к профилю проекта
    KB_API_BASE        базовый URL OpenAI-совместимого API
    KB_API_KEY         ключ API
    KB_EMBED_MODEL     модель эмбеддингов
    KB_EMBED           auto|local|api — движок обычной работы (поиск, бот, TUI)
    KB_EMBED_BUILD     api|local — движок сборки индекса (по умолчанию api)
"""
from __future__ import annotations

import os
import pathlib

from . import project_config as _pc

# Настройки из .env проекта (kb/.env) — в окружение, до чтения любых KB_*-переменных:
# мастер первого запуска пишет туда модель, провайдера и ключ, и они должны
# действовать одинаково в вебе, CLI и ночном прогоне.
_pc.load_env()

BASE: pathlib.Path = _pc.home()
SCRIPTS: pathlib.Path = BASE / "scripts"
KB_DIR: pathlib.Path = _pc.data_dir()
DB_PATH: pathlib.Path = KB_DIR / "kb.sqlite"
VEC_PATH: pathlib.Path = KB_DIR / "vectors.npy"
META_PATH: pathlib.Path = KB_DIR / "build_meta.json"
RAW_DIR: pathlib.Path = KB_DIR / "raw"

_PROFILE = _pc.load()

# --- модели и провайдер ------------------------------------------------------

_emb = _PROFILE.get("embeddings") or {}
_llm = _PROFILE.get("llm") or {}
_prov = _PROFILE.get("provider") or {}

EMBED_MODEL: str = os.environ.get("KB_EMBED_MODEL") or _emb.get("model") or "bge-m3"
EMBED_DIM: int = int(_emb.get("dim") or 1024)
EMBED_BATCH: int = int(_emb.get("batch") or 32)
EMBED_BACKEND: str = os.environ.get("KB_EMBED") or _emb.get("backend") or "auto"
# Движок сборки индекса: массовая операция, поэтому по умолчанию провайдер
# (~30 текстов/с против ~0.25 у локальной ONNX). Локальная остаётся фолбэком.
EMBED_BUILD_BACKEND: str = (os.environ.get("KB_EMBED_BUILD")
                            or _emb.get("build_backend") or "api")

CHAT_MODEL: str = os.environ.get("KB_CHAT_MODEL") or _llm.get("chat_model") or ""
ANSWER_MODEL: str = os.environ.get("KB_ANSWER_MODEL") or _llm.get("answer_model") or CHAT_MODEL
CHEAP_MODEL: str = os.environ.get("KB_CHEAP_MODEL") or _llm.get("cheap_model") or ANSWER_MODEL

API_BASE: str = (os.environ.get("KB_API_BASE") or _prov.get("api_base")
                 or "https://api.1bitai.ru/v1").rstrip("/")

# Метка проекта: выдача по умолчанию фильтруется по ней. Пусто — фильтра нет.
DEFAULT_PROJECT: str = os.environ.get("KB_PROJECT") or (_PROFILE.get("project") or {}).get("key") or ""

# --- поиск -------------------------------------------------------------------

_search = _PROFILE.get("search") or {}
RRF_K: int = int(_search.get("rrf_k") or 60)
TOP_K: int = int(_search.get("top_k") or 8)
# глубина ленты для «искать далее»: сколько фрагментов ранжируется за один проход.
# Фиксирована и не зависит от размера страницы — иначе «следующая страница» пересчитывала бы
# голову выдачи и страницы не стыковались бы (замер: провал поиска из-за k*6 в пуле терминов).
DEEP_POOL: int = int(_search.get("deep_pool") or 120)
COS_THRESHOLD: float = float(_search.get("cos_threshold") or 0.45)
COS_THRESHOLD_CODE: float = float(_search.get("cos_threshold_code") or 0.35)
# порог для режима «шире»: ниже основной планки, чтобы добрать хвост и соседние фрагменты
COS_THRESHOLD_WIDE: float = float(_search.get("cos_threshold_wide") or 0.35)
COS_THRESHOLD_NEIGHBOUR: float = float(_search.get("cos_threshold_neighbour") or 0.30)


def api_key() -> str:
    """Ключ провайдера: окружение → .env проекта → резервное имя (совместимость)."""
    primary = (_prov.get("api_key_env") or "KB_API_KEY").strip()
    key = _pc.secret(primary)
    if key:
        return key
    backup = (_prov.get("api_key_fallback_env") or "").strip()
    if backup:
        key = _pc.secret(backup)
        if key:
            return key
    raise RuntimeError(
        f"не найден ключ API: задайте переменную окружения {primary} "
        f"(или {backup or 'KB_API_KEY'}) либо строку {primary}=... в {BASE}/.env")


def write_if_changed(path, text: str, encoding: str = "utf-8") -> bool:
    """Записать файл, только если содержимое реально изменилось.

    mtime выгрузки — это признак свежести (`kb.health`) и сигнал «надо пересобирать
    эпизоды». Ингест, который ничего не изменил, не должен касаться файла: иначе
    ночная сборка запускается по изменению, которого не было. Возвращает True, если
    файл перезаписан.
    """
    import pathlib as _pl

    p = _pl.Path(path)
    data = text.encode(encoding)
    try:
        if p.exists() and p.read_bytes() == data:
            return False
    except OSError:
        pass
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, p)
    return True


def reload() -> None:
    """Перечитать профиль в живом процессе (после правки project.yaml)."""
    global _PROFILE, DEFAULT_PROJECT
    _PROFILE = _pc.reload()
    DEFAULT_PROJECT = os.environ.get("KB_PROJECT") or (_PROFILE.get("project") or {}).get("key") or ""
