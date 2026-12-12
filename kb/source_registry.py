# -*- coding: utf-8 -*-
"""Реестр источников: пользовательские корпуса, их файлы и параметры нарезки.

Зачем отдельный реестр, а не `project.yaml`: профиль проекта описывает системные
интеграции (Confluence, почта, Telegram) и правится руками — там живут комментарии и
порядок разделов, которые нельзя сохранить при записи из интерфейса. Источники же,
созданные в веб-интерфейсе, — это пользовательские данные: их состав меняется
ежедневно, и он лежит рядом с индексом.

Раскладка:

    kb/data/source_registry.json         реестр (атомарная запись)
    kb/data/sources/<slug>/files/…       файлы, загруженные через интерфейс
    kb/data/raw/<slug>/<doc>.jsonl       выгрузка фрагментов для add_source

Источник адресуется `slug` — латиница/цифры/подчёркивания. `slug` попадает в колонку
`chunks.source`, поэтому он не должен совпадать с системными корпусами (`chtz`, `chat`,
`pmi`, `confluence…`) и с ключами загрузчиков `add_source.KNOWN`, иначе add_source
возьмёт чужой загрузчик и разберёт нашу выгрузку неверно.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import time
from pathlib import Path

from . import config

REGISTRY_PATH: Path = config.KB_DIR / "source_registry.json"
SOURCES_DIR: Path = config.KB_DIR / "sources"

# Системные источники индекса: их наполняют ночные ингесты, а не реестр.
SYSTEM_SOURCES = {
    "chtz", "pmi", "master", "chat", "email", "email_thread", "meeting", "modeling",
    "xlsx", "project", "doc", "docs", "confluence", "conf",
}
# Ключи загрузчиков add_source.KNOWN (см. add_source) — slug не должен с ними пересекаться.
RESERVED = SYSTEM_SOURCES | {"pmi", "xlsx", "meetings", "mail", "raw", "files", "data"}

SLUG_RE = re.compile(r"^[a-z][a-z0-9_]{1,40}$")

# Что умеет разобрать конвейер: расширение → способ чтения.
ALLOWED_EXT = ("docx", "pdf", "md", "txt", "html", "htm", "csv", "json", "rtf", "xlsx")

DEFAULT_CHUNK_CHARS = 1200
DEFAULT_MAX_CHARS = 1800
MAX_FILE_BYTES = 200 * 1024 * 1024          # больше — не загрузка, а копирование дампа
TABLE_EXTS = ("xlsx", "csv")                 # для них есть режим «построчно»

_TRANSLIT = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e", "ж": "zh",
    "з": "z", "и": "i", "й": "i", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o",
    "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f", "х": "h", "ц": "c",
    "ч": "ch", "ш": "sh", "щ": "sch", "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu",
    "я": "ya",
}


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _atomic_write(path: Path, text: str) -> None:
    """Запись через временный файл: оборванная запись не должна съесть реестр."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def translit(text: str) -> str:
    out = []
    for ch in str(text or "").lower():
        if ch in _TRANSLIT:
            out.append(_TRANSLIT[ch])
        elif ch.isalnum() and ch.isascii():
            out.append(ch)
        else:
            out.append("_")
    slug = re.sub(r"_+", "_", "".join(out)).strip("_")[:40]
    return slug or "source"


def normalize_slug(value: str) -> str:
    slug = translit(value)
    if not SLUG_RE.match(slug):
        raise ValueError(f"недопустимый код источника: {value!r} (нужно {SLUG_RE.pattern})")
    return slug


def _uniq_slug(base: str, taken: set[str]) -> str:
    if base not in taken and base not in RESERVED:
        return base
    for i in range(2, 100):
        cand = f"{base}_{i}"
        if cand not in taken and cand not in RESERVED:
            return cand
    raise ValueError(f"не удалось подобрать свободный код для {base!r}")


# --------------------------------------------------------------------------- чтение/запись

def load() -> dict:
    """Реестр целиком; отсутствующий или битый файл — пустой реестр (не падение)."""
    if not REGISTRY_PATH.exists():
        return {"version": 1, "updated": "", "items": []}
    try:
        data = json.loads(REGISTRY_PATH.read_text(encoding="utf-8") or "{}")
    except (OSError, ValueError):
        return {"version": 1, "updated": "", "items": []}
    if not isinstance(data.get("items"), list):
        data["items"] = []
    data.setdefault("version", 1)
    return data


def save(data: dict) -> None:
    data["version"] = 1
    data["updated"] = _now()
    _atomic_write(REGISTRY_PATH, json.dumps(data, ensure_ascii=False, indent=1))


def items() -> list[dict]:
    return load().get("items") or []


def get(slug: str) -> dict | None:
    slug = str(slug or "")
    for item in items():
        if item.get("slug") == slug:
            return item
    return None


def require(slug: str) -> dict:
    item = get(slug)
    if item is None:
        raise KeyError(f"источник не найден: {slug}")
    return item


# --------------------------------------------------------------------------- CRUD

def _clean_settings(payload: dict, base: dict | None = None) -> dict:
    """Проверенные параметры нарезки и отбора файлов (источник правды — здесь)."""
    src = dict(base or {})
    chunk_chars = int(payload.get("chunk_chars", src.get("chunk_chars") or DEFAULT_CHUNK_CHARS))
    max_chars = int(payload.get("max_chars", src.get("max_chars") or DEFAULT_MAX_CHARS))
    if not 300 <= chunk_chars <= 4000:
        raise ValueError("размер фрагмента: допустимо 300…4000 символов")
    if not chunk_chars <= max_chars <= 8000:
        raise ValueError("предел фрагмента: не меньше размера фрагмента и не больше 8000")
    exts = payload.get("extensions", src.get("extensions") or list(ALLOWED_EXT[:6]))
    if isinstance(exts, str):
        exts = [e.strip().lstrip(".").lower() for e in exts.replace(";", ",").split(",") if e.strip()]
    exts = [str(e).lstrip(".").lower() for e in exts if str(e).strip()]
    bad = [e for e in exts if e not in ALLOWED_EXT]
    if bad:
        raise ValueError(f"расширения не поддерживаются: {', '.join(bad)}; допустимые: "
                         f"{', '.join(ALLOWED_EXT)}")
    paths = payload.get("paths", src.get("paths") or [])
    if isinstance(paths, str):
        paths = [p.strip() for p in paths.split("\n") if p.strip()]
    # Построчная загрузка: 1 строка таблицы = 1 фрагмент. Применима только к xlsx/csv —
    # для остальных форматов строк как структурной единицы нет.
    table_rows = payload.get("table_rows", src.get("table_rows", False))
    if isinstance(table_rows, str):
        table_rows = table_rows.strip().lower() in ("1", "true", "on", "yes", "да")
    # Показывать подчинённых источника (файлы/листы) в едином фильтре.
    # false — в фильтре останется только источник целиком.
    subfilters = payload.get("subfilters", src.get("subfilters", True))
    if isinstance(subfilters, str):
        subfilters = subfilters.strip().lower() in ("1", "true", "on", "yes", "да")
    return {"chunk_chars": chunk_chars, "max_chars": max_chars,
            "extensions": exts or list(ALLOWED_EXT[:6]), "paths": paths,
            "table_rows": bool(table_rows), "subfilters": bool(subfilters)}


def create(payload: dict) -> dict:
    name = str(payload.get("name") or "").strip()
    if not name:
        raise ValueError("нужно название источника")
    if len(name) > 120:
        raise ValueError("название длиннее 120 символов")
    data = load()
    taken = {i.get("slug") for i in data["items"]}
    raw_slug = str(payload.get("slug") or "").strip()
    slug = _uniq_slug(normalize_slug(raw_slug) if raw_slug else translit(name), taken)
    settings = _clean_settings(payload)
    now = _now()
    item = {
        "slug": slug,
        "name": name,
        "description": str(payload.get("description") or "")[:500],
        "kind": "files",
        "project": str(payload.get("project") or config.DEFAULT_PROJECT or ""),
        "created": now,
        "updated": now,
        "last_ingest": "",
        "last_ingest_stats": {},
        "files": [],
        **settings,
    }
    SOURCES_DIR.joinpath(slug, "files").mkdir(parents=True, exist_ok=True)
    data["items"].append(item)
    save(data)
    return item


def update(slug: str, payload: dict) -> dict:
    data = load()
    for item in data["items"]:
        if item.get("slug") != slug:
            continue
        if "name" in payload:
            name = str(payload.get("name") or "").strip()
            if not name:
                raise ValueError("название не может быть пустым")
            item["name"] = name[:120]
        if "description" in payload:
            item["description"] = str(payload.get("description") or "")[:500]
        if "project" in payload:
            item["project"] = str(payload.get("project") or "")
        item.update(_clean_settings(payload, item))
        item["updated"] = _now()
        save(data)
        return item
    raise KeyError(f"источник не найден: {slug}")


def delete(slug: str, *, drop_files: bool = True) -> dict:
    """Убрать источник из реестра. Фрагменты из индекса удаляет source_ingest.drop_source."""
    data = load()
    keep, removed = [], None
    for item in data["items"]:
        if item.get("slug") == slug:
            removed = item
        else:
            keep.append(item)
    if removed is None:
        raise KeyError(f"источник не найден: {slug}")
    data["items"] = keep
    save(data)
    if drop_files:
        shutil.rmtree(SOURCES_DIR / slug, ignore_errors=True)
        shutil.rmtree(config.RAW_DIR / slug, ignore_errors=True)
    return removed


# --------------------------------------------------------------------------- файлы

def source_dir(slug: str) -> Path:
    return SOURCES_DIR / slug / "files"


def raw_dir(slug: str) -> Path:
    return config.RAW_DIR / slug


def safe_name(filename: str) -> str:
    """Имя файла без путей и управляющих символов; расширение сохраняется."""
    base = str(filename or "").replace("\\", "/").split("/")[-1].strip()
    base = re.sub(r"[\x00-\x1f<>:\"|?*]+", "_", base).strip(". ")
    if not base:
        raise ValueError("пустое имя файла")
    stem, dot, ext = base.rpartition(".")
    if not dot:
        stem, ext = base, ""
    stem = stem[:90] or "file"
    ext = ext.lower()
    if ext and ext not in ALLOWED_EXT:
        raise ValueError(f"формат .{ext} не поддерживается; допустимые: {', '.join(ALLOWED_EXT)}")
    return f"{stem}.{ext}" if ext else stem


def _ext_ok(item: dict, name: str) -> bool:
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    return ext in {str(e).lower() for e in (item.get("extensions") or ALLOWED_EXT)}


def add_file(slug: str, filename: str, data: bytes) -> dict:
    """Положить файл в каталог источника.

    Файл с тем же именем — это новая версия документа: перезаписываем на месте,
    иначе в источнике копились бы «x.docx», «x_2.docx», и обновление выглядело бы
    как новый документ. То же содержимое — no-op.
    """
    item = require(slug)
    name = safe_name(filename)
    if not _ext_ok(item, name):
        raise ValueError(f"источник «{item['name']}» не принимает .{name.rsplit('.', 1)[-1]}: "
                         f"разрешены {', '.join(item.get('extensions') or [])}")
    if len(data) > MAX_FILE_BYTES:
        raise ValueError(f"файл больше {MAX_FILE_BYTES // (1024 * 1024)} МБ")
    if not data:
        raise ValueError("пустой файл")
    directory = source_dir(slug)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / name
    sha1 = hashlib.sha1(data).hexdigest()
    previous = next((f for f in (item.get("files") or []) if f.get("name") == name), None)
    if previous and previous.get("sha1") == sha1 and target.exists():
        return previous                     # тот же файл загружен повторно
    target.write_bytes(data)
    record = {"name": name, "path": str(target), "size": len(data), "sha1": sha1,
              "added": _now(), "status": "new", "chunks": 0, "error": "",
              "updated": bool(previous)}
    data_doc = load()
    for it in data_doc["items"]:
        if it.get("slug") == slug:
            files = [f for f in (it.get("files") or []) if f.get("name") != name]
            files.append(record)
            it["files"] = files
            it["updated"] = _now()
            break
    save(data_doc)
    return record


def remove_file(slug: str, name: str) -> dict:
    item = require(slug)
    target = source_dir(slug) / safe_name(name)
    removed = None
    data = load()
    for it in data["items"]:
        if it.get("slug") != slug:
            continue
        files = it.get("files") or []
        it["files"] = [f for f in files if f.get("name") != name]
        removed = next((f for f in files if f.get("name") == name), None)
        it["updated"] = _now()
    save(data)
    try:
        target.unlink()
    except OSError:
        pass
    try:
        (raw_dir(slug) / (Path(safe_name(name)).stem + ".jsonl")).unlink()
    except OSError:
        pass
    return removed or {"name": name, "slug": item.get("slug")}


def mark_files(slug: str, statuses: dict[str, dict]) -> None:
    """Записать в реестр результат ингеста: статус, число фрагментов, ошибку."""
    data = load()
    for it in data["items"]:
        if it.get("slug") != slug:
            continue
        for f in it.get("files") or []:
            patch = statuses.get(f.get("name"))
            if patch:
                f.update(patch)
        it["updated"] = _now()
        break
    save(data)


def touch_ingest(slug: str, stats: dict) -> None:
    data = load()
    for it in data["items"]:
        if it.get("slug") != slug:
            continue
        it["last_ingest"] = _now()
        it["last_ingest_stats"] = stats
        it["updated"] = _now()
        break
    save(data)


# --------------------------------------------------------------------------- обзор

def disk_files(item: dict) -> list[dict]:
    """Файлы источника на диске: загруженные через UI + файлы из папок `paths`."""
    out: dict[str, dict] = {}
    directory = source_dir(item["slug"])
    if directory.exists():
        for path in sorted(directory.rglob("*")):
            if path.is_file() and _ext_ok(item, path.name) and path.name != ".keep":
                try:
                    size = path.stat().st_size
                except OSError:
                    size = 0
                out[str(path)] = {"name": path.name, "path": str(path), "size": size,
                                  "origin": "upload"}
    for raw in item.get("paths") or []:
        path = Path(str(raw)).expanduser()
        if not path.is_absolute():
            path = config.BASE / path
        if path.is_file():
            if _ext_ok(item, path.name):
                out[str(path)] = {"name": path.name, "path": str(path),
                                  "size": path.stat().st_size, "origin": "folder"}
            continue
        if not path.is_dir():
            continue
        for sub in sorted(path.rglob("*")):
            if sub.is_file() and _ext_ok(item, sub.name):
                out[str(sub)] = {"name": sub.name, "path": str(sub),
                                 "size": sub.stat().st_size, "origin": "folder"}
    return list(out.values())


def db_stats() -> dict[str, dict]:
    """Фрагменты и документы по источникам — из индекса (одна агрегация на все источники).

    Ключ документа — то же выражение, что строит список дерева (см. `service.tree`):
    у книг ПМИ/Excel документ — файл (`meta.file`), а не хэш содержимого в `doc_id`.
    Иначе в таблице «Источники» у Excel стояло 449 документов, а в дереве — 143.
    """
    from . import store

    if not config.DB_PATH.exists():
        return {}
    con = store.connect()
    try:
        rows = con.execute(
            """SELECT source, COUNT(*) chunks,
                      COUNT(DISTINCT CASE
                        WHEN source IN ('pmi','xlsx','master')
                          THEN IFNULL(json_extract(meta_json,'$.file'), doc_id)
                        ELSE doc_id END) docs
                 FROM chunks GROUP BY source""").fetchall()
    finally:
        con.close()
    return {r["source"]: {"chunks": r["chunks"], "docs": r["docs"]} for r in rows}


def overview() -> list[dict]:
    """Источники для панели: реестровые (с файлами и покрытием) + системные (только чтение)."""
    stats = db_stats()
    out = []
    for item in items():
        files = disk_files(item)
        st = stats.get(item["slug"]) or {"chunks": 0, "docs": 0}
        indexed = {f.get("name") for f in (item.get("files") or []) if f.get("status") == "indexed"}
        out.append({
            "slug": item["slug"],
            "name": item.get("name") or item["slug"],
            "description": item.get("description") or "",
            "kind": "registry",
            "project": item.get("project") or "",
            "readonly": False,
            "chunk_chars": item.get("chunk_chars"),
            "max_chars": item.get("max_chars"),
            "table_rows": bool(item.get("table_rows")),
            "subfilters": bool(item.get("subfilters", True)),
            "extensions": item.get("extensions") or [],
            "paths": item.get("paths") or [],
            "created": item.get("created"),
            "updated": item.get("updated"),
            "last_ingest": item.get("last_ingest"),
            "last_ingest_stats": item.get("last_ingest_stats") or {},
            "files_total": len(files),
            "files_indexed": sum(1 for f in files if f["name"] in indexed),
            "bytes": sum(f.get("size") or 0 for f in files),
            "chunks": st["chunks"],
            "docs": st["docs"],
            "status": ("ready" if st["chunks"] else
                       "pending" if files else "empty"),
        })
    for source, st in sorted(stats.items(), key=lambda kv: -kv[1]["chunks"]):
        if get(source) or source in {i["slug"] for i in out}:
            continue
        conf_space = source.split(":", 1)[1] if source.startswith("confluence:") else ""
        # флаг «фильтр по подразделам» у системного источника живёт в профиле проекта
        from . import project_config
        sys_conf = (project_config.source("telegram") if source == "chat"
                    else project_config.source("confluence")
                    if source.startswith("confluence") else {}) or {}
        out.append({
            "slug": source, "name": conf_space and f"Confluence · {conf_space}" or source,
            "description": "системный корпус: наполняется ночным ингестом",
            "kind": "system", "readonly": True, "chunks": st["chunks"], "docs": st["docs"],
            "subfilters": bool(sys_conf.get("show_subfilters", True)),
            "files_total": 0, "files_indexed": 0, "bytes": 0, "status": "system",
            # страница-реестр Confluence — не отдельный корпус, а уровень внутри
            # пространства (как в дереве): без этого в таблице рядом стояли
            # «Confluence · PROJ 306 · 3 571» и 16 строк-реестров, и сумма
            # «подчинённых» не сходилась с общим
            "parent": (":".join(source.split(":")[:2])
                       if source.count(":") >= 2 else ""),
        })
    by_slug = {i["slug"]: i for i in out}
    for item in out:
        host = by_slug.get(item.get("parent") or "")
        if host:
            host["chunks"] += item["chunks"]
            host["docs"] += item["docs"]
    return out


def source_of_doc(slug: str) -> str:
    """Колонка `chunks.source` для источника реестра."""
    item = get(slug)
    return (item or {}).get("slug") or slug
