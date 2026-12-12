# -*- coding: utf-8 -*-
"""Ингест мастер-файла проекта — отдельный источник, а не книга в корпусе Excel.

Зачем отдельно: мастер-файл — это реестр ФР/ФТ с ИСТОРИЧЕСКИМИ кодами (коды стоят
в колонках «Код ФР»/«Код ФТ», справочники они не переписывают), у него свои пределы
нарезки (700 строк на лист, 700 символов на значение) и свой вес в выдаче. В общем
корпусе Excel он читался бы обрезанным по 100 строк / 120 символов, без разметки
и без возможности фильтровать «только мастер-файл» на уровне источника.

Пишет JSONL: kb/data/raw/master/master.jsonl
Запуск: python -m kb.ingest_master [--file ПУТЬ]

Дальше: python -m kb.make_episodes && python -m kb.build (или ночной прогон, шаг 2.7).
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from . import config, project_config
from .ingest_xlsx import DEFAULT_MASTER_ORIGIN, file_fragments, master_defaults

BASE = config.BASE
OUT = config.RAW_DIR / "master"
SOURCE = "master"


def master_path() -> Path | None:
    """Книга-мастер: env KB_MASTER_FILE → профиль (sources.files.master_file)."""
    import os
    env = os.environ.get("KB_MASTER_FILE", "").strip()
    if env:
        return Path(env).expanduser()
    return project_config.path_of("sources.files.master_file")


def file_rows(path: Path) -> list[dict]:
    """Фрагменты мастер-файла с параметрами реестра (коды из колонок, длинные значения)."""
    md = master_defaults(path) or {
        "max_rows": int(project_config.get("sources.xlsx.master_max_rows") or 700),
        "value_chars": int(project_config.get("sources.xlsx.master_value_chars") or 700),
        "codes_from_columns": True,
        "origin_label": DEFAULT_MASTER_ORIGIN,
    }
    rows = file_fragments(path,
                          md.get("max_rows", 700),
                          md.get("value_chars", 700),
                          md.get("codes_from_columns", True),
                          md.get("origin_label") or DEFAULT_MASTER_ORIGIN)
    for r in rows:
        r["source"] = SOURCE
        r["origin"] = r.get("origin") or DEFAULT_MASTER_ORIGIN
    return rows


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="ingest_master")
    ap.add_argument("--file", default="", help="книга-мастер (по умолчанию — из профиля)")
    args = ap.parse_args(argv)

    path = Path(args.file) if args.file else master_path()
    if not path:
        print("не задан мастер-файл: sources.files.master_file в профиле или KB_MASTER_FILE")
        return 2
    if not path.exists():
        print(f"нет файла: {path}")
        return 2
    try:
        rel = path.relative_to(BASE).as_posix()
    except ValueError:
        rel = path.as_posix()
    rows = file_rows(path)
    if not rows:
        print("фрагментов нет — проверить структуру книги")
        return 1
    OUT.mkdir(parents=True, exist_ok=True)
    target = OUT / "master.jsonl"
    payload = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
    config.write_if_changed(target, payload)
    chars = sum(len(r["text"]) for r in rows)
    print(f"{rel}: {len(rows)} фрагментов, {chars:,} символов, "
          f"с кодом ФР {sum(1 for r in rows if r['fr_codes'])}, "
          f"с кодом ФТ {sum(1 for r in rows if r['ft_codes'])} -> {target}")
    print("дальше: python -m kb.make_episodes && python -m kb.build")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
