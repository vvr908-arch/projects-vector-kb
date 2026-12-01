# -*- coding: utf-8 -*-
"""Профиль проекта — единственная точка проектной настройки базы знаний.

Зачем: механизм `kb` не должен знать про конкретный проект. Всё проектное
(корень данных, метка проекта, домены заказчика, чаты, пространство Confluence,
модели и провайдер, пороги поиска) лежит в одном файле `project.yaml`.

Где ищется профиль (первое найденное):
    1. переменная окружения `KB_PROJECT_CONFIG` — путь к файлу;
    2. `$KB_HOME/project.yaml` (или .yml/.json);
    3. `<корень пакета>/kb/project.yaml` — рядом с кодом.

Корень данных (`KB_HOME`) — переменная окружения, иначе родительский каталог
пакета (`.../kb/__init__.py` → `...`). Из него выводится каталог данных
`kb/data` (переопределяется `KB_DATA`).

Секреты (токены, ключи) в профиль НЕ пишутся: только имена переменных.
Значения берутся из окружения, `$KB_HOME/.env` или `~/.kb/secrets.env`.
"""
from __future__ import annotations

import functools
import json
import os
import pathlib
import re
from typing import Any

CONFIG_NAMES = ("project.yaml", "project.yml", "project.json")

# пустой профиль: механизм работает и без конфига (только без проектной специфики)
DEFAULTS: dict = {
    "project": {
        "key": "",
        "name": "",
        "default": "не определено",
        "email_fallback": "другое",
        "source_defaults": {},
        "projects": [],
    },
    "provider": {
        "api_base": "https://api.1bitai.ru/v1",
        "api_key_env": "KB_API_KEY",
        "api_key_fallback_env": "CORP_KEY",
        "api_key_file": "",
    },
    "embeddings": {"model": "bge-m3", "dim": 1024, "backend": "auto", "batch": 32},
    "llm": {
        "chat_model": "deepseek-v4-flash-thinking",
        "answer_model": "deepseek-v4-flash",
        "cheap_model": "gemma-4-26b-a4b-it",
    },
    "search": {"rrf_k": 60, "top_k": 8, "cos_threshold": 0.45, "cos_threshold_code": 0.35},
    "sources": {},
    "scopes": [],
    "chunking": {},
}


def _read_yaml_or_json(path: pathlib.Path) -> dict:
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() in (".yaml", ".yml"):
        try:
            import yaml
        except ImportError as e:  # профиль в YAML требует pyyaml
            raise RuntimeError(
                f"для {path.name} нужен pyyaml (pip install pyyaml) "
                f"либо profile.json вместо yaml") from e
        data = yaml.safe_load(text) or {}
    else:
        data = json.loads(text or "{}")
    if not isinstance(data, dict):
        raise RuntimeError(f"{path}: ожидался объект на верхнем уровне")
    return data


def home() -> pathlib.Path:
    """Корень проекта (где лежат исходники и данные). `KB_HOME` перебивает."""
    env = os.environ.get("KB_HOME")
    if env:
        return pathlib.Path(env).expanduser().resolve()
    return pathlib.Path(__file__).resolve().parents[1]


def data_dir() -> pathlib.Path:
    """Каталог данных базы (`kb.sqlite`, `vectors.npy`, `raw/`). `KB_DATA` перебивает."""
    env = os.environ.get("KB_DATA")
    if env:
        return pathlib.Path(env).expanduser().resolve()
    return home() / "kb" / "data"


def config_path() -> pathlib.Path | None:
    """Путь к действующему профилю проекта (None — профиля нет)."""
    env = os.environ.get("KB_PROJECT_CONFIG")
    if env:
        path = pathlib.Path(env).expanduser()
        if path.exists():
            return path.resolve()
        raise RuntimeError(f"KB_PROJECT_CONFIG указывает на отсутствующий файл: {path}")
    for base in (home(), home() / "kb"):
        for name in CONFIG_NAMES:
            path = base / name
            if path.exists():
                return path
    return None


def _merge(base: dict, extra: dict) -> dict:
    """Глубокое слияние: профиль дополняет умолчания, не теряя отсутствующие ключи."""
    out = dict(base)
    for key, val in (extra or {}).items():
        if isinstance(val, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], val)
        else:
            out[key] = val
    return out


@functools.lru_cache(maxsize=8)
def _load_cached(_stamp: tuple) -> dict:
    path = config_path()
    if path is None:
        return dict(DEFAULTS)
    return _merge(DEFAULTS, _read_yaml_or_json(path))


def load() -> dict:
    """Профиль проекта (кэш сбрасывается при изменении файла)."""
    path = config_path()
    stamp = (str(path), path.stat().st_mtime if path and path.exists() else 0.0)
    return _load_cached(stamp)


def reload() -> dict:
    """Перечитать профиль (нужно после правки файла в живом процессе)."""
    _load_cached.cache_clear()
    return load()


def get(dotted: str, default: Any = None) -> Any:
    """Значение по пути через точку: `sources.confluence.space`."""
    node: Any = load()
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            return default
        node = node[part]
    return node if node is not None else default


def source(name: str) -> dict:
    """Настройки одного источника (`sources.<name>`), всегда словарь."""
    val = get(f"sources.{name}", {}) or {}
    return val if isinstance(val, dict) else {}


def path_of(dotted: str, default: Any = None) -> pathlib.Path | None:
    """Путь из профиля: относительный считается от корня проекта, `~` раскрывается."""
    val = get(dotted, default)
    if not val:
        return None
    path = pathlib.Path(str(val)).expanduser()
    return path if path.is_absolute() else home() / path


# --- секреты -----------------------------------------------------------------

_SECRET_FILES = ("{home}/.env", "{home}/kb/.env", "~/.kb/secrets.env")

# Переменные, которые мастер первого запуска пишет в kb/.env: без загрузки в
# окружение они действовали бы только для секретов, а модельные настройки
# читались бы мимо файла — «настроил в интерфейсе, а CLI не видит».
ENV_EXPORT_KEYS = ("KB_API_BASE", "KB_API_KEY", "KB_EMBED_MODEL", "KB_EMBED",
                   "KB_EMBED_BUILD", "KB_CHAT_MODEL", "KB_ANSWER_MODEL", "KB_CHEAP_MODEL",
                   "KB_PROJECT", "KB_HOME", "KB_DATA", "KB_PROJECT_CONFIG")


def load_env() -> dict:
    """Экспортировать настройки из .env проекта в окружение процесса.

    Приоритет у уже заданных переменных окружения: .env — значения по умолчанию,
    а не перебивка (`set KB_EMBED=local` в консоли должно работать).
    """
    exported: dict = {}
    seen = set()
    for pattern in _SECRET_FILES:
        path = pathlib.Path(pattern.format(home=home())).expanduser()
        if not path.exists() or path in seen:
            continue
        seen.add(path)
        for key, val in _parse_env_file(path).items():
            if key not in ENV_EXPORT_KEYS or not val:
                continue
            if os.environ.get(key):
                continue
            os.environ[key] = val
            exported[key] = val
    return exported



def _parse_env_file(path: pathlib.Path) -> dict:
    out: dict = {}
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        out[key.strip()] = val.strip().strip('"').strip("'")
    return out


def secret(name: str, default: str = "") -> str:
    """Значение секрета: окружение → файлы .env проекта → файл из профиля.

    В профиле хранится только ИМЯ переменной, не значение.
    """
    if not name:
        return default
    if os.environ.get(name):
        return os.environ[name].strip()
    seen = set()
    for pattern in _SECRET_FILES:
        path = pathlib.Path(pattern.format(home=home())).expanduser()
        if not path.exists() or path in seen:
            continue
        seen.add(path)
        val = _parse_env_file(path).get(name)
        if val:
            return val
    explicit = get("provider.api_key_file", "") or source("secrets").get("file", "")
    if explicit:
        val = _parse_env_file(pathlib.Path(explicit).expanduser()).get(name)
        if val:
            return val
    return default


def redact(value: str, keep: int = 4) -> str:
    """Секрет для логов: `abcd…wxyz` вместо полного значения."""
    if not value:
        return ""
    if len(value) <= keep * 2:
        return "***"
    return f"{value[:keep]}…{value[-keep:]}"


def summary() -> dict:
    """Что загружено — для `kb doctor` и диагностики."""
    path = config_path()
    conf = load()
    return {
        "home": str(home()),
        "data": str(data_dir()),
        "config": str(path) if path else None,
        "project_key": (conf.get("project") or {}).get("key") or "",
        "embed_model": (conf.get("embeddings") or {}).get("model"),
        "api_base": (conf.get("provider") or {}).get("api_base"),
    }


# --- подписи проекта для промптов, справки и заголовков ----------------------

def project_key() -> str:
    """Короткая метка проекта («ПроектХ»). Пустая строка, если профиль не задан."""
    return str((load().get("project") or {}).get("key") or "")


def project_name() -> str:
    """Полное название проекта для интерфейса и промптов."""
    conf = load().get("project") or {}
    return str(conf.get("name") or conf.get("key") or "проект")


def project_customer() -> str:
    """Заказчик — как называть его в промптах."""
    return str((load().get("project") or {}).get("customer") or "")


def product() -> str:
    """Внедряемый продукт («1С:ERP» и т. п.)."""
    return str((load().get("project") or {}).get("product") or "учётная система")


def extension_label() -> str:
    """Как называть доработки/расширение в карточках объектов."""
    return str((load().get("1c") or {}).get("extension_label") or "доработка")


def project_intro() -> str:
    """«1С:ERP (ПроектХ, заказчик ООО «Заказчик»)» — подстановка в промпты."""
    conf = load().get("project") or {}
    inner: list[str] = []
    if conf.get("key") or conf.get("name"):
        inner.append(project_name())
    cust = project_customer()
    if cust:
        inner.append(f"заказчик {cust}")
    head = product()
    return f"{head} ({', '.join(inner)})" if inner else head


__all__ = ["home", "data_dir", "config_path", "load", "reload", "get", "source",
           "secret", "redact", "summary", "DEFAULTS", "CONFIG_NAMES"]
