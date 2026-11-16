# -*- coding: utf-8 -*-
"""Полный список объектов по коду ФР/ЧТЗ — без усечения под топ-N фрагментов.

Зачем: LLM получает 6 фрагментов поиска, и на вопрос «какие объекты затрагивает ФР X»
отвечает по тому, что попало в топ — список выходит неполным. Здесь объекты собираются
напрямую из источников:
  • `chtz_base.json` — перечень доработанных объектов и объектов расширения по ЧТЗ;
  • `config_index/config_index.json` — кэш метаданных: нетиповые реквизиты с типами и ТЧ.
Код ФР и код ЧТЗ различаются: «ЧТЗ МВА06 СКЛ03» = ЧТЗ МВА06 покрывает ФР СКЛ03.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from . import project_config

BASE = project_config.home()
CHTZ_BASE = project_config.path_of("1c.chtz_base") or (BASE / "chtz_base.json")
CONFIG_INDEX = (project_config.path_of("1c.config_index")
                or (BASE / "config_index" / "config_index.json"))

_cache: dict[str, object] = {}


def _chtz_base() -> list[dict]:
    if "base" not in _cache:
        raw = json.loads(CHTZ_BASE.read_text(encoding="utf-8-sig"))
        items = list(raw.values()) if isinstance(raw, dict) else list(raw)
        _cache["base"] = items
    return _cache["base"]  # type: ignore[return-value]


def _config() -> dict:
    if "config" not in _cache:
        _cache["config"] = json.loads(CONFIG_INDEX.read_text(encoding="utf-8"))
    return _cache["config"]  # type: ignore[return-value]


def config_index() -> dict:
    """Кэш состава метаданных конфигурации — общий для `/obj` и `/мета` (грузится один раз)."""
    return _config()


def chtz_for_code(code: str) -> list[str]:
    """Коды ЧТЗ, покрывающие код (ФР или сам ЧТЗ)."""
    code = (code or "").strip().upper()
    out: list[str] = []
    for it in _chtz_base():
        chtz = (it.get("chtz") or "").strip().upper()
        frs = it.get("fr_codes") or []
        if isinstance(frs, str):
            frs = [frs]
        frs = [str(x).strip().upper() for x in frs]
        if code and (code == chtz or code in frs):
            if chtz and chtz not in out:
                out.append(chtz)
    return out


def _split_objects(values) -> list[str]:
    out: list[str] = []
    for v in values or []:
        s = str(v).strip().strip("«»\"'").strip()
        if not s:
            continue
        low = s.lower()
        for pref in ("документ ", "справочник ", "регистр сведений ", "регистр накопления ",
                     "обработка ", "отчет ", "отчёт ", "план видов характеристик ", "перечисление "):
            if low.startswith(pref):
                s = s[len(pref):]
                break
        s = s.strip("«»\"' ")
        if s and s not in out:
            out.append(s)
    return out


def _norm_name(name: str) -> str:
    """Ключ для склейки вариантов написания одного объекта из разных ЧТЗ."""
    s = (name or "").lower().replace("ё", "е")
    s = re.sub(r"[^а-яa-z0-9 ]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    s = s.replace("назначений товаров", "назначения товаров").replace("назначений", "назначения")
    return s


def _dedup_names(names: list[str]) -> list[str]:
    """Убрать дубли-варианты («Корректировка назначений товаров» / «...назначения товаров»)."""
    seen: dict[str, str] = {}
    for n in names:
        key = _norm_name(n)
        if key not in seen or len(n) < len(seen[key]):
            seen[key] = n
    return list(seen.values())


def objects_for_code(code: str, limit: int = 0) -> dict:
    """Полный список объектов по коду: ЧТЗ, доработанные объекты, расширение, реквизиты."""
    code = (code or "").strip().upper()
    chtz_codes = chtz_for_code(code)
    if not chtz_codes and code:
        chtz_codes = [code]

    chtz_rows = []
    objects: list[str] = []
    ntz_objects: list[str] = []
    frs: list[str] = []
    for it in _chtz_base():
        chtz = (it.get("chtz") or "").strip().upper()
        if chtz not in chtz_codes:
            continue
        chtz_frs = it.get("fr_codes") or []
        if isinstance(chtz_frs, str):
            chtz_frs = [chtz_frs]
        frs.extend(str(x).strip().upper() for x in chtz_frs if str(x).strip())
        for o in _split_objects(it.get("objects")):
            if o not in objects:
                objects.append(o)
        for o in _split_objects(it.get("ntz_objects")):
            if o not in ntz_objects:
                ntz_objects.append(o)
        chtz_rows.append({"chtz": chtz, "topic": (it.get("topic") or "").strip(),
                          "url": it.get("confluence_url"),
                          "objects": _dedup_names(_split_objects(it.get("objects"))),
                          "ntz_objects": _split_objects(it.get("ntz_objects"))})

    # объекты из кэша метаданных: у кого источник — одно из этих ЧТЗ
    detailed = []
    for category, objs in (_config().get("ntz_from_report") or {}).items():
        for name, v in objs.items():
            if not isinstance(v, dict):
                continue
            src = {str(c).upper() for c in (v.get("attr_src") or {}).values() if c}
            if not (src & set(chtz_codes)):
                continue
            attrs = []
            types = v.get("attr_types") or {}
            for a in (v.get("attrs") or []):
                t = types.get(a)
                attrs.append(f"{a} [{t}]" if t else str(a))
            detailed.append({"category": category, "name": name, "attrs": attrs,
                             "tabular": list((v.get("tabular") or {}).keys()),
                             "sources": sorted(src)})

    total = len(objects) + len({d["name"] for d in detailed} - set(objects))
    return {
        "code": code,
        "chtz": chtz_codes,
        "fr": sorted(set(frs)),
        "chtz_rows": chtz_rows,
        "objects": (_dedup_names(objects) if not limit else _dedup_names(objects)[:limit]),
        "ntz_objects": ntz_objects if not limit else ntz_objects[:limit],
        "detailed": detailed if not limit else detailed[:limit],
        "total": total,
    }


def format_objects(info: dict, limit: int = 0) -> str:
    """Полный список объектов простым текстом (TUI, CLI, Telegram-карточка)."""
    lines: list[str] = []
    head = f"Объекты по коду {info['code']}"
    if info["chtz"]:
        head += f" (ЧТЗ {', '.join(info['chtz'])}"
        head += f"; ФР {', '.join(info['fr'])}" if info["fr"] else ""
        head += ")"
    lines.append(head)
    if info["chtz_rows"]:
        for row in info["chtz_rows"]:
            lines.append(f"ЧТЗ {row['chtz']}: {row['topic'][:110]}")
    for row in info["chtz_rows"]:
        if row["objects"]:
            lines.append("")
            lines.append(f"Доработанные объекты ({len(row['objects'])}):")
            for i, o in enumerate(row["objects"], 1):
                lines.append(f"  {i}. {o}")
        if row["ntz_objects"]:
            lines.append("")
            lines.append(f"Объекты расширения {project_config.extension_label()} "
                         f"({len(row['ntz_objects'])}):")
            for i, o in enumerate(row["ntz_objects"], 1):
                lines.append(f"  {i}. {o}")
    if info["detailed"]:
        lines.append("")
        lines.append(f"Реквизиты по кэшу метаданных ({len(info['detailed'])} объектов):")
        for d in info["detailed"]:
            attrs = "; ".join(d["attrs"]) if d["attrs"] else "—"
            ts = f"; ТЧ: {', '.join(d['tabular'])}" if d["tabular"] else ""
            lines.append(f"  • {d['category']}.{d['name']}: {attrs}{ts}")
    if not (info["objects"] or info["detailed"]):
        lines.append("объекты не найдены — возможно, код не связан ни с одним ЧТЗ")
    return "\n".join(lines)


if __name__ == "__main__":
    import sys
    print(format_objects(objects_for_code(sys.argv[1] if len(sys.argv) > 1 else "СКЛ03")))
