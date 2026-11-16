# -*- coding: utf-8 -*-
"""Ингест данных по доработкам проекта в базу знаний.

Источники (скиллы ntz-project-dorabotki и 1c-config-index-search):
1. `chtz_base.json` (профиль: `1c.chtz_base`) — реестр ЧТЗ: код ЧТЗ, связанные ФР, доработанные объекты
   (`objects`), объекты расширения (`ntz_objects`), ссылка на Confluence.
2. `config_index.json` (профиль: `1c.config_index`) — **готовый кэш** состава метаданных:
   `ntz_from_report` (объекты с нетиповыми реквизитами/ТЧ, `attr_src` → код ЧТЗ).

Отчёт сравнения (ОтчетОСравнении.txt) НЕ парсим: кэш `config_index.json` собран из него
скриптами `build_config_index.py` (+ `extract_chtz_attrs.py` для типов из ЧТЗ). Парсить
отчёт каждый раз — лишняя работа и риск расхождений с кэшем.

Коды строго разделяются: `chtz` — код ЧТЗ (МВА06), `fr_codes` — коды ФР (СКЛ03);
у одного ЧТЗ может быть несколько ФР.

Пишет JSONL в kb/data/raw/project/: chtz_base.jsonl, config_objects.jsonl.
Дальше — `kb.make_episodes` (подхватывает каталог) и `kb.cli build`.
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

from . import config, project_config

BASE = config.BASE
OUT = config.RAW_DIR / "project"
CHTZ_BASE = project_config.path_of("1c.chtz_base") or (BASE / "chtz_base.json")
CONFIG_INDEX = (project_config.path_of("1c.config_index")
                or (BASE / "config_index" / "config_index.json"))

CODE_RE = re.compile(r"\b([А-ЯЁ]{2,4})[._\s-]?(\d{1,3})(?:_([А-ЯЁ]{2,4})(\d{1,3}))?\b")


def codes_from(text: str) -> list[str]:
    out: list[str] = []
    for m in CODE_RE.finditer(text or ""):
        for cand in (m.group(1) + m.group(2), (m.group(3) + m.group(4)) if m.group(3) else None):
            if cand and cand not in out:
                out.append(cand)
    return out


def load_chtz_base() -> tuple[list[dict], dict[str, list[str]]]:
    raw = json.loads(CHTZ_BASE.read_text(encoding="utf-8-sig"))
    items = list(raw.values()) if isinstance(raw, dict) else list(raw)
    chtz_to_fr: dict[str, list[str]] = {}
    for it in items:
        chtz = (it.get("chtz") or "").strip().upper()
        frs = it.get("fr_codes") or []
        if isinstance(frs, str):
            frs = [frs]
        frs = [str(x).strip().upper() for x in frs if str(x).strip()]
        if chtz and frs:
            chtz_to_fr.setdefault(chtz, [])
            for fr in frs:
                if fr not in chtz_to_fr[chtz]:
                    chtz_to_fr[chtz].append(fr)
    return items, chtz_to_fr


def ingest_chtz_base(items: list[dict]) -> int:
    n = 0
    with (OUT / "chtz_base.jsonl").open("w", encoding="utf-8") as f:
        for it in items:
            chtz = (it.get("chtz") or "").strip().upper()
            topic = (it.get("topic") or "").strip()
            if not topic:
                continue
            objs = [str(x).strip() for x in (it.get("objects") or []) if str(x).strip()]
            ntz = [str(x).strip() for x in (it.get("ntz_objects") or []) if str(x).strip()]
            frs = it.get("fr_codes") or []
            if isinstance(frs, str):
                frs = [frs]
            frs = [str(x).strip().upper() for x in frs if str(x).strip()]
            parts = [f"ЧТЗ {chtz} — {topic}."]
            if objs:
                parts.append("Доработанные объекты: " + "; ".join(objs) + ".")
            if ntz:
                parts.append(f"Объекты расширения {project_config.extension_label()}: "
                             + "; ".join(ntz) + ".")
            if frs:
                parts.append("Связанные ФР: " + ", ".join(frs) + ".")
            if it.get("author"):
                parts.append(f"Аналитик: {it['author']}.")
            rec = {
                "doc_id": f"chtz_base:{chtz or topic[:40]}",
                "doc_title": f"ЧТЗ {chtz} {topic}"[:150],
                "subject": topic[:200],
                "text": " ".join(parts),
                "origin": "База ЧТЗ (доработки)",
                "source": "project",
                "chtz": chtz or None,
                "codes": ([chtz] if chtz else []) + frs,
                "fr_codes": frs,
                "objects": objs,
                "ntz_objects": ntz,
                "url": it.get("confluence_url"),
            }
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            n += 1
    return n


def ingest_config_index(chtz_to_fr: dict[str, list[str]]) -> int:
    """Объекты из кэша метаданных: нетиповые реквизиты/ТЧ + источник (ЧТЗ и его ФР)."""
    if not CONFIG_INDEX.exists():
        return 0
    data = json.loads(CONFIG_INDEX.read_text(encoding="utf-8"))
    ntz = data.get("ntz_from_report") or {}
    n = 0
    with (OUT / "config_objects.jsonl").open("w", encoding="utf-8") as f:
        for category, objs in ntz.items():
            for name, v in objs.items():
                if not isinstance(v, dict):
                    continue
                attrs = [str(x) for x in (v.get("attrs") or [])]
                types = v.get("attr_types") or {}
                src = v.get("attr_src") or {}
                tabular = v.get("tabular") or {}
                if not (attrs or tabular):
                    continue
                src_codes = sorted({str(c).upper() for c in src.values() if c})
                fr_codes = sorted({fr for c in src_codes for fr in chtz_to_fr.get(c, [])})
                parts = [f"Объект {category}.{name} — доработан в проекте "
                         f"{project_config.project_name()}."]
                if attrs:
                    named = []
                    for a in attrs:
                        t = types.get(a)
                        s = src.get(a)
                        named.append(a + (f" [{t}]" if t else "") + (f" (ЧТЗ {s})" if s else ""))
                    parts.append("Нетиповые реквизиты: " + "; ".join(named) + ".")
                if isinstance(tabular, dict) and tabular:
                    parts.append("Изменённые табличные части: " + ", ".join(list(tabular)[:12]) + ".")
                if src_codes:
                    parts.append("Источник: ЧТЗ " + ", ".join(src_codes)
                                 + (f" (ФР {', '.join(fr_codes)})" if fr_codes else "") + ".")
                rec = {
                    "doc_id": f"config:{category}.{name}",
                    "doc_title": f"{category}.{name} (доработка)"[:150],
                    "text": " ".join(parts),
                    "origin": "Кэш метаданных (доработки)",
                    "source": "project",
                    "object": f"{category}.{name}",
                    "chtz": src_codes[0] if src_codes else None,
                    "codes": src_codes + fr_codes,
                    "fr_codes": fr_codes,
                }
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                n += 1
    return n


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="ingest_project_dor")
    ap.parse_args(argv)
    OUT.mkdir(parents=True, exist_ok=True)
    items, chtz_to_fr = load_chtz_base()
    a = ingest_chtz_base(items)
    b = ingest_config_index(chtz_to_fr)
    print(f"chtz_base: {a} записей; объекты из кэша метаданных: {b} -> {OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
