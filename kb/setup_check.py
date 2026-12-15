# -*- coding: utf-8 -*-
"""Первый запуск базы знаний: проверки окружения, настройки, создание пустой БД.

Мастер в интерфейсе отвечает на три вопроса: «всё ли на месте» (зависимости, профиль,
ключ, индекс), «чем считать эмбеддинги» (провайдер и модель) и «с чего начать» (первый
источник с файлами). Поэтому здесь только механика: проверки, запись параметров в
`kb/.env` и создание схемы индекса.

Почему `.env`, а не `project.yaml`: профиль проекта правится руками и хранит
комментарии, которые нельзя сохранить при машинной записи YAML. `kb/.env` уже читает
`project_config.secret()` для ключей, а `load_env()` доводит до окружения модельные
переменные — так настройка из интерфейса действует и на CLI, и на ночной прогон.

Секреты наружу не отдаются: ключ уходит в браузер только маской (`sk-3-Q…abcd`).
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import config, embed, project_config, store, source_registry

STATE_PATH: Path = config.KB_DIR / "setup.json"
DEPENDENCIES = ("yaml", "numpy", "bs4", "docx", "openpyxl")


# --------------------------------------------------------------------------- утилиты

def _mask(value: str) -> str:
    value = str(value or "")
    if not value:
        return ""
    if len(value) <= 10:
        return value[:2] + "…"
    return value[:5] + "…" + value[-4:]


def _probe_write(path: Path) -> tuple[bool, str]:
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / ".kb_write_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return True, ""
    except OSError as exc:
        return False, f"{type(exc).__name__}: {exc}"


def key_source() -> str:
    """Откуда взят ключ: окружение / .env / файл из профиля. Нужно, чтобы не просить его заново.

    Порядок тот же, что у `project_config.secret()`: окружение → стандартные `.env`
    проекта → `provider.api_key_file` из профиля. Файл из профиля проверять обязательно:
    без него найденный ключ показывался как «источник не определён», и мастер выглядел
    противоречиво («найден» и «не знаю откуда»).
    """
    primary = (project_config.get("provider.api_key_env") or "KB_API_KEY").strip()
    backup = (project_config.get("provider.api_key_fallback_env") or "").strip()
    for name in (primary, backup):
        if not name:
            continue
        if os.environ.get(name):
            return f"окружение ({name})"
        for pattern in project_config._SECRET_FILES:          # noqa: SLF001 — общий список мест
            path = Path(pattern.format(home=config.BASE)).expanduser()
            if path.exists() and any(line.strip().startswith(name + "=")
                                     for line in path.read_text(encoding="utf-8",
                                                                errors="replace").splitlines()):
                return f"файл {path.name} ({name})"
        explicit = project_config.get("provider.api_key_file", "") or ""
        if explicit:
            path = Path(explicit).expanduser()
            if path.exists() and any(line.strip().startswith(name + "=")
                                     for line in path.read_text(encoding="utf-8",
                                                                errors="replace").splitlines()):
                return f"файл {path.name} ({name})"
    return ""


def _dismiss_state() -> dict:
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8") or "{}")
    except (OSError, ValueError):
        return {}


def _save_dismiss(value: bool) -> None:
    data = _dismiss_state()
    data["wizard_dismissed"] = bool(value)
    data["updated"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    try:
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        STATE_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        pass


# --------------------------------------------------------------------------- проверки

def _check(items: list[dict], cid: str, title: str, level: str, detail: str,
           value=None, action: str = "") -> None:
    items.append({"id": cid, "title": title, "level": level, "detail": detail,
                  "value": value, "action": action})


def checks() -> list[dict]:
    """Полный список проверок первого запуска (без сетевых вызовов)."""
    out: list[dict] = []

    # 1. каталоги
    ok, err = _probe_write(config.KB_DIR)
    _check(out, "dirs", "Каталог данных", "ok" if ok else "fail",
           f"{config.KB_DIR}" + ("" if ok else f" — нет записи: {err}"),
           action="" if ok else "проверьте права на каталог")

    # 2. профиль проекта
    profile_path = project_config.config_path()
    key = (project_config.get("project.key") or "").strip()
    if profile_path is not None and profile_path.exists():
        _check(out, "profile", "Профиль проекта", "ok" if key else "warn",
               f"{profile_path.name}: проект «{key or 'не задан'}»", value=key)
    else:
        _check(out, "profile", "Профиль проекта", "warn",
               "нет project.yaml — работают значения по умолчанию",
               action="создайте project.yaml или задайте KB_PROJECT")

    # 3. зависимости
    missing = []
    for name in DEPENDENCIES:
        try:
            __import__(name)
        except ImportError:
            missing.append(name)
    try:
        __import__("pymupdf")
        pdf_ok = True
    except ImportError:
        try:
            __import__("fitz")
            pdf_ok = True
        except ImportError:
            pdf_ok = False
    if not pdf_ok:
        missing.append("pymupdf")
    _check(out, "deps", "Библиотеки разбора", "ok" if not missing else "fail",
           f"Python {sys.version.split()[0]}; " +
           ("все на месте" if not missing else "нет: " + ", ".join(missing)),
           value={"python": sys.version.split()[0], "missing": missing},
           action="" if not missing else "pip install " + " ".join(missing))

    # 4. ключ провайдера
    try:
        secret = config.api_key()
        source = key_source()
        _check(out, "key", "Ключ провайдера", "ok",
               f"найден: {_mask(secret)} ({source or 'источник не определён'})")
    except Exception as exc:                     # noqa: BLE001 — ждём именно RuntimeError
        _check(out, "key", "Ключ провайдера", "fail", str(exc),
               action="введите ключ в мастере — он сохранится в kb/.env")

    # 5. база
    db = config.DB_PATH
    if not db.exists():
        _check(out, "db", "База индекса", "fail", f"нет файла {db}",
               action="создать пустую базу (кнопка ниже) или собрать индекс")
    else:
        size = db.stat().st_size / 1048576
        chunks = 0
        try:
            con = store.connect()
            try:
                chunks = con.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
            finally:
                con.close()
        except Exception as exc:                 # noqa: BLE001
            _check(out, "db", "База индекса", "fail",
                   f"{db.name} не читается: {type(exc).__name__}: {exc}")
            chunks = -1
        if chunks >= 0:
            _check(out, "db", "База индекса", "ok" if chunks else "warn",
                   f"{db.name} · {size:.1f} МБ · фрагментов {chunks}",
                   value={"chunks": chunks, "mb": round(size, 1)},
                   action="" if chunks else "загрузите первый источник")

    # 6. векторы
    vec = config.VEC_PATH
    if vec.exists() and config.DB_PATH.exists():
        try:
            mat = store.load_vectors()
            dim = int(mat.shape[1]) if mat.ndim == 2 else 0
            rows = int(mat.shape[0])
            size = vec.stat().st_size / 1048576
            level, detail = "ok", (f"{rows} строк × {dim} при модели {config.EMBED_MODEL} "
                                  f"({config.EMBED_DIM})")
            if dim and dim != config.EMBED_DIM:
                level = "fail"
                detail += " — размерность не совпадает с моделью, нужна пересборка"
            _check(out, "vectors", "Векторы", level, detail,
                   value={"rows": rows, "dim": dim}, action="" if level == "ok"
                   else "пересоберите индекс целиком")
        except Exception as exc:                 # noqa: BLE001
            _check(out, "vectors", "Векторы", "fail", f"{type(exc).__name__}: {exc}")
    elif config.DB_PATH.exists():
        _check(out, "vectors", "Векторы", "warn", f"нет {vec.name} — поиск пойдёт без векторов")

    # 7. движок эмбеддингов
    light = embed.status_light()
    _check(out, "embed", "Модель эмбеддингов", "ok",
           f"{config.EMBED_MODEL}, режим {light.get('backend')}, "
           f"сборка {light.get('build_backend')}",
           value={"model": config.EMBED_MODEL, "backend": light.get("backend"),
                  "build_backend": light.get("build_backend"), "dim": config.EMBED_DIM})

    # 8. источники
    # `source_registry` — только то, что добавлено руками через «+ Источник» (папка с файлами).
    # У проекта с профилем он пуст: корпуса приходят из project.yaml (confluence, mail,
    # telegram, встречи, Excel, файлы) и уже лежат в индексе. Раньше проверка смотрела только
    # реестр и на полной базе (27 корпусов, 53 тыс. фрагментов) писала «0 источников —
    # создайте первый источник»; мастер из-за этого выглядел сломанным.
    items = source_registry.items()
    files = sum(len(source_registry.disk_files(i)) for i in items)
    stats = source_registry.db_stats()
    indexed = sum(1 for i in items if (stats.get(i["slug"]) or {}).get("chunks"))
    corpora = 0
    if config.DB_PATH.exists():
        try:
            con = store.connect()
            try:
                corpora = int(con.execute(
                    "SELECT COUNT(DISTINCT source) FROM chunks").fetchone()[0] or 0)
            finally:
                con.close()
        except Exception:                        # noqa: BLE001 — подсказка не критична
            corpora = 0
    _check(out, "sources", "Источники", "ok" if (items or corpora) else "warn",
           f"своих {len(items)} (файлов {files}, с фрагментами {indexed}), "
           f"корпусов в индексе {corpora}"
           + ("" if (items or corpora) else " — создайте первый источник"),
           value={"items": len(items), "files": files, "indexed": indexed,
                  "corpora": corpora})

    # 9. сборка
    if config.DB_PATH.exists():
        con = store.connect()
        try:
            meta = store.get_meta(con)
        finally:
            con.close()
        built = meta.get("built_at") or ""
        _check(out, "build", "Последняя сборка", "ok" if built else "warn",
               built or "индекс ещё не собирался", value={"built_at": built})
    return out


def state() -> dict:
    """Сводка для баннера мастера: нужен ли он и что уже настроено."""
    rows = checks()
    fails = [r for r in rows if r["level"] == "fail"]
    db_chunks = 0
    corpora = 0
    for r in rows:
        if r["id"] == "db" and isinstance(r.get("value"), dict):
            db_chunks = int(r["value"].get("chunks") or 0)
        if r["id"] == "sources" and isinstance(r.get("value"), dict):
            corpora = int(r["value"].get("corpora") or 0)
    dismissed = bool(_dismiss_state().get("wizard_dismissed"))
    needs = bool(fails) or db_chunks == 0
    try:
        from . import source_ingest as _ingest
        build_ready = _ingest.build_readiness()
    except Exception:                            # noqa: BLE001 — подсказка не критична
        build_ready = {"has_corpus": False}
    return {"needs_wizard": needs and not dismissed,
            "needs_setup": needs,
            "dismissed": dismissed,
            "ready": not fails and db_chunks > 0,
            "checks": rows,
            "build_ready": build_ready,
            "counts": {"chunks": db_chunks, "sources": len(source_registry.items()),
                       "corpora": corpora},
            "settings": settings()}


def settings() -> dict:
    try:
        secret = config.api_key()
        have_key = True
    except Exception:                            # noqa: BLE001
        secret, have_key = "", False
    return {
        "api_base": config.API_BASE,
        "api_key_masked": _mask(secret),
        "api_key_present": have_key,
        "api_key_source": key_source(),
        "embed_model": config.EMBED_MODEL,
        "embed_dim": config.EMBED_DIM,
        "embed_backend": embed.status_light().get("backend"),
        "build_backend": embed.status_light().get("build_backend"),
        "project": config.DEFAULT_PROJECT,
        "chat_model": config.CHAT_MODEL,
        "env_file": str(config.BASE / "kb" / ".env"),
        "home": str(config.BASE),
        "data_dir": str(config.KB_DIR),
    }


# --------------------------------------------------------------------------- сеть

def probe(model: str = "", api_base: str = "", api_key: str = "") -> dict:
    """Реальный вызов эмбеддингов провайдера: размерность, задержка, текст ошибки.

    Идём напрямую в API, а не через `embed.embed_texts`: тот в режиме `auto` молча
    уходит на локальную ONNX, и «проверка провайдера» показала бы не то, что проверяли.
    """
    base = (api_base or config.API_BASE).rstrip("/")
    key = api_key or config.api_key()
    name = model or config.EMBED_MODEL
    payload = json.dumps({"model": name, "input": ["проверка эмбеддинга базы знаний"]},
                         ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(base + "/embeddings", data=payload,
                                 headers={"Authorization": f"Bearer {key}",
                                          "Content-Type": "application/json"})
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", "replace")[:400]
        except Exception:                        # noqa: BLE001
            pass
        return {"ok": False, "error": f"HTTP {exc.code}: {body or exc.reason}",
                "ms": round((time.perf_counter() - t0) * 1000), "api_base": base}
    except Exception as exc:                     # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}",
                "ms": round((time.perf_counter() - t0) * 1000), "api_base": base}
    ms = round((time.perf_counter() - t0) * 1000)
    try:
        vector = data["data"][0]["embedding"]
    except (KeyError, IndexError, TypeError):
        return {"ok": False, "error": "ответ без поля data[0].embedding",
                "ms": ms, "api_base": base}
    return {"ok": True, "dim": len(vector), "ms": ms, "model": name, "api_base": base,
            "usage": data.get("usage") or {}}


# --------------------------------------------------------------------------- настройки

_ENV_KEYS = ("KB_API_BASE", "KB_API_KEY", "KB_EMBED_MODEL", "KB_EMBED", "KB_EMBED_BUILD")


def _env_path() -> Path:
    return config.BASE / "kb" / ".env"


def _read_env() -> dict[str, str]:
    path = _env_path()
    out: dict[str, str] = {}
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return out


def _write_env(values: dict[str, str]) -> None:
    path = _env_path()
    current = _read_env()
    current.update({k: v for k, v in values.items() if v is not None})
    lines = ["# Настройки базы знаний (kb/.env). Правится мастером первого запуска в интерфейсе.",
             "# Ключи провайдера здесь же: файл не коммитить."]
    for key in _ENV_KEYS:
        if key in current:
            value = current[key]
            quoted = f'"{value}"' if any(c in value for c in " #") else value
            lines.append(f"{key}={quoted}")
    for key, value in current.items():            # посторонние переменные сохраняем
        if key not in _ENV_KEYS:
            lines.append(f"{key}={value}")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    tmp.replace(path)


def save_settings(payload: dict) -> dict:
    """Записать параметры в kb/.env и применить к живому процессу."""
    values: dict[str, str] = {}
    if payload.get("api_base"):
        values["KB_API_BASE"] = str(payload["api_base"]).strip().rstrip("/")
    if payload.get("api_key"):
        values["KB_API_KEY"] = str(payload["api_key"]).strip()
        # профиль может искать ключ под резервным именем — кладём и его, чтобы
        # цепочка api_key() нашла значение без правки project.yaml
        fallback = (project_config.get("provider.api_key_fallback_env") or "").strip()
        if fallback:
            values[fallback] = values["KB_API_KEY"]
    if payload.get("embed_model"):
        values["KB_EMBED_MODEL"] = str(payload["embed_model"]).strip()
    if payload.get("embed_backend"):
        mode = str(payload["embed_backend"]).strip().lower()
        if mode not in ("auto", "local", "api"):
            raise ValueError("режим эмбеддингов: auto, local или api")
        values["KB_EMBED"] = mode
    if payload.get("build_backend"):
        mode = str(payload["build_backend"]).strip().lower()
        if mode not in ("api", "local"):
            raise ValueError("режим сборки: api или local")
        values["KB_EMBED_BUILD"] = mode
    if not values:
        raise ValueError("нечего сохранять")
    _write_env(values)

    # живой процесс: иначе до перезапуска сервера поиск ходил бы по старым значениям
    for key, value in values.items():
        os.environ[key] = value
    if "KB_API_BASE" in values:
        config.API_BASE = values["KB_API_BASE"]
    if "KB_EMBED_MODEL" in values:
        config.EMBED_MODEL = values["KB_EMBED_MODEL"]
    if "KB_EMBED" in values:
        config.EMBED_BACKEND = values["KB_EMBED"]
        try:
            embed.use_backend(values["KB_EMBED"])
        except Exception:                        # noqa: BLE001 — режим применится при вызове
            pass
    if "KB_EMBED_BUILD" in values:
        config.EMBED_BUILD_BACKEND = values["KB_EMBED_BUILD"]
    return {"saved": sorted(values.keys()), "env_file": str(_env_path()),
            "settings": settings()}


# --------------------------------------------------------------------------- база

def init_db() -> dict:
    """Создать пустую БД со схемой (если файла нет). Индекс наполняется ингестом."""
    created = not config.DB_PATH.exists()
    config.KB_DIR.mkdir(parents=True, exist_ok=True)
    con = store.connect()
    try:
        store.init_schema(con)
        chunks = con.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
        store.set_meta(con, embed_model=config.EMBED_MODEL, dim=config.EMBED_DIM,
                       built_at=time.strftime("%Y-%m-%dT%H:%M:%S"),
                       initialized_by="setup-wizard")
    finally:
        con.close()
    return {"created": created, "db": str(config.DB_PATH), "chunks": chunks,
            "size_mb": round(config.DB_PATH.stat().st_size / 1048576, 2)}


def dismiss(value: bool = True) -> dict:
    _save_dismiss(bool(value))
    return {"wizard_dismissed": bool(value)}
