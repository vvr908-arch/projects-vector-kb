"""Связывает XLSX-файлы с ЧТЗ, к которым они относятся как приложения.

Правила наследования кода (по убыванию надёжности):
  1. код в имени файла;
  2. имя файла упоминается в тексте ЧТЗ (значит это приложение к нему);
  3. файл лежит в каталоге с единственным ЧТЗ;
  4. код в первых строках листа — обрабатывается при ингесте отдельно.

Результат: kb/data/xlsx_links.json вида {"путь/файл.xlsx": ["ПРД165", ...]}
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
OUT = BASE / "kb" / "data" / "xlsx_links.json"
CODE_RE = re.compile(r"\b([А-ЯЁ]{2,4})\s?(\d{2,3})\b")
SKIP_PARTS = ("\\.git", "\\kb\\data", "\\node_modules", "\\__pycache__")


def norm(text: str) -> str:
    return re.sub(r"[_\-]+", " ", (text or "").upper())


def known_codes() -> set[str]:
    codes: set[str] = set()
    raw = BASE / "scripts/chtz_chunks.json"
    if raw.exists():
        for chunk in json.loads(raw.read_text(encoding="utf-8")):
            code = (chunk.get("meta") or {}).get("chtz")
            if code:
                codes.add(str(code).upper())
    fr = BASE / "modeling_reports/_svodny_fr.json"
    if fr.exists():
        for item in json.loads(fr.read_text(encoding="utf-8")):
            code = item.get("fr") or item.get("code")
            if code:
                codes.add(str(code).upper())
    return codes


def extract(text: str) -> set[str]:
    """Коды вида ПРД165 / КАВ14 / ЗКП37 — без сверки со справочником: он покрывает не всё."""
    found = set()
    for m in CODE_RE.finditer(norm(text)):
        found.add(m.group(1) + m.group(2))
    return found


def walk(base: Path) -> tuple[list[Path], list[Path]]:
    docx, xlsx = [], []
    for root, _dirs, files in os.walk(base):
        if any(part in root for part in SKIP_PARTS):
            continue
        for name in files:
            if name.startswith("~$"):
                continue
            path = Path(root) / name
            low = name.lower()
            if low.endswith(".docx"):
                docx.append(path)
            elif low.endswith(".xlsx"):
                xlsx.append(path)
    return docx, xlsx


def main() -> int:
    sys.path.insert(0, str(BASE))
    from kb import store

    supported = known_codes()
    docx, xlsx = walk(BASE)

    dir_codes: dict[str, set[str]] = {}
    for path in docx:
        codes = extract(path.stem)
        if codes:
            dir_codes.setdefault(str(path.parent), set()).update(codes)

    con = store.connect()
    try:
        rows = con.execute(
            "SELECT chtz, fr_codes, text FROM chunks WHERE source='chtz'").fetchall()
    finally:
        con.close()

    links: dict[str, list[str]] = {}
    stats = {"name": 0, "mention": 0}
    for path in xlsx:
        rel = path.relative_to(BASE).as_posix()
        codes = extract(path.stem)
        source = "name" if codes else None
        if not codes:
            needle = path.stem.lower().replace("_", " ")[:25]
            if needle:
                for r in rows:
                    if needle in (r["text"] or "").lower().replace("_", " "):
                        if r["chtz"]:
                            codes.add(str(r["chtz"]).upper())
                        for code in (r["fr_codes"] or "").split(","):
                            code = code.strip().upper()
                            if code in supported:
                                codes.add(code)
            if codes:
                source = "mention"
        if codes:
            links[rel] = sorted(codes)
            stats[source] += 1

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(links, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"книг Excel: {len(xlsx)}, связано с ЧТЗ: {len(links)} "
          f"(по имени {stats['name']}, по упоминанию {stats['mention']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
