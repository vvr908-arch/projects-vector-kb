"""Ингест Excel: фрагменты по листам, строкам и колонкам документов.

Пишет JSONL: kb/data/raw/xlsx/<книга>.jsonl
Запуск: python -m kb.ingest_xlsx [--only ПОДСТРОКА] [--max-rows N] [--value-chars N]

Параметры под особые источники:
  --codes-from-columns  фрагменты реестров размечаются кодами ФР/ФТ из одноимённых
                        колонок, а нарезка идёт по записи (одна строка = фрагмент).
                        Коды из таких книг — ИСТОРИЧЕСКИЕ: справочники ФР/ФТ они не
                        переписывают, в выдаче источник помечается через --origin.
  --value-chars N       предел длины значения ячейки (по умолчанию 120 символов;
                        для реестров требований нужно больше, иначе теряется суть).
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

BASE = config.BASE
OUT = config.RAW_DIR / "xlsx"
SKIP_DIRS = {".git", ".hermes", "kb", "node_modules", "__pycache__", ".venv", "venv",
             "backup", "_backup", "архив"}
SKIP_NAME = re.compile(r"^~\$|_temp_|_test_|^~", re.I)
# Книги, которые ведёт отдельный ингест (иначе в индексе две версии одного файла:
# обрезанная по 100 строк / 120 символов и полная из своего корпуса).
EXCLUDE_NAMES = {str(x).strip().lower()
                 for x in (project_config.get("sources.files.xlsx_exclude") or [])}
MAX_CHARS = 1800      # предел размера одного фрагмента
MAX_ROWS = 100        # строк на лист: достаточно, чтобы описать структуру
LINKS_FILE = config.KB_DIR / "xlsx_links.json"


def load_links() -> dict[str, list[str]]:
    """Связи «файл → коды ЧТЗ» (строятся модулем kb.link_xlsx)."""
    if not LINKS_FILE.exists():
        return {}
    try:
        return json.loads(LINKS_FILE.read_text(encoding="utf-8"))
    except ValueError:
        return {}


_LINKS_CACHE: dict[str, list[str]] | None = None


def linked_codes(rel_path: str) -> set[str]:
    global _LINKS_CACHE
    if _LINKS_CACHE is None:
        _LINKS_CACHE = load_links()
    return {c.upper() for c in _LINKS_CACHE.get(rel_path, [])}


_CHTZ_CODES: set[str] | None = None


def chtz_codes() -> set[str]:
    """Коды, которые являются ЧТЗ (а не ФР): нужны, чтобы приложение связалось с ЧТЗ."""
    global _CHTZ_CODES
    if _CHTZ_CODES is None:
        _CHTZ_CODES = set()
        path = BASE / "scripts/chtz_chunks.json"
        if path.exists():
            for chunk in json.loads(path.read_text(encoding="utf-8")):
                meta = chunk.get("meta") or {}
                if meta.get("chtz"):
                    _CHTZ_CODES.add(str(meta["chtz"]).upper())
    return _CHTZ_CODES


_FR_TO_CHTZ: dict[str, str] | None = None


def fr_to_chtz() -> dict[str, str]:
    """Карта «код ФР → код ЧТЗ»: по ней Excel-приложение наследует ЧТЗ."""
    global _FR_TO_CHTZ
    if _FR_TO_CHTZ is None:
        _FR_TO_CHTZ = {}
        path = BASE / "scripts/chtz_chunks.json"
        if path.exists():
            for chunk in json.loads(path.read_text(encoding="utf-8")):
                meta = chunk.get("meta") or {}
                chtz = str(meta.get("chtz") or "").upper()
                if not chtz:
                    continue
                for fr in meta.get("fr") or []:
                    _FR_TO_CHTZ.setdefault(str(fr).upper(), chtz)
    return _FR_TO_CHTZ


CAMEL_RE = re.compile(r"(?<=[а-яёa-z0-9])(?=[А-ЯЁA-Z])")


def clean(value, limit: int = 120) -> str:
    if value is None:
        return ""
    text = " ".join(str(value).split())
    text = CAMEL_RE.sub(" ", text)      # ДатаПлатежа -> Дата Платежа
    if text.lower() == "none":
        return ""
    return text[:limit]


def sheet_header(rows: list[list]) -> tuple[int, list[str]]:
    """Шапка — самая широкая строка среди первых: в выгрузках это строка заголовков.

    Возвращается список по позициям колонок (пустая строка для пустой ячейки),
    чтобы значения не смещались.
    """
    best_i, best_row, best_n = 0, [], 0
    for i, row in enumerate(rows[:25]):
        cells = [clean(c) for c in row]
        if len([c for c in cells if c]) > best_n:
            best_i, best_row, best_n = i, cells, len([c for c in cells if c])
    return (best_i, best_row) if best_n >= 2 else (0, [])


def _code_columns(header: list[str]) -> tuple[list[int], list[int]]:
    """Колонки с кодами ФР и ФТ: у реестров это разметка каждой строки."""
    fr_cols, ft_cols = [], []
    for j, name in enumerate(header):
        up = (name or "").upper()
        if "КОД" not in up:
            continue
        if "ФР" in up:
            fr_cols.append(j)
        elif "ФТ" in up:
            ft_cols.append(j)
    return fr_cols, ft_cols


def _codes_from_value(value) -> set[str]:
    """Коды из ячейки: обычные (ПРД05) и коды обследования вида ПФО_ПРВ_48 -> ПРВ48."""
    raw = str(value or "")
    out = set(metadata.codes_in_text(raw))
    for m in re.finditer(r"ПФО[\s_\-]*([А-ЯЁ]{2,4})[\s_\-]*(\d{1,3})", raw.upper()):
        out.add(m.group(1) + m.group(2))
    return out


def file_fragments(path: Path, max_rows: int = MAX_ROWS, value_chars: int = 120,
                   codes_from_columns: bool = False,
                   origin_label: str | None = None) -> list[dict]:
    rel = path.relative_to(BASE).as_posix()
    doc_base = path.stem
    codes = metadata.codes_in_text(f"{doc_base} {rel}")
    try:
        mtime = datetime.fromtimestamp(path.stat().st_mtime)
    except OSError:
        mtime = None
    try:
        wb = load_workbook(path, read_only=True, data_only=True)
    except Exception:
        return []

    out: list[dict] = []
    try:
        for sheet in wb.worksheets:
            rows = []
            for r in sheet.iter_rows(values_only=True):
                rows.append(list(r))
                if len(rows) > max_rows + 20:
                    break
            if len(rows) < 2:
                continue
            head_idx, header = sheet_header(rows)
            body = rows[head_idx + 1: head_idx + 1 + max_rows]
            if not header:
                continue
            # коды ФР/ЧТЗ могут быть в первых строках выгрузки, а не в имени файла
            head_text = " ".join(clean(c) for row in rows[:head_idx + 1] for c in row)
            head_text = re.sub(r"[_\-]+", " ", head_text)
            sheet_codes = sorted(set(codes) | set(metadata.codes_in_text(head_text))
                                 | linked_codes(rel))
            chtz_code = next((c for c in sheet_codes if c in chtz_codes()), None)
            if not chtz_code:
                # приложение к ЧТЗ: ФР из имени/шапки переводим в код ЧТЗ
                for code in sheet_codes:
                    if code in fr_to_chtz():
                        chtz_code = fr_to_chtz()[code]
                        break
            fr_cols, ft_cols = _code_columns(header) if codes_from_columns else ([], [])
            # реестры (есть колонка «Код ФР»/«Код ФТ») режем по записи: фрагмент = одна
            # строка реестра, поэтому коды строки — её собственные, а не соседей по блоку
            records = bool(codes_from_columns and (fr_cols or ft_cols))
            # длинные значения нужны реестрам требований; у остальных листов держим
            # прежний компактный вид, иначе КНСИ-выгрузки раздувают индекс
            line_chars = value_chars if records else min(value_chars, 120)
            # порядок колонок внутри записи реестра: значимое — в начало текста,
            # иначе эмбеддинг «размывается» служебными полями (Раздел учета, Этап, ...)
            PRIORITY_KEYS = ("наименование", "краткое название", "концепция",
                             "первоначальное описание", "объект системы", "объект")
            blocks: list[tuple[list[str], set[str], str]] = []
            current: list[str] = []
            size = 0
            cur_codes: set[str] = set()
            for row in body:
                pairs: list[str] = []
                items: list[tuple[int, int, str, str]] = []   # (rank, j, name, value)
                title_hint = ""
                for j, cell in enumerate(row):
                    value = clean(cell, line_chars)
                    if not value:
                        continue
                    name = header[j] if j < len(header) else f"колонка {j + 1}"
                    pairs.append(f"{name}: {value}")
                    low = name.lower()
                    rank = next((k for k, key in enumerate(PRIORITY_KEYS) if key in low), 99)
                    items.append((rank, j, name, value))
                    if rank <= 1 and not title_hint:
                        title_hint = value
                if not pairs:
                    continue
                if all(str(v).startswith("<") for _, _, _, v in items):
                    continue        # строка-описание формата реестра, не запись
                line = " | ".join(pairs)
                row_codes: set[str] = set()
                if records:
                    for j in fr_cols + ft_cols:
                        if j < len(row):
                            row_codes |= _codes_from_value(row[j])
                    if not row_codes and len(line) < 100:
                        continue        # строка-разделитель без кода и содержания
                    if not title_hint:
                        title_hint = next((it[3] for it in sorted(items) if it[0] < 99), "")
                    # приоритетные колонки первыми, остальные — в исходном порядке
                    ordered = sorted(items, key=lambda t: (t[0], t[1]))
                    rec_line = " | ".join(f"{n}: {v}" for _, _, n, v in ordered)
                    blocks.append(([rec_line], row_codes, title_hint))
                    continue
                if current and size + len(line) > MAX_CHARS:
                    blocks.append((current, cur_codes, ""))
                    current, size, cur_codes = [], 0, set()
                current.append(line)
                size += len(line)
                cur_codes |= row_codes
            if current:
                blocks.append((current, cur_codes, ""))
            if not blocks:
                continue
            doc_id = "xlsx:" + hashlib.md5(f"{rel}:{sheet.title}".encode()).hexdigest()[:12]
            for gi, (lines, blk_codes, blk_title) in enumerate(blocks):
                if codes_from_columns:
                    fr_list, ft_list = metadata.classify(sorted(blk_codes))
                    if blk_codes and not (fr_list or ft_list):
                        fr_list = sorted(blk_codes)   # коды вне справочников не теряем
                    frag_fr, frag_ft = ",".join(fr_list), ",".join(ft_list)
                else:
                    frag_fr, frag_ft = ",".join(sheet_codes), ""
                if records and blk_title:
                    # запись реестра: наименование и код в заголовке, шапка колонок — только в meta
                    key = (frag_fr.split(",")[0] or frag_ft.split(",")[0] or "").strip()
                    label = f"{key} — {blk_title}"[:120] if key else blk_title[:120]
                    text = (f"{sheet.title}: {label}. " + " \n".join(lines))
                    doc_title = f"{doc_base} / {sheet.title} / {label}"
                else:
                    text = (f"Лист «{sheet.title}» файла «{doc_base}». "
                            f"Колонки: {', '.join(h for h in header[:40] if h)}. Строки: "
                            + " \n".join(lines))
                    doc_title = f"{doc_base} / {sheet.title}"
                out.append({
                    "doc_id": doc_id,
                    "doc_title": doc_title[:180],
                    "text": text,
                    "chunk_no": gi,
                    "fr_codes": frag_fr,
                    "ft_codes": frag_ft,
                    "chtz": chtz_code,
                    "date_from": mtime.isoformat() if mtime else None,
                    "file": rel,
                    "sheet": sheet.title,
                    "header": header[:40],
                    "origin": origin_label,
                    "codes_historical": bool(codes_from_columns),
                })
    finally:
        wb.close()
    return out


def iter_books(limit: int = 0, only: str = ""):
    """Книги для ингеста: каталоги из профиля (sources.xlsx.paths) либо весь KB_HOME."""
    conf = project_config.source("xlsx")
    roots: list[Path] = []
    for item in (conf.get("paths") or []):
        path = Path(str(item)).expanduser()
        if not path.is_absolute():
            path = BASE / path
        if path.is_dir():
            roots.append(path)
        elif path.is_file() and path.suffix.lower() == ".xlsx":
            roots.append(path)
    if not roots:
        roots = [BASE]
    exclude = {str(x).strip().lower() for x in (conf.get("exclude") or [])} | EXCLUDE_NAMES
    count = 0
    seen: set[Path] = set()
    for root in roots:
        candidates = [root] if root.is_file() else sorted(root.rglob("*.xlsx"))
        for path in candidates:
            if path in seen:
                continue
            seen.add(path)
            if root.is_dir():
                rel_parts = path.relative_to(root).parts[:-1]
                if any(part.lower() in SKIP_DIRS for part in rel_parts):
                    continue
            if SKIP_NAME.search(path.name):
                continue
            if path.name.lower() in exclude:
                continue
            if only and only.lower() not in path.name.lower():
                continue
            yield path
            count += 1
            if limit and count >= limit:
                return


def _master_hint() -> str:
    """Признак «мастер-файла» в имени книги: sources.xlsx.master_hint профиля."""
    conf = project_config.source("xlsx")
    hint = str(conf.get("master_hint") or "").strip()
    if hint:
        return hint.lower()
    master = project_config.path_of("sources.files.master_file")
    return Path(master).stem.lower() if master else ""


def master_defaults(path: Path) -> dict:
    """Мастер-файл проекта: реестры требований и исторические коды из колонок.

    Параметры заданы кодом, а не флагами CLI: иначе ночной прогон (без аргументов)
    перепишет книгу обрезанными фрагментами без кодов ФР/ФТ.
    """
    hint = _master_hint()
    if hint and hint in path.name.lower():
        return {"max_rows": int(project_config.get("sources.xlsx.master_max_rows") or 700),
                "value_chars": int(project_config.get("sources.xlsx.master_value_chars") or 700),
                "codes_from_columns": True,
                "origin_label": str(project_config.get("sources.xlsx.master_origin")
                                    or "Excel (мастер-файл, история)")}
    return {}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="ingest_xlsx")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--only", default="", help="только книги, в имени которых есть подстрока")
    ap.add_argument("--max-rows", type=int, default=MAX_ROWS)
    ap.add_argument("--value-chars", type=int, default=120,
                    help="предел длины значения ячейки во фрагменте")
    ap.add_argument("--codes-from-columns", action="store_true",
                    help="пометить фрагменты кодами ФР/ФТ из колонок «Код ФР»/«Код ФТ»")
    ap.add_argument("--origin", default=None,
                    help="подпись источника в выдаче, напр. «Excel (мастер-файл, история)»")
    args = ap.parse_args(argv)

    OUT.mkdir(parents=True, exist_ok=True)
    books = frags = chars = 0
    for path in iter_books(args.limit, args.only):
        md = master_defaults(path)
        rows = file_fragments(path,
                              md.get("max_rows", args.max_rows),
                              md.get("value_chars", args.value_chars),
                              md.get("codes_from_columns", args.codes_from_columns),
                              md.get("origin_label", args.origin))
        if not rows:
            continue
        target = OUT / (path.stem[:80].replace("/", "_") + ".jsonl")
        with target.open("w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        books += 1
        frags += len(rows)
        chars += sum(len(r["text"]) for r in rows)
        print(f"{path.relative_to(BASE).as_posix()[:70]}: {len(rows)} фрагментов")
    print(f"\nкниг: {books}, фрагментов: {frags}, символов: {chars:,} -> {OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
