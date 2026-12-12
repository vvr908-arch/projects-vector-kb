# -*- coding: utf-8 -*-
"""Конвейер источника: файлы → фрагменты → индекс.

Источник — это набор файлов (загруженных через интерфейс и/или найденных в папках
`paths`) плюс параметры нарезки. Ингест проходит шаги:

    scan → parse → chunk → jsonl → embed+insert (add_source) → codes → manifest

Инкрементальность держится на `manifest.json` рядом с файлами источника: там sha1
каждого документа и число фрагментов. Файл, чей sha1 не изменился, не переразбирается
и не эмбеддится заново (эмбеддинг — самая дорогая часть, ~30 текстов/с у провайдера).

Вставку в индекс делает `add_source`: здесь нет второго кода записи chunks/vectors.npy —
две независимые реализации неизбежно разъехались бы в нумерации id и матрице векторов.
Обновлённый документ передаётся в `drop_docs`, и add_source снимает его прежние
фрагменты до вставки новых (иначе изменённые чанки с теми же chunk_no сочлись бы дублями).
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import shutil
import time
from pathlib import Path

from . import add_source, config, source_registry as reg, store, textutil

MANIFEST = "manifest.json"
MAX_XLSX_ROWS = 5000
MAX_XLSX_COLS = 60


# --------------------------------------------------------------------------- утилиты

def _sha1_file(path: Path) -> str:
    h = hashlib.sha1()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 256), b""):
            h.update(block)
    return h.hexdigest()


def _sha1_text(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()


def _safe_stem(text: str) -> str:
    stem = re.sub(r"[^\w\-]+", "_", str(text or ""), flags=re.UNICODE).strip("_")
    return (stem[:60] or "doc")


def _manifest_path(slug: str) -> Path:
    return reg.SOURCES_DIR / slug / MANIFEST


def load_manifest(slug: str) -> dict:
    path = _manifest_path(slug)
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_manifest(slug: str, data: dict) -> None:
    path = _manifest_path(slug)
    path.parent.mkdir(parents=True, exist_ok=True)
    config.write_if_changed(path, json.dumps(data, ensure_ascii=False, indent=1))


def doc_id_for(slug: str, path: Path) -> str:
    """Стабильный идентификатор документа: путь внутри источника, иначе — от KB_HOME."""
    path = Path(path)
    own = reg.source_dir(slug)
    try:
        rel = path.resolve().relative_to(own.resolve())
        return f"sources/{slug}/files/{rel.as_posix()}"
    except (ValueError, OSError):
        pass
    try:
        return path.resolve().relative_to(Path(config.BASE).resolve()).as_posix()
    except (ValueError, OSError):
        return f"external/{_sha1_text(str(path.resolve()))[:10]}-{path.name}"


# --------------------------------------------------------------------------- чтение файлов

def _xlsx_text(path: Path) -> str:
    """Книга Excel → текст: по листу, строки через « | ». Без стилей и формул."""
    try:
        from openpyxl import load_workbook
    except ImportError as exc:                   # noqa: F841
        raise RuntimeError("для .xlsx нужен openpyxl: pip install openpyxl") from None
    book = load_workbook(str(path), read_only=True, data_only=True)
    parts: list[str] = []
    try:
        for sheet in book.worksheets:
            rows: list[str] = []
            for n, row in enumerate(sheet.iter_rows(values_only=True), 1):
                if n > MAX_XLSX_ROWS:
                    rows.append(f"… лист обрезан на {MAX_XLSX_ROWS} строках")
                    break
                cells = [str(c).strip() for c in (row or [])[:MAX_XLSX_COLS]
                         if c is not None and str(c).strip()]
                if cells:
                    rows.append(" | ".join(cells))
            if rows:
                parts.append(f"Лист «{sheet.title}»\n" + "\n".join(rows))
    finally:
        book.close()
    return "\n\n".join(parts)


def _csv_text(path: Path) -> str:
    raw = path.read_text(encoding="utf-8", errors="replace")
    sample = raw[:8192]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=";,\t|")
    except csv.Error:
        dialect = csv.excel
        dialect.delimiter = ";" if sample.count(";") > sample.count(",") else ","
    rows = []
    for i, row in enumerate(csv.reader(io.StringIO(raw), dialect), 1):
        cells = [c.strip() for c in row if c and c.strip()]
        if cells:
            rows.append(" | ".join(cells))
        if i > MAX_XLSX_ROWS:
            break
    return "\n".join(rows)


def _json_text(path: Path) -> str:
    raw = path.read_text(encoding="utf-8", errors="replace")
    try:
        data = json.loads(raw)
    except ValueError:
        return raw
    if isinstance(data, list):
        return "\n\n".join(json.dumps(item, ensure_ascii=False, indent=1)[:20000]
                           for item in data[:2000])
    return json.dumps(data, ensure_ascii=False, indent=1)[:200000]


def _rtf_text(path: Path) -> str:
    raw = path.read_text(encoding="latin-1", errors="replace")
    raw = re.sub(r"\\'([0-9a-fA-F]{2})", lambda m: bytes([int(m.group(1), 16)]).decode("cp1251", "replace"), raw)
    raw = re.sub(r"\\u(-?\d+)\?", lambda m: chr(int(m.group(1)) % 65536), raw)
    raw = re.sub(r"\\par\b", "\n", raw)
    raw = re.sub(r"\\[a-zA-Z]+-?\d*\s?", " ", raw)
    raw = raw.replace("{", "").replace("}", "").replace("\\", "")
    return re.sub(r"[ \t]{2,}", " ", raw)


def text_of(path: Path) -> str:
    """Текст документа. Для docx/pdf/html используется уже проверенный ingest_docs."""
    ext = path.suffix.lower().lstrip(".")
    if ext in ("docx", "pdf", "html", "htm"):
        from . import ingest_docs
        return ingest_docs.text_of(path)
    if ext == "xlsx":
        return _xlsx_text(path)
    if ext == "csv":
        return _csv_text(path)
    if ext == "json":
        return _json_text(path)
    if ext == "rtf":
        return _rtf_text(path)
    return path.read_text(encoding="utf-8", errors="replace")


# --------------------------------------------------------------------------- таблицы построчно
# Режим «построчно»: 1 строка таблицы = 1 фрагмент. Нужен там, где смысловая единица —
# строка, а не абзац: матрицы прав, реестры замечаний, ПМИ, выгрузки номенклатуры.
# Склейка листа в текст размывает такую строку между соседями, и поиск по конкретному
# значению («роль Кладовщик → ПоступлениеТоваров») не находит её.

_NUM_RE = re.compile(r"^[-+]?\d+(?:[.,]\d+)?$")
MAX_TABLE_ROWS = 5000


def _cell(value) -> str:
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value)).strip()


def _looks_like_header(cells: list[str]) -> bool:
    """Шапка — первая строка с двумя и более непустыми ячейками без чисел."""
    filled = [c for c in cells if c]
    if len(filled) < 2:
        return False
    return not any(_NUM_RE.match(c.replace("\u00a0", " ")) for c in filled)


def _table_records(rows: list[list[str]], sheet: str = "") -> list[dict]:
    """Строки листа → записи с шапкой. Пустые строки пропускаются."""
    out: list[dict] = []
    header: list[str] = []
    header_done = False
    for row_no, raw_cells in enumerate(rows, 1):
        cells = [_cell(c) for c in raw_cells]
        while cells and not cells[-1]:
            cells.pop()
        if not any(cells):
            continue
        if not header_done:
            header_done = True
            if _looks_like_header(cells):
                header = cells
                continue
        out.append({"sheet": sheet, "row_no": row_no, "header": header, "cells": cells})
    return out


def xlsx_table_rows(path: Path) -> list[dict]:
    """Книга → строки по листам (шапка колонок + значения)."""
    try:
        from openpyxl import load_workbook
    except ImportError:
        raise RuntimeError("для .xlsx нужен openpyxl: pip install openpyxl") from None
    book = load_workbook(str(path), read_only=True, data_only=True)
    out: list[dict] = []
    try:
        for sheet in book.worksheets:
            rows = []
            for row in sheet.iter_rows(values_only=True, max_row=MAX_TABLE_ROWS + 1):
                rows.append(list((row or [])[:MAX_XLSX_COLS]))
            records = _table_records(rows, sheet.title)
            if len(records) >= MAX_TABLE_ROWS:
                records = records[:MAX_TABLE_ROWS]
            out.extend(records)
    finally:
        book.close()
    return out


def csv_table_rows(path: Path) -> list[dict]:
    """CSV → строки (разделитель определяется по первым строкам)."""
    raw = path.read_text(encoding="utf-8", errors="replace")
    sample = raw[:8192]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=";,\t|")
        reader = csv.reader(io.StringIO(raw), dialect)
    except csv.Error:
        delim = ";" if sample.count(";") > sample.count(",") else ","
        reader = csv.reader(io.StringIO(raw), delimiter=delim)
    rows = []
    for i, row in enumerate(reader, 1):
        if i > MAX_TABLE_ROWS + 1:
            break
        rows.append(list(row))
    return _table_records(rows)


def row_text(record: dict) -> str:
    """Одна строка таблицы как текст фрагмента: «Колонка: значение | …» с адресом строки."""
    header = record.get("header") or []
    pairs = []
    for i, value in enumerate(record.get("cells") or []):
        if not value:
            continue
        name = header[i] if i < len(header) else ""
        pairs.append(f"{name}: {value}" if name else value)
    if not pairs:
        return ""
    body = " | ".join(pairs)
    where = (f"Лист «{record['sheet']}», строка {record['row_no']}" if record.get("sheet")
             else f"строка {record['row_no']}")
    return f"{where}\n{body}"


def file_date(path: Path) -> str:
    """Дата документа: из имени (2024_07_18_…), иначе mtime файла."""
    from . import ingest_docs
    return ingest_docs.file_date(path)


# --------------------------------------------------------------------------- ссылки
# Гиперссылки внутри документа сохраняются в метаданных фрагмента (meta.links) и
# показываются в карточке кликабельными. Поиск по ним не ведётся — это навигация:
# из фрагмента нужно попасть в первоисточник (Confluence, регламент, карточка 1С),
# не выискивая адрес в тексте вручную.

_URL_SCHEMES = ("http://", "https://", "mailto:")
MAX_LINKS_PER_CHUNK = 20


def _clean_url(url: str) -> str:
    url = (url or "").strip().rstrip(".,;:)»\"'")
    return url if url.lower().startswith(_URL_SCHEMES) else ""


def _norm_anchor(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _docx_links(path: Path) -> list[dict]:
    """Гиперссылки docx: адрес из relationships, подпись — текст внутри w:hyperlink."""
    try:
        from docx import Document
        from docx.oxml.ns import qn
    except ImportError:
        return []
    out: list[dict] = []
    try:
        doc = Document(str(path))
    except Exception:                            # noqa: BLE001 — битый docx не повод падать
        return []
    rels = getattr(doc.part, "rels", {}) or {}
    for hl in doc.element.body.iter(qn("w:hyperlink")):
        rid = hl.get(qn("r:id"))
        rel = rels.get(rid) if rid else None
        url = ""
        if rel is not None:
            try:
                if getattr(rel, "is_external", False):
                    url = rel.target_ref
            except Exception:                    # noqa: BLE001
                url = ""
        url = _clean_url(url)
        if not url:
            continue
        text = "".join(t.text or "" for t in hl.iter(qn("w:t")))
        out.append({"url": url, "text": _norm_anchor(text)[:200]})
    return out


def _pdf_links(path: Path) -> list[dict]:
    """Ссылки PDF: адрес и подпись — текст в области ссылки на странице."""
    try:
        import pymupdf
    except ImportError:
        try:
            import fitz as pymupdf            # старый алиас
        except ImportError:
            return []
    out: list[dict] = []
    try:
        doc = pymupdf.open(str(path))
    except Exception:                            # noqa: BLE001
        return []
    try:
        for page in doc:
            for link in page.get_links() or []:
                url = _clean_url(link.get("uri") or "")
                if not url:
                    continue
                anchor = ""
                rect = link.get("from")
                if rect is not None:
                    try:
                        anchor = _norm_anchor(page.get_textbox(rect))
                    except Exception:            # noqa: BLE001
                        anchor = ""
                out.append({"url": url, "text": anchor[:200]})
    finally:
        doc.close()
    return out


def _html_links(path: Path) -> list[dict]:
    try:
        from bs4 import BeautifulSoup
    except ImportError:
        return []
    try:
        soup = BeautifulSoup(path.read_text(encoding="utf-8", errors="replace"), "html.parser")
    except OSError:
        return []
    out = []
    for a in soup.find_all("a", href=True):
        url = _clean_url(a.get("href") or "")
        if url:
            out.append({"url": url, "text": _norm_anchor(a.get_text(" "))[:200]})
    return out


def _text_links(text: str) -> list[dict]:
    """Ссылки из обычного текста: markdown `[текст](url)` и голые URL."""
    out: list[dict] = []
    marks = list(re.finditer(r"\[([^\]\n]{1,200})\]\((https?://[^\s)]+)\)", text))
    seen_spans = [(m.start(), m.end()) for m in marks]
    for m in marks:
        url = _clean_url(m.group(2))
        if url:
            out.append({"url": url, "text": _norm_anchor(m.group(1))[:200]})
    for m in re.finditer(r"(?<![\w\"'(])((?:https?://|mailto:)[^\s<>()\"']+)", text):
        if any(a <= m.start() < b for a, b in seen_spans):
            continue
        url = _clean_url(m.group(1))
        if url:
            out.append({"url": url, "text": ""})
    return out


def _xlsx_links(path: Path) -> list[dict]:
    try:
        from openpyxl import load_workbook
    except ImportError:
        return []
    out: list[dict] = []
    try:
        book = load_workbook(str(path), read_only=True, data_only=True)
    except Exception:                            # noqa: BLE001
        return []
    try:
        for sheet in book.worksheets:
            for row in sheet.iter_rows(values_only=False):
                for cell in row or ():
                    target = getattr(cell, "hyperlink", None)
                    url = _clean_url(getattr(target, "target", "") if target else "")
                    if url:
                        out.append({"url": url, "text": _norm_anchor(cell.value)[:200]})
    finally:
        book.close()
    return out


def collect_links(path: Path) -> list[dict]:
    """Все гиперссылки документа: документ → [(url, подпись)]."""
    ext = path.suffix.lower().lstrip(".")
    try:
        if ext == "docx":
            links = _docx_links(path)
        elif ext == "pdf":
            links = _pdf_links(path)
        elif ext in ("html", "htm"):
            links = _html_links(path)
        elif ext == "xlsx":
            links = _xlsx_links(path)
        else:
            links = _text_links(path.read_text(encoding="utf-8", errors="replace"))
    except Exception:                            # noqa: BLE001 — ссылки не должны ронять ингест
        return []
    uniq: dict[tuple[str, str], dict] = {}
    for link in links:
        if link["url"]:
            uniq.setdefault((link["url"], link.get("text") or ""), link)
    return list(uniq.values())


def links_for_text(links: list[dict], text: str) -> list[dict]:
    """Ссылки, которые относятся к данному фрагменту.

    Привязка по подписи (anchor) или по самому адресу, входящему в текст: у фрагмента
    нет координат внутри документа, а порядок обхода ссылок совпадает с порядком
    появления подписей, поэтому подпись — самый надёжный признак.
    """
    if not links:
        return []
    low = re.sub(r"\s+", " ", text or "").lower()
    picked = []
    for link in links:
        anchor = (link.get("text") or "").strip().lower()
        if (anchor and anchor in low) or link["url"].lower() in low:
            picked.append({"url": link["url"],
                           "text": link.get("text") or ""})
        if len(picked) >= MAX_LINKS_PER_CHUNK:
            break
    return picked


# --------------------------------------------------------------------------- чанкование

def chunk_rows(item: dict, path: Path) -> tuple[list[dict], str]:
    """Файл → строки выгрузки (формат `add_source._load_generic`)."""
    from .struct_chunk import chunk_document

    ext = path.suffix.lower().lstrip(".")
    if item.get("table_rows") and ext in reg.TABLE_EXTS:
        return table_chunk_rows(item, path)

    text = textutil.normalize(text_of(path))
    if len(text) < 40:
        return [], "текста меньше 40 символов — пропущен"
    slug = item["slug"]
    doc_id = doc_id_for(slug, path)
    title = path.stem[:180]
    date = file_date(path)
    chunks = chunk_document(text, target_chars=int(item.get("chunk_chars") or 1200),
                            hard_max=int(item.get("max_chars") or 1800))
    seen: set[str] = set()
    doc_links = collect_links(path)
    rows: list[dict] = []
    for i, ch in enumerate(chunks, 1):
        body = ch.get("text") if isinstance(ch, dict) else str(ch)
        body = textutil.normalize(body or "")
        if len(body) < 20:
            continue
        digest = _sha1_text(body.lower())
        if digest in seen:              # колонтитулы и повторные шапки — один раз
            continue
        seen.add(digest)
        row = {
            "source": slug,
            "doc_id": doc_id,
            "doc_title": title,
            "file": path.name,
            "page": ch.get("page") if isinstance(ch, dict) else None,
            "chunk_no": i,
            "date_from": date,
            "text": body,
            "project": item.get("project") or config.DEFAULT_PROJECT or None,
            "origin": f"источник «{item.get('name') or slug}»",
        }
        picked = links_for_text(doc_links, body)
        if picked:
            row["links"] = picked
        rows.append(row)
    return rows, ""


def table_chunk_rows(item: dict, path: Path) -> tuple[list[dict], str]:
    """Таблица → по одному фрагменту на строку (режим «построчно»).

    doc_id включает лист: у книги строки разных листов не должны смешиваться при
    листании «‹ 3 / 40 ›», а `chunk_no` — сквозной внутри листа. Дубли строк не
    отбрасываются: две одинаковые строки реестра — это две записи, а не колонтитул.
    """
    ext = path.suffix.lower().lstrip(".")
    records = xlsx_table_rows(path) if ext == "xlsx" else csv_table_rows(path)
    if not records:
        return [], "строк с данными нет"
    slug = item["slug"]
    base_id = doc_id_for(slug, path)
    title = path.stem[:180]
    date = file_date(path)
    project = item.get("project") or config.DEFAULT_PROJECT or None
    rows: list[dict] = []
    counters: dict[str, int] = {}
    doc_links = collect_links(path)
    for rec in records:
        text = row_text(rec)
        if len(text) < 12:
            continue
        sheet = rec.get("sheet") or ""
        doc_id = f"{base_id}#{sheet}" if sheet else base_id
        counters[doc_id] = counters.get(doc_id, 0) + 1
        row = {
            "source": slug,
            "doc_id": doc_id,
            "doc_title": (f"{title} · {sheet}" if sheet else title)[:180],
            "file": path.name,
            "sheet": sheet or None,
            "page": None,
            "chunk_no": counters[doc_id],
            "row_no": rec.get("row_no"),
            "date_from": date,
            "text": text,
            "project": project,
            "origin": f"источник «{item.get('name') or slug}» (построчно)",
        }
        picked = links_for_text(doc_links, text)
        if picked:
            row["links"] = picked
        rows.append(row)
        # ключ для meta_json.sheet (см. add_source._load_generic) уже в поле "sheet"
    note = f"строк: {len(rows)}" + (f" (лимит {MAX_TABLE_ROWS} на лист)" if len(records) >= MAX_TABLE_ROWS else "")
    return rows, note


def write_jsonl(slug: str, doc_id: str, rows: list[dict]) -> Path:
    out_dir = reg.raw_dir(slug)
    out_dir.mkdir(parents=True, exist_ok=True)
    name = f"{_safe_stem(Path(doc_id).stem)}_{_sha1_text(doc_id)[:8]}.jsonl"
    path = out_dir / name
    # без проверки содержимого каждый ночной прогон двигал mtime всех выгрузок источника,
    # а mtime — признак свежести для `kb.health` и повод пересобирать эпизоды
    payload = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
    config.write_if_changed(path, payload)
    return path


def jsonl_for(slug: str, doc_id: str) -> Path:
    return reg.raw_dir(slug) / f"{_safe_stem(Path(doc_id).stem)}_{_sha1_text(doc_id)[:8]}.jsonl"


# --------------------------------------------------------------------------- оценка

def estimate(slug: str) -> dict:
    """Оценка объёма до запуска: по размеру файлов, без чтения и эмбеддинга.

    В режиме «построчно» объём зависит от числа строк, а не от размера файла:
    точная цифра получится только при разборе, поэтому оценка фрагментов не даётся.
    """
    item = reg.require(slug)
    files = reg.disk_files(item)
    chars = int(item.get("chunk_chars") or 1200)
    total_bytes = sum(f.get("size") or 0 for f in files)
    manifest = load_manifest(slug)
    known = sum(1 for f in files if manifest.get(doc_id_for(slug, Path(f["path"]))))
    rows_mode = bool(item.get("table_rows"))
    table_files = [f for f in files
                   if str(f.get("name", "")).lower().rsplit(".", 1)[-1] in reg.TABLE_EXTS]
    # 1 КБ текста ≈ 1 тыс. символов; русский текст в docx/pdf даёт примерно 45% объёма файла
    approx_chars = total_bytes * 0.45
    approx_chunks = None if rows_mode else int(approx_chars / max(chars, 1))
    return {"files": len(files), "bytes": total_bytes, "known_files": known,
            "approx_chunks": approx_chunks,
            "approx_embed_seconds": (None if rows_mode or approx_chunks is None
                                     else round(approx_chunks / 30, 1)),
            "chunk_chars": chars, "max_chars": item.get("max_chars"),
            "table_rows": rows_mode, "table_files": len(table_files)}


# --------------------------------------------------------------------------- ингест

def _progress_adapter(job, lo: float, hi: float):
    """Колбэк add_source → шаг задания в общем диапазоне процентов (lo…hi)."""
    span = max(hi - lo, 1e-6)

    def hook(phase: str, done: int, total: int, message: str = "") -> None:
        share = 0.0 if not total else min(1.0, done / total)
        job.step(phase, lo + span * share, message or f"{phase}: {done}/{total}")
    return hook


def ingest(slug: str, *, rebuild: bool = False, job=None) -> dict:
    """Собрать источник в индекс. `job` — задание для прогресса и журнала (может быть None)."""
    item = reg.require(slug)

    def step(phase: str, pct: float, message: str = "") -> None:
        if job is not None:
            job.step(phase, pct, message)

    def log(text: str) -> None:
        if job is not None:
            job.log(text)

    files = reg.disk_files(item)
    if not files:
        raise ValueError("в источнике нет файлов: загрузите файл или укажите папку в настройках")

    step("scan", 2, f"файлов найдено: {len(files)}")
    journal = log if job is not None else (lambda *_: None)
    journal(f"источник «{item['name']}» ({slug}): файлов {len(files)}")

    manifest = load_manifest(slug)
    # Что реально лежит в индексе: manifest хранит прошлый результат, но индекс могли
    # обнулить (полная сборка с reset, удаление источника). Без сверки ингест ответил бы
    # «изменений нет» при пустой базе.
    present: dict[str, int] = {}
    if config.DB_PATH.exists():
        con = store.connect()
        try:
            present = {r["doc_id"]: r["n"] for r in con.execute(
                "SELECT doc_id, COUNT(*) n FROM chunks WHERE source = ? GROUP BY doc_id",
                (slug,))}
        finally:
            con.close()
    plan: list[dict] = []
    for f in files:
        path = Path(f["path"])
        try:
            sha1 = _sha1_file(path)
        except OSError as exc:
            plan.append({"path": path, "doc_id": doc_id_for(slug, path), "sha1": "",
                         "status": "error", "error": f"нет доступа: {exc}"})
            continue
        doc_id = doc_id_for(slug, path)
        prev = manifest.get(doc_id) or {}
        in_db = int(present.get(doc_id) or 0)
        ext = path.suffix.lower().lstrip(".")
        mode = "rows" if (item.get("table_rows") and ext in reg.TABLE_EXTS) else "text"
        # Режим и параметры нарезки входят в «версию» документа: при их смене тот же
        # файл обязан переразобраться. Иначе «построчно» ↔ «текстом» с совпавшим числом
        # фрагментов выглядит как «изменений нет», и в индексе остаётся старая нарезка.
        same_mode = (prev.get("mode") or "text") == mode
        same_params = (int(prev.get("chunk_chars") or 0) == int(item.get("chunk_chars") or 0)
                       and int(prev.get("max_chars") or 0) == int(item.get("max_chars") or 0))
        if rebuild:
            status = "changed" if prev else "new"
        elif not prev:
            status = "new"
        elif prev.get("sha1") != sha1:
            status = "changed"
        elif not same_mode or not same_params:
            status = "changed"
        elif not in_db:
            status = "missing"          # файл разобран ранее, фрагментов в индексе нет
        elif prev.get("chunks") and in_db != int(prev.get("chunks")):
            status = "changed"          # число фрагментов разошлось с прошлым ингестом
        else:
            status = "actual"
        plan.append({"path": path, "doc_id": doc_id, "sha1": sha1, "status": status,
                     "mode": mode, "chunk_chars": int(item.get("chunk_chars") or 0),
                     "max_chars": int(item.get("max_chars") or 0),
                     # какие doc_id породил файл в прошлый раз: у книги это doc_id с листом,
                     # и при переразборе снимать надо именно их, а не только doc_id файла
                     "prev_parts": (prev.get("parts") or [doc_id]) if prev else [],
                     "prev_chunks": prev.get("chunks") or 0})

    pending = [p for p in plan if p["status"] in ("new", "changed", "missing", "error")]
    plan_ids = {p["doc_id"] for p in plan}
    gone_files = [doc_id for doc_id in manifest if doc_id not in plan_ids]
    gone_parts: list[str] = []
    for doc in gone_files:
        parts = (manifest.get(doc) or {}).get("parts") or [doc]
        gone_parts.extend(parts)
        # выгрузка файла лежит под doc_id самого файла (строки внутри могут быть по листам)
        try:
            jsonl_for(slug, doc).unlink()
        except OSError:
            pass
    journal(f"к разбору: {len(pending)}, без изменений: {len(plan) - len(pending)}, "
            f"исчезло файлов: {len(gone_files)}")

    if not pending and not gone_parts and not rebuild:
        step("done", 100, "всё уже в индексе")
        # «всё уже в индексе» — вернуть фактический объём, иначе интерфейс покажет 0
        # фрагментов у источника, где они есть
        return {"source": slug, "files": len(files), "parsed": 0, "added": 0,
                "removed": 0, "chunks": sum(present.values()), "skipped": len(plan),
                "seconds": 0, "message": "изменений нет"}

    # --- разбор и нарезка
    parsed: list[dict] = []
    failed: list[dict] = []
    empty_parts: list[str] = []      # у файла не осталось текста — прежние части снять
    total = max(len(pending), 1)
    for i, p in enumerate(pending, 1):
        if job is not None:
            job.check_cancel()
        step("parse", 4 + 34 * (i - 1) / total,
             f"разбираю {p['path'].name} ({i}/{len(pending)})")
        if p["status"] == "error":
            failed.append({"name": p["path"].name, "error": p.get("error") or "ошибка чтения",
                           "status": "error", "chunks": 0})
            continue
        try:
            rows, note = chunk_rows(item, p["path"])
        except Exception as exc:                 # noqa: BLE001 — один файл не должен ронять источник
            failed.append({"name": p["path"].name,
                           "error": f"{type(exc).__name__}: {exc}",
                           "status": "error", "chunks": 0})
            journal(f"  ! {p['path'].name}: {type(exc).__name__}: {exc}")
            continue
        if not rows:
            journal(f"  · {p['path'].name}: {note or 'пустой текст'}")
            failed.append({"name": p["path"].name, "error": note or "нет текста",
                           "status": "skipped", "chunks": 0})
            if p["status"] in ("changed", "missing"):
                empty_parts.extend(p.get("prev_parts") or [p["doc_id"]])
                try:
                    jsonl_for(slug, p["doc_id"]).unlink()
                except OSError:
                    pass
            continue
        parsed.append({**p, "rows": rows,
                       # файл может дать несколько документов (книга → листы)
                       "doc_ids": sorted({r["doc_id"] for r in rows})})
        journal(f"  · {p['path'].name}: {len(rows)} фрагментов")

    step("write", 40, "пишу выгрузку фрагментов")
    for p in parsed:
        write_jsonl(slug, p["doc_id"], p["rows"])

    drop_docs: list[str] = []
    for p in parsed:
        if p["status"] in ("changed", "missing"):
            drop_docs.extend(p.get("prev_parts") or [p["doc_id"]])
    drop_docs.extend(gone_parts)
    drop_docs.extend(empty_parts)
    drop_docs = list(dict.fromkeys(drop_docs))       # без повторов: add_source ждёт список
    if drop_docs:
        journal(f"снимаю прежние фрагменты: документов {len(drop_docs)}")

    # --- вставка в индекс (эмбеддинг — внутри add_source)
    result: dict = {"added": 0, "removed": 0, "removed_docs": 0, "chunks": 0}
    if parsed or drop_docs:
        step("embed", 45, "считаю эмбеддинги и вставляю фрагменты")
        hook = _progress_adapter(job, 45, 92) if job is not None else None
        try:
            result = add_source.add(slug, drop_docs=drop_docs, progress=hook)
        except Exception:
            # выгрузка уже перезаписана — повторный запуск подхватит её как есть
            raise
    else:
        step("embed", 45, "нечего вставлять")

    step("codes", 92, "обновляю нормализованные коды")
    if config.DB_PATH.exists():
        con = store.connect()
        try:
            store.rebuild_codes(con)
        finally:
            con.close()

    # --- фиксация результата
    step("finalize", 96, "записываю состояние источника")
    now = time.strftime("%Y-%m-%dT%H:%M:%S")
    for p in parsed:
        manifest[p["doc_id"]] = {"sha1": p["sha1"], "chunks": len(p["rows"]),
                                 "mode": p.get("mode", "text"),
                                 "chunk_chars": p.get("chunk_chars"),
                                 "max_chars": p.get("max_chars"),
                                 # какие документы (с листами) породил файл — по ним
                                 # снимаются прежние фрагменты при переразборе
                                 "parts": p.get("doc_ids") or [p["doc_id"]],
                                 "file": p["path"].name, "indexed": now}
    for doc in gone_files:
        manifest.pop(doc, None)

    statuses: dict[str, dict] = {}
    for p in parsed:
        statuses.setdefault(p["path"].name, {"status": "indexed", "chunks": len(p["rows"]),
                                             "error": "", "indexed": now})
    for bad in failed:
        statuses[bad["name"]] = {"status": bad["status"], "chunks": 0, "error": bad["error"],
                                 "indexed": ""}
    if statuses:
        reg.mark_files(slug, statuses)
    _save_manifest(slug, manifest)

    total_chunks = 0
    if config.DB_PATH.exists():
        con = store.connect()
        try:
            row = con.execute("SELECT COUNT(*) FROM chunks WHERE source = ?",
                              (slug,)).fetchone()
            total_chunks = row[0] if row else 0
        finally:
            con.close()

    stats = {"files": len(files), "parsed": len(parsed),
             "added": int(result.get("added") or 0),
             "removed": int(result.get("removed") or 0) + int(result.get("removed_docs") or 0),
             "chunks": total_chunks, "skipped": len(plan) - len(pending),
             "failed": len([f for f in failed if f["status"] == "error"]),
             "seconds": round(float(result.get("seconds") or 0), 1)}
    reg.touch_ingest(slug, stats)
    step("done", 100, f"готово: +{stats['added']} фрагментов, в источнике {total_chunks}")
    return {"source": slug, **stats, "problems": failed}


# --------------------------------------------------------------------------- удаление

def drop_source(slug: str, *, compact: bool = True) -> dict:
    """Убрать фрагменты источника из индекса. Файлы и реестр не трогаются."""
    con = store.connect()
    try:
        store.init_schema(con)
        removed = con.execute("DELETE FROM chunks WHERE source = ?", (slug,)).rowcount
        con.commit()
        if removed:
            # FTS — внешняя таблица по chunks; без rebuild в ней остаются мёртвые id
            store.rebuild_fts(con)
            store.rebuild_codes(con)
            total = con.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
            store.set_meta(con, chunks=total,
                           built_at=time.strftime("%Y-%m-%dT%H:%M:%S"),
                           last_add=f"{slug}: -{removed} (источник удалён)")
        else:
            total = con.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    finally:
        con.close()
    try:
        (reg.SOURCES_DIR / slug / MANIFEST).unlink()
    except OSError:
        pass

    # Удалённые строки оставляют в матрице векторов «сирот»: id чанков начинают
    # ссылаться на дыры. Пока сирот мало, это безвредно; когда их много (удалён
    # целый корпус) — матрица уплотняется, иначе она растёт без пользы.
    compacted = False
    if removed:
        if total == 0:
            try:
                config.VEC_PATH.unlink()
            except OSError:
                pass
        elif compact and config.VEC_PATH.exists():
            try:
                mat = store.load_vectors()
                if int(mat.shape[0]) > total + max(50, total // 10):
                    add_source.compact()
                    compacted = True
            except (SystemExit, Exception):       # noqa: BLE001 — уплотнение не критично
                compacted = False
    return {"source": slug, "removed": removed, "chunks": total, "compacted": compacted}


def delete_source(slug: str, *, drop_index: bool = True) -> dict:
    item = reg.require(slug)
    out = {"slug": slug, "removed": 0, "chunks": 0}
    if drop_index:
        out = drop_source(slug)
    reg.delete(slug, drop_files=True)
    shutil.rmtree(reg.SOURCES_DIR / slug, ignore_errors=True)
    return {"slug": slug, "name": item.get("name"), **out}


def build_readiness() -> dict:
    """Есть ли что собирать полной сборкой: системные выгрузки raw, эпизоды, кэш ЧТЗ.

    Каталоги `raw/<slug>` пользовательских источников не считаются: `kb.build` их не
    знает (он собирает корпуса проекта), поэтому «готово к сборке» по ним было бы
    ложным сигналом — сборка затёрла бы индекс и упала.
    """
    raw = config.RAW_DIR
    own = {str(i.get("slug")) for i in reg.items() if i.get("slug")}
    corpora = []
    if raw.exists():
        corpora = sorted(p.name for p in raw.iterdir()
                         if p.is_dir() and p.name not in own and any(p.glob("*.jsonl")))
    episodes = config.KB_DIR / "episodes_all.json"
    scripts = config.SCRIPTS
    prepared = [name for name in ("chtz_chunks.json", "modeling_chunks.json")
                if (scripts / name).exists()]
    return {"corpora": corpora, "episodes": episodes.exists(),
            "episodes_mb": round(episodes.stat().st_size / 1048576, 1) if episodes.exists() else 0,
            "prepared": prepared,
            "has_corpus": bool(corpora or episodes.exists() or prepared)}


def full_build(job=None) -> dict:
    """Полная пересборка индекса из выгрузок (`kb.build`) + возврат источников реестра.

    Две причины не звать `build()` вслепую:

      • `build` делает `store.reset()` в начале и падает позже, если собирать нечего —
        на базе без выгрузок это уничтожило бы рабочий индекс;
      • `build` собирает только системные корпуса проекта (чат, почта, ЧТЗ, Excel),
        а источники, созданные в интерфейсе, в индекс не попадают — после сборки они
        исчезли бы из выдачи.

    Поэтому перед сборкой проверяется готовность, а после неё источники реестра
    досбираются тем же конвейером (эмбеддинги берутся из кэша по тексту).
    """
    from . import build as _build
    from . import source_registry as _reg

    ready = build_readiness()
    if not ready["has_corpus"]:
        raise RuntimeError(
            "собирать нечего: нет ни выгрузок raw, ни episodes_all.json, ни заготовок ЧТЗ. "
            "Индекс не тронут. Загрузите источник в интерфейсе или выполните ночной ингест "
            "(python -m kb.night_run)")
    if job is not None:
        job.step("build", 2, "пересобираю индекс из выгрузок")
    out = _build.build(verbose=False)

    items = _reg.items()
    restored = []
    for i, item in enumerate(items, 1):
        if job is not None:
            job.check_cancel()
            job.step("sources", 90 + 9 * (i - 1) / max(len(items), 1),
                     f"возвращаю источник «{item.get('name')}» ({i}/{len(items)})")
        try:
            res = ingest(item["slug"], job=None)
            restored.append({"slug": item["slug"], "added": res.get("added", 0),
                             "chunks": res.get("chunks", 0)})
        except Exception as exc:                 # noqa: BLE001 — один источник не должен срывать сборку
            restored.append({"slug": item["slug"], "error": f"{type(exc).__name__}: {exc}"})
    result = out if isinstance(out, dict) else {"result": True}
    result["sources_restored"] = restored
    return result


# --------------------------------------------------------------------------- обогащение ссылками

def enrich_links_for_source(slug: str, *, dry_run: bool = False, reparse: bool = False,
                            job=None) -> dict:
    """Ссылки в метаданные существующего источника + проверка, не устарел ли текст.

    Переразбор нужен там, где текст фрагмента разошёлся с тем, что даёт текущий
    парсер (например, подпись ссылки раньше терялась). Это меняет текст, значит
    векторы обязаны пересчитаться — поэтому такой источник переингестируется целиком,
    а не правится в метаданных.
    """
    item = reg.require(slug)
    files = reg.disk_files(item)
    if not files:
        return {"slug": slug, "files": 0, "enriched": 0, "needs_reparse": False}

    fresh: dict[tuple[str, int], dict] = {}
    failed = 0
    for f in files:
        path = Path(f["path"])
        try:
            rows, _note = chunk_rows(item, path)
        except Exception:                        # noqa: BLE001 — один файл не срывает проход
            failed += 1
            continue
        for row in rows:
            fresh[(row["doc_id"], int(row.get("chunk_no") or 0))] = row

    con = store.connect()
    store.init_schema(con)
    try:
        db = {(r["doc_id"], r["chunk_no"]): (r["id"], r["text"]) for r in con.execute(
            "SELECT id, doc_id, chunk_no, text FROM chunks WHERE source = ?", (slug,))}
        diff = sum(1 for key, row in fresh.items()
                   if key not in db or (db[key][1] or "") != (row["text"] or ""))
        result = {"slug": slug, "files": len(files), "chunks_in_db": len(db),
                  "parsed": len(fresh), "text_mismatch": diff,
                  "enriched": 0, "needs_reparse": bool(diff), "reparsed": False,
                  "failed_files": failed}
        if diff:
            # текст изменится → только полный переразбор источника (иначе векторы врут)
            if reparse and not dry_run:
                ingest(slug, rebuild=True, job=job)
                result["reparsed"] = True
                result["needs_reparse"] = False
            con.close()
            return result

        updated = 0
        for key, row in fresh.items():
            links = row.get("links") or []
            hit = db.get(key)
            if not links or not hit:
                continue
            meta_row = con.execute("SELECT meta_json FROM chunks WHERE id = ?",
                                   (hit[0],)).fetchone()
            try:
                meta = json.loads((meta_row["meta_json"] if meta_row else "") or "{}")
            except (TypeError, ValueError):
                meta = {}
            if not isinstance(meta, dict):
                meta = {}
            origin_url = str(meta.get("url") or "")
            merged: dict[str, dict] = {}
            for link in list(meta.get("links") or []) + list(links):
                url = str(link.get("url") or "")
                if not url or url == origin_url:
                    continue
                prev = merged.get(url) or {}
                merged[url] = {"url": url,
                               "text": (prev.get("text") or link.get("text") or "")[:200]}
            if not merged:
                continue
            existing = {str(ln.get("url")): (ln.get("text") or "")
                        for ln in (meta.get("links") or [])}
            if existing == {u: ln["text"] for u, ln in merged.items()}:
                continue
            updated += 1
            if dry_run:
                continue
            meta["links"] = list(merged.values())[:20]
            con.execute("UPDATE chunks SET meta_json = ? WHERE id = ?",
                        (json.dumps(meta, ensure_ascii=False), hit[0]))
        if not dry_run and updated:
            con.commit()
        result["enriched"] = updated
        return result
    finally:
        try:
            con.close()
        except Exception:                        # noqa: BLE001 — уже закрыт выше
            pass


# --------------------------------------------------------------------------- CLI
def main(argv=None) -> int:
    """`python -m kb.source_ingest <slug> [--rebuild] [--drop]` — тот же путь без веба."""
    import argparse
    import sys

    from . import jobs as _jobs

    ap = argparse.ArgumentParser(prog="source_ingest", description="Ингест источника в индекс")
    ap.add_argument("slug")
    ap.add_argument("--rebuild", action="store_true", help="переразобрать все файлы")
    ap.add_argument("--drop", action="store_true", help="только убрать фрагменты из индекса")
    args = ap.parse_args(argv)
    if args.drop:
        print(json.dumps(drop_source(args.slug), ensure_ascii=False))
        return 0

    job = _jobs.Job("ingest", f"ингест {args.slug}")
    job.start()
    old = sys.stdout
    stream = _jobs.JobStream(job, echo=old)
    sys.stdout = stream
    try:
        out = ingest(args.slug, rebuild=args.rebuild, job=job)
        job.done(out)
    finally:
        stream.flush()
        sys.stdout = old
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
