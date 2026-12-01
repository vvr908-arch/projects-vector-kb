# -*- coding: utf-8 -*-
"""Ингест ПМИ (сквозной пример): одна строка листа = один фрагмент.

Формат фрагмента — «Заголовок колонки: значение» построчно: вопрос «что делает кладовщик
на шаге СКЛ.01.05» должен находить строку целиком, а не кусок без подписи поля.
Значения НЕ обрезаются: строка ПМИ несёт смысл (описание действий, вопросы/ответы заказчика).

Пишет JSONL: kb/data/raw/pmi/pmi.jsonl
Запуск: python -m kb.ingest_pmi [--file ПУТЬ] [--max-chars N]

Дальше: python -m kb.make_episodes && python -m kb.build (или ночной прогон).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
from datetime import datetime
from pathlib import Path

from openpyxl import load_workbook

from . import config, metadata, project_config
from .ingest_xlsx import chtz_codes, clean

BASE = config.BASE
DEFAULT_FILE = (project_config.path_of("sources.files.pmi_xlsx")
                or (BASE / "ПМИ.xlsx"))
OUT = config.RAW_DIR / "pmi"
MAX_CHARS = 4000          # страховка от мега-ячеек; реальные строки v4 — до 3000 символов

# Колонки-ключи по листам: из них собирается подпись фрагмента (что это за строка).
SHEET_KEYS = {
    "Сквозной пример": ("Операция (действие)", "Название этапа"),
    "Реестр замечаний": ("Строка ПМИ (шаг)", "Вопрос"),
    "Новые ответы": ("Строка ПМИ (шаг)", "Вопрос"),
}
EMPTY_MARKS = {"", "—", "-", "–", "нет", "None"}
# Лист-легенда: колонки без шапки, поэтому заголовки заданы по позициям.
LEGEND_SHEETS = {"Порядок использования": ("Номер", "Правило / колонка", "Описание")}


def norm(value, limit: int = MAX_CHARS) -> str:
    """Значение ячейки → строка без переводов строк (многострочные ячейки схлопываем)."""
    text = clean(value, limit)
    return re.sub(r"\s+", " ", text).strip()


def header_row(rows: list[list]) -> int:
    """Строка заголовков: самая широкая среди первых 20 строк листа."""
    best_i, best_n = 0, 0
    for i, row in enumerate(rows[:20]):
        n = len([c for c in row if str(c or "").strip()])
        if n > best_n:
            best_i, best_n = i, n
    return best_i


def codes_from_chtz(value: str) -> tuple[str, str, str | None]:
    """Коды фрагмента — только из колонки «ЧТЗ»: её заполняет человек.

    По тексту коды НЕ извлекаются: в ПМИ коды шагов выглядят так же (СКЛ.01.05, ПРД.01.03),
    и codes_in_text превращает шаг в «ФР СКЛ01 / ПРД01» — разметка становится ложной.
    """
    codes = metadata.codes_in_text(value)
    if not codes:
        return "", "", None
    fr, ft = metadata.classify(codes)
    if not (fr or ft):                # коды вне справочников не теряем
        fr = codes
    chtz = next((c for c in codes if c in chtz_codes()), None)
    return ",".join(fr), ",".join(ft), chtz


def row_lines(header: list[str], row, keys: tuple[str, ...]) -> tuple[str, list[str], dict]:
    """(подпись строки, строки «Колонка: значение», значения колонок-ключей)."""
    lines: list[str] = []
    key_values: dict[str, str] = {}
    for j, cell in enumerate(row):
        value = norm(cell)
        if not value:
            continue
        name = header[j] if j < len(header) and header[j] else f"колонка {j + 1}"
        lines.append(f"{name}: {value}")
        key_values[name] = value
    label_parts = [key_values[k] for k in keys
                   if key_values.get(k) and key_values[k].strip() not in EMPTY_MARKS]
    return " — ".join(label_parts), lines, key_values


def file_fragments(path: Path, max_chars: int = MAX_CHARS) -> list[dict]:
    rel = path.relative_to(BASE).as_posix()
    doc_base = path.stem
    try:
        mtime = datetime.fromtimestamp(path.stat().st_mtime).isoformat()
    except OSError:
        mtime = None
    try:
        wb = load_workbook(path, read_only=True, data_only=True)
    except Exception:
        return []

    out: list[dict] = []
    try:
        for sheet in wb.worksheets:
            rows = [list(r) for r in sheet.iter_rows(values_only=True)]
            if len(rows) < 2:
                continue
            legend = sheet.title in LEGEND_SHEETS
            if legend:
                header = list(LEGEND_SHEETS[sheet.title])
                body = rows
                keys = ("Правило / колонка",)
            else:
                hi = header_row(rows)
                header = [norm(c) for c in rows[hi]]
                body = rows[hi + 1:]
                keys = SHEET_KEYS.get(sheet.title, ())
            doc_id = "pmi:" + hashlib.md5(f"{rel}:{sheet.title}".encode()).hexdigest()[:12]
            count = 0
            for r_i, row in enumerate(body, start=1):
                label, lines, values = row_lines(header, row, keys)
                if not lines:
                    continue
                text = "\n".join(lines)
                if len(text) < 60:
                    continue          # пустая/служебная строка без содержания
                if len(text) > max_chars:
                    text = text[:max_chars].rsplit(" ", 1)[0] + " …"
                step = values.get("№", "")
                step_code = values.get("Номер шага БП", "")
                if step_code.strip() in ("—", "-", ""):
                    step_code = ""
                sheet_label = f"{sheet.title}, шаг №{step}" if step else sheet.title
                if step_code:
                    sheet_label += f" ({step_code})"
                # Заголовок документа — файл и лист, без номера строки: иначе у каждой
                # строки «Реестра замечаний» свой title, и дерево показывало 574
                # «документа» по одному фрагменту вместо одного ПМИ.
                title = f"{doc_base} / {sheet.title}"
                section = sheet_label + (f" — {label}" if label else "")
                head = f"ПМИ {project_config.project_name()}, {sheet_label}."
                if label:
                    head += f" {label}."
                text = f"{head}\n{text}"
                fr_codes, ft_codes, chtz = codes_from_chtz(values.get("ЧТЗ", ""))
                if not (fr_codes or ft_codes or chtz):
                    # у листа «Реестр замечаний» колонки ЧТЗ нет вовсе: коды стоят в
                    # тексте замечания («№203 (ПМИ) — СКЛ.13.1/13.2/13.3»), и раньше
                    # они терялись — фрагмент попадал в базу без единого кода
                    found = metadata.codes_in_text(text)
                    if found:
                        fr_codes = ",".join(found)
                out.append({
                    "doc_id": doc_id,
                    "doc_title": title[:180],
                    "section": section[:300],
                    "text": text,
                    # chunk_no — номер строки листа, а не «№ шага»: в ПМИ у одного номера
                    # бывают подшаги (140 → СКЛ.01.05 и СКЛ.01.05.1), и dedup терял второй
                    "chunk_no": r_i,
                    "fr_codes": fr_codes,
                    "ft_codes": ft_codes,
                    "chtz": chtz,
                    "date_from": mtime,
                    "file": rel,
                    "sheet": sheet.title,
                    "step": step or None,
                    "step_code": step_code or None,
                    "bp": values.get("БП") or None,
                    "origin": "ПМИ (сквозной пример)",
                    "source": "pmi",
                })
                count += 1
            if count:
                print(f"  {sheet.title}: {count} фрагментов")
    finally:
        wb.close()
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="ingest_pmi")
    ap.add_argument("--file", default=str(DEFAULT_FILE), help="книга ПМИ")
    ap.add_argument("--max-chars", type=int, default=MAX_CHARS)
    args = ap.parse_args(argv)

    path = Path(args.file)
    if not path.exists():
        print(f"нет файла: {path}")
        return 2
    rows = file_fragments(path, args.max_chars)
    if not rows:
        print("фрагментов нет — проверить структуру книги")
        return 1
    OUT.mkdir(parents=True, exist_ok=True)
    target = OUT / "pmi.jsonl"
    with target.open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    chars = sum(len(r["text"]) for r in rows)
    sheets = sorted({r["sheet"] for r in rows})
    with_fr = sum(1 for r in rows if r["fr_codes"])
    print(f"\n{path.name}: {len(rows)} фрагментов, {chars:,} символов, листы: {sheets}")
    print(f"с кодом ФР: {with_fr}, с ЧТЗ: {sum(1 for r in rows if r['chtz'])} -> {target}")
    print("дальше: python -m kb.make_episodes && python -m kb.build")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
