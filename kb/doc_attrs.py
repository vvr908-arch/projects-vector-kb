# -*- coding: utf-8 -*-
"""Атрибуты документа по коду ФР/ЧТЗ — там, где ответ не «о чём», а «где именно».

Вопросы вида «в каком разделе интерфейса находится отчёт СЕБ07» плохо решаются
векторным поиском: значение лежит в строке «Расположение: …», а в вопросе другие слова
(«раздел интерфейса», «находится»). Поэтому атрибуты достаём детерминированно из
структурно разобранного txt-документа ЧТЗ: Наименование, Расположение, Отборы, Тип и т.п.
"""
from __future__ import annotations

import ast
import json
import re
from pathlib import Path

from . import project_config
from .struct_chunk import chunk_document

BASE = project_config.home()
CHTZ_BASE = project_config.path_of("1c.chtz_base") or (BASE / "chtz_base.json")
TXT_DIR = project_config.path_of("sources.files.chtz_txt") or (BASE / "ЧТЗ_txt")

WANT_KEYS = ("наименование", "расположение", "отборы", "отбор", "тип", "вид", "период",
             "макет", "форма", "команда", "раздел", "подсистема", "путь")
ATTR_RE = re.compile(r"^(?P<key>[А-ЯЁA-Z][А-ЯЁа-яёA-Za-z ]{2,28}):\s*(?P<val>.+)$")

_cache: dict[str, object] = {}


def _docs() -> list[dict]:
    if "docs" not in _cache:
        raw = json.loads(CHTZ_BASE.read_text(encoding="utf-8-sig"))
        items = list(raw.values()) if isinstance(raw, dict) else list(raw)
        _cache["docs"] = items
    return _cache["docs"]  # type: ignore[return-value]


def _as_list(v) -> list[str]:
    """Поле может быть списком или его строковым представлением («['СЕБ07']»)."""
    if v is None:
        return []
    if isinstance(v, (list, tuple)):
        return [str(x) for x in v]
    s = str(v).strip()
    if s.startswith("[") and s.endswith("]"):
        try:
            val = ast.literal_eval(s)
            if isinstance(val, (list, tuple)):
                return [str(x) for x in val]
        except Exception:
            pass
        return [x.strip().strip("'\"") for x in s.strip("[]").split(",") if x.strip()]
    return [s]


def _chtz_codes(code: str) -> set[str]:
    code = (code or "").strip().upper()
    out = {code} if code else set()
    for it in _docs():
        chtz = (it.get("chtz") or "").strip().upper()
        frs = {x.strip().upper() for x in _as_list(it.get("fr_codes"))}
        if code and (code == chtz or code in frs):
            if chtz:
                out.add(chtz)
    return out


def attrs_for_code(code: str) -> list[dict]:
    """Все атрибуты документов, относящихся к коду (ФР или ЧТЗ)."""
    codes = _chtz_codes(code)
    out: list[dict] = []
    for it in _docs():
        chtz = (it.get("chtz") or "").strip().upper()
        if chtz not in codes:
            continue
        fname = (it.get("file") or "").strip()
        if not fname:
            continue
        # разбираем docx (а не txt): только там видны стили заголовков, шапки таблиц
        # и правки в w:ins — в плоском txt они теряются
        docx_path = BASE / "ЧТЗ_docx" / fname
        if docx_path.exists():
            try:
                from .docx_struct import parse_docx
                blocks = parse_docx(docx_path)
                chunks = []
                for b in blocks:
                    if b["kind"] == "heading":
                        continue
                    section = b.get("section") or ""
                    if b["kind"] == "table":
                        for r in b.get("rows") or []:
                            if len(r) >= 2:
                                chunks.append({"kind": "table", "section": section,
                                               "text": f"{r[0]}: {r[1]}"})
                        continue
                    chunks.append({"kind": b["kind"], "section": section,
                                   "text": b.get("text") or ""})
            except Exception:
                chunks = []
        else:
            txt = Path(str(it.get("txt_path") or "")).expanduser()
            if not str(txt) or not txt.exists():
                txt = TXT_DIR / (Path(fname).stem + ".txt")
            if not txt.exists():
                continue
            doc = txt.read_text(encoding="utf-8", errors="replace")
            chunks = chunk_document(doc, target_chars=800, hard_max=1400)
        found: dict[str, dict] = {}
        for c in chunks:
            # атрибуты ищем в любых блоках: в docx это обычный текст и строки таблиц,
            # отдельных «attr-чанков» там нет
            if c["kind"] in ("heading", "caption"):
                continue
            # атрибут может стоять в середине строки: «<Название>. Расположение: …»
            m = None
            for part in re.split(r"(?<=[.;])\s+", c["text"].replace("\n", " ")):
                cand = ATTR_RE.match(part.strip())
                if cand and any(cand.group("key").strip().lower().startswith(w)
                                for w in WANT_KEYS):
                    m = cand
                    break
            if not m:
                continue
            key = m.group("key").strip()
            low = key.lower()
            if key.lower() in found:      # первое вхождение — обычно самое полное
                continue
            found[key.lower()] = {
                "chtz": chtz,
                "topic": (it.get("topic") or "").strip(),
                "fr": [str(x) for x in (it.get("fr_codes") or [])]
                      if not isinstance(it.get("fr_codes"), str) else [it.get("fr_codes")],
                "section": c.get("section") or "",
                "key": key,
                "value": m.group("val").strip().rstrip("."),
                "file": fname,
                "url": it.get("confluence_url"),
            }
        out.extend(found.values())
    return out


def format_attrs(code: str, attrs: list[dict]) -> str:
    """Текст для TUI/бота: атрибуты сгруппированы по документу."""
    if not attrs:
        return f"По коду {code} атрибуты документа (наименование, расположение) не найдены."
    lines = [f"Документ по коду {code}:"]
    by_doc: dict[tuple, list[dict]] = {}
    for a in attrs:
        by_doc.setdefault((a["chtz"], a["topic"]), []).append(a)
    for (chtz, topic), items in by_doc.items():
        lines.append("")
        lines.append(f"ЧТЗ {chtz} — {topic[:100]}" if chtz else f"{topic[:100]}")
        order = [k for k in WANT_KEYS]
        items.sort(key=lambda a: next((i for i, k in enumerate(order)
                                       if a["key"].lower().startswith(k)), 99))
        for a in items:
            sec = f"  (раздел «{a['section']}»)" if a["section"] else ""
            lines.append(f"  • {a['key']}: {a['value']}{sec}")
    return "\n".join(lines)


if __name__ == "__main__":
    import sys
    code = sys.argv[1] if len(sys.argv) > 1 else "СЕБ07"
    print(format_attrs(code, attrs_for_code(code)))
