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

from . import add_source, config, doc_titles, source_registry as reg, store, textutil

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
    body = "\n".join(pairs)
    where = (f"Лист «{record['sheet']}», строка {record['row_no']}" if record.get("sheet")
             else f"строка {record['row_no']}")
    return f"{where}\n{body}"


_NAME_COL = re.compile(r"назван|наимен|тема|заголов|title|name", re.I)


def _row_name(record: dict) -> str:
    """Человеческое имя строки — в заголовок фрагмента.

    Берётся значение колонки «Название/Наименование/Тема/Title», иначе первые два
    непустых значения без чисел и адресов. Без этого все фрагменты листа получали
    один и тот же заголовок «книга · лист», и по дереву источника нельзя было понять,
    где какая запись.
    """
    header = record.get("header") or []
    cells = record.get("cells") or []
    for i, name in enumerate(header):
        if i < len(cells) and cells[i] and _NAME_COL.search(str(name)):
            return _cell(cells[i])[:120]
    parts = [c for c in (_cell(c) for c in cells)
             if c and not _NUM_RE.match(c)
             and not c.lower().startswith(("http://", "https://"))]
    return " — ".join(parts[:2])[:120]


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


def _urls_in_text(text: str) -> list[dict]:
    """Гиперссылки, напечатанные в самом тексте фрагмента.

    PDF часто печатает адрес строкой (а не аннотацией), причём с разрывом после схемы:
    «https: //www.weforum.org/…». Без этой функции такие адреса терялись: в метаданных
    оставались только аннотации PDF и ссылки из книги-реестра.
    """
    fixed = re.sub(r"(https?)\s*:\s*/\s*/\s*", r"\1://", text or "", flags=re.I)
    fixed = re.sub(r"(?<![:/\w])www\.", "https://www.", fixed, flags=re.I)
    out: list[dict] = []
    seen: set[str] = set()
    for m in re.finditer(r"https?://[^\s<>\"'«»()\[\]]+", fixed, flags=re.I):
        url = m.group(0).rstrip(".,;:!?»\"')]")
        if len(url) < 12 or url.lower() in seen:
            continue
        seen.add(url.lower())
        out.append({"url": url, "text": ""})
    return out


def _xlsx_links(path: Path) -> list[dict]:
    try:
        from openpyxl import load_workbook
    except ImportError:
        return []
    out: list[dict] = []
    # ВАЖНО: read_only=True не отдаёт cell.hyperlink — openpyxl в этом режиме не парсит
    # связи листа, и все ссылки книги молча терялись (в файле их 92, в индексе 0).
    # Читаем обычным режимом; для очень больших книг откатываемся на read_only.
    book = None
    try:
        book = load_workbook(str(path), data_only=True)
    except Exception:                            # noqa: BLE001
        try:
            book = load_workbook(str(path), read_only=True, data_only=True)
        except Exception:                        # noqa: BLE001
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

_DOCS_REG: dict | None = None


def _docs_registry() -> dict:
    """Реестр документов (kb/data/docs_registry.json): имя файла → название/авторы/ссылка.

    Собирается из книги-реестра проекта. Нужен, чтобы фрагмент назывался человеческим
    названием документа, а не первыми строками шапки PDF.
    """
    global _DOCS_REG
    if _DOCS_REG is None:
        import json
        path = config.KB_DIR / "docs_registry.json"
        try:
            _DOCS_REG = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        except ValueError:
            _DOCS_REG = {}
    return _DOCS_REG


def _doc_title(path: Path, pages: list[tuple[int, str]]) -> str:
    """Человеческое название документа для заголовка фрагмента.

    Порядок: метаданные PDF (Title) → первая содержательная строка первой страницы →
    имя файла. Без этого все фрагменты назывались транслитом имени файла.
    """
    try:
        import pymupdf
        with pymupdf.open(str(path)) as doc:
            meta = _cell((doc.metadata or {}).get("title"))
        if len(meta) >= 8 and not meta.lower().endswith((".pdf", ".docx")):
            return meta[:180]
    except Exception:                            # noqa: BLE001 — метаданные не критичны
        pass
    for _pi, block in pages[:1]:
        parts: list[str] = []
        for line in block.split("\n")[:14]:
            s = _cell(line)
            if not s or _NUM_RE.match(s) or s.lower().startswith(("http://", "https://")):
                continue
            if len(s) > 180:
                break
            parts.append(s)
            joined_now = " ".join(parts)
            # заголовок в PDF часто разбит на 3-4 строки: останавливаемся, когда
            # набралось осмысленное целое (знаки препинания/длина), а не после первой
            if (len(joined_now) >= 70 and s[-1] in ".!?:»") or len(joined_now) >= 160 \
                    or len(parts) >= 5:
                break
        joined = " ".join(parts).strip(" .,;:-—")
        if len(joined) >= 12:
            return joined[:180]
    return path.stem[:180]


_MORPH = None


def _morph_known(word: str) -> bool:
    """Есть ли слово в морфологическом словаре (pymorphy3), с ленивой загрузкой."""
    global _MORPH
    try:
        if _MORPH is None:
            import pymorphy3
            _MORPH = pymorphy3.MorphAnalyzer()
        return bool(_MORPH.word_is_known(word.lower()))
    except Exception:                            # noqa: BLE001 — словарь не критичен
        return False


_OWN_LINKS: dict | None = None


def _own_page_links() -> dict:
    """Ручные ссылки по страницам: kb/data/doc_page_links.json.

    Нужны там, где адрес есть только на картинке (карта, схема, скриншот):
    текстового слоя у такой страницы нет, OCR в конвейере не запускается, и ссылка
    иначе теряется совсем. Формат: {"файл.pdf": {"4": ["http://…"]}}.
    """
    global _OWN_LINKS
    if _OWN_LINKS is None:
        import json
        path = config.KB_DIR / "doc_page_links.json"
        try:
            _OWN_LINKS = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        except ValueError:
            _OWN_LINKS = {}
    return _OWN_LINKS


def _trim_partial_url(text: str) -> str:
    """Убрать обрывок адреса на конце текста (следствие разреза по лимиту).

    «…Principles. https» — это не текст, а половина ссылки: оставлять её бессмысленно.
    """
    m = re.search(r"\s(\S+)$", text or "")
    if not m:
        return text
    token = m.group(1)
    if not re.match(r"^(?:https?|www\.)", token, re.I):
        return text
    tail = re.sub(r"^(?:https?://?|https?:?/*|www\.)", "", token, flags=re.I)
    if len(tail) < 8 or "." not in tail:
        return text[:m.start()].rstrip()
    return text


_MARKER_RE = re.compile(r"^\s*(?:\d{1,2}[.)]|[IVXLC]{1,6}[.)]|[а-яёa-z][.)]|\(\d{1,2}\))\s*$", re.I)
_TAIL_MARKER_RE = re.compile(r"^(.*[.!?…»\"])\s+((?:\d{1,2}|[IVXLC]{1,6})[.)])$")


def _glue_list_markers(text: str) -> str:
    """Приклеить номер пункта к его тексту.

    В PDF номер пункта стоит отдельно: «IV.» на одной строке, текст пункта — на
    следующей; либо номер висит в конце предыдущей строки («…they are working. 2.»).
    Нарезчик считает такую строку заголовком и оставляет номер в конце предыдущего
    фрагмента, а текст пункта уезжает в следующий. Склеиваем до нарезки.
    """
    lines = text.split("\n")
    prepared: list[str] = []
    for raw in lines:
        cur = raw.rstrip()
        m = _TAIL_MARKER_RE.match(cur.strip())
        if m and not _MARKER_RE.match(cur.strip()):
            prepared.append(m.group(1))
            prepared.append(m.group(2))
            continue
        prepared.append(cur)
    out: list[str] = []
    i = 0
    while i < len(prepared):
        cur = prepared[i].rstrip()
        if _MARKER_RE.match(cur) and i + 1 < len(prepared) and prepared[i + 1].strip():
            out.append(f"{cur.strip()} {prepared[i + 1].strip()}")
            i += 2
            continue
        out.append(cur)
        i += 1
    return "\n".join(out)


def _move_dangling_markers(chunks: list) -> None:
    """Не оставлять номер пункта в конце фрагмента без его текста.

    Бывает, что лимит нарезки попадает ровно перед пунктом списка: фрагмент кончается
    «…работают. 2.», а текст пункта идёт следующим фрагментом. Переносим маркер к его
    тексту — тогда нумерация в выдаче читается правильно.
    """
    if len(chunks) < 2:
        return
    tail_re = re.compile(r"\s((?:\d{1,2}|[IVXLC]{1,6})[.)])$")
    for i in range(len(chunks) - 1):
        cur, nxt = chunks[i], chunks[i + 1]
        body = ((cur.get("text") if isinstance(cur, dict) else str(cur)) or "").rstrip()
        next_body = ((nxt.get("text") if isinstance(nxt, dict) else str(nxt)) or "").lstrip()
        if not body or not next_body:
            continue
        m = tail_re.search(body)
        if not m:
            continue
        if not re.search(r"[.!?\u2026\u00bb\"]\s*$", body[:m.start()]):
            continue
        marker = m.group(1)
        if isinstance(cur, dict):
            cur["text"] = body[:m.start()].rstrip()
        if isinstance(nxt, dict):
            nxt["text"] = marker + " " + next_body


_TOK = {"tk": None}


def _tok_len(text: str) -> int:
    """Токенов в тексте по токенизатору bge-m3 (окно модели — 512)."""
    if not text:
        return 0
    if _TOK["tk"] is None:
        try:
            from tokenizers import Tokenizer
            from . import config
            path = config.BASE / "models" / "bge-m3-onnx" / "tokenizer.json"
            _TOK["tk"] = Tokenizer.from_file(str(path)) if path.exists() else False
        except Exception:                       # noqa: BLE001 — считаем приблизительно
            _TOK["tk"] = False
    tk = _TOK["tk"]
    if tk:
        try:
            return len(tk.encode(text).ids)
        except Exception:                       # noqa: BLE001
            pass
    # приблизительно: кириллица плотнее латиницы
    cyr = sum(1 for c in text if "а" <= c.lower() <= "я" or c.lower() == "ё")
    return int((len(text) - cyr) / 4 + cyr / 2.7) + 1


_SENT_RE = re.compile(r"[^.!?…]*(?:[.!?…]+[»\"”')\]]*\s*|$)")
_COMMON_STARTERS = {"the", "this", "these", "those", "in", "it", "as", "a", "an", "and", "for",
                    "we", "our", "they", "to", "on", "at", "by", "with", "but", "if", "when",
                    "while", "from", "there", "their", "its", "also", "both", "each", "such",
                    "most", "many", "all", "one", "two"}

_HEAD_LINE = re.compile(r"^\s*(?:\d+(?:\.\d+)+\.?|\d{1,2}[.)]|[IVXLC]{1,6}[.)])\s+\S")


def _looks_like_heading(line: str) -> bool:
    s = (line or "").strip()
    if not s or len(s) > 120:
        return False
    if _HEAD_LINE.match(s):
        return True
    if s.endswith((".", "!", "?", ":", ";", ",")):
        return False
    if s.isupper() and len(s) > 3:
        return True
    words = s.split()
    # строки PDF часто короткие и без точки — «до 5 слов» отсекает обычное продолжение фразы
    if len(words) <= 2:
        return bool(_HEAD_LINE.match(s)) or s.isupper()
    if not s[:1].isupper():
        return False
    if words[0].lower().strip(",.") in _COMMON_STARTERS:
        return False        # «These», «In», «The» — начало обычной фразы, не заголовок
    return len(words) <= 5


def _sentences(text: str) -> list[str]:
    out = [s for s in _SENT_RE.findall(text) if s.strip()]
    return out or [text]


def _hard_split(text: str, max_tokens: int) -> list[str]:
    """Одно предложение длиннее лимита — режем по словам."""
    words, parts, cur, cur_tok = text.split(" "), [], [], 0
    for w in words:
        wt = _tok_len(w) + 1
        if cur and cur_tok + wt > max_tokens:
            parts.append(" ".join(cur))
            cur, cur_tok = [w], wt
        else:
            cur.append(w)
            cur_tok += wt
    if cur:
        parts.append(" ".join(cur))
    return parts


def _tail_overlap(text: str, limit: int = 80) -> str:
    """Хвост фрагмента для перекрытия: целое предложение или, если оно длинное, кусок по словам.

    Раньше брали только целое последнее предложение: если оно было длиннее лимита,
    перекрытия не появлялось вовсе (так пропадала треть стыков).
    """
    text = (text or "").strip()
    if not text:
        return ""
    tail = ""
    for sent in reversed(_sentences(text)):
        cand = (sent + tail).strip()
        if _tok_len(cand) <= limit:
            tail = cand
            continue
        if tail:
            break
        acc = ""
        for word in reversed(sent.split()):
            cand2 = (word + " " + acc).strip()
            if _tok_len(cand2) > limit:
                break
            acc = cand2
        tail = acc
        break
    return tail


def _overlap_chunks(chunks: list, overlap: int = 80) -> None:
    """Перекрытие между соседними фрагментами одного документа.

    Нарезчик кладёт границу там, где кончился лимит: конец предыдущего фрагмента и
    начало следующего стыкуются «встык», и общий кусок текста теряется. Добавляем в
    начало следующего фрагмента последнее предложение предыдущего (до overlap токенов).
    Не добавляем, если новый фрагмент начинается с заголовка раздела — иначе заголовок
    и вводная фраза дублировались бы в обеих частях.
    """
    if len(chunks) < 2:
        return
    for i in range(1, len(chunks)):
        prev, cur = chunks[i - 1], chunks[i]
        if not (isinstance(prev, dict) and isinstance(cur, dict)):
            continue
        if prev.get("page") is None or cur.get("page") is None:   # только PDF
            continue
        prev_text = (prev.get("text") or "").rstrip()
        cur_text = (cur.get("text") or "").lstrip()
        if not prev_text or not cur_text:
            continue
        # предыдущий фрагмент кончился на середине фразы — следующий её продолжает
        continues = not re.search("[" + "\\.\\!\\?\\u2026\\u00bb\\\"" + "]" + r"\s*$", prev_text)
        first_line = cur_text.split("\n")[0].strip()
        if not continues and _looks_like_heading(first_line):
            continue
        tail = _tail_overlap(prev_text, overlap)
        if not tail or len(tail) < 40:
            continue
        if cur_text[: len(tail) + 10].startswith(tail[:40]):    # уже перекрыто
            continue
        cur["text"] = tail + " " + cur_text


def _split_long_chunks(chunks: list, max_tokens: int = 450, overlap: int = 80) -> list:
    """Длинные фрагменты делим на части, укладывающиеся в окно эмбеддера.

    Окно bge-m3 — 512 токенов: у фрагмента на 1900 токенов в вектор попадает четверть
    текста. Режем по границам предложений на куски ≤ max_tokens и добавляем перекрытие
    (последнее предложение предыдущей части), чтобы стык читался. Перекрытие не
    добавляется, если новая часть начинается с заголовка раздела: иначе заголовок
    дублировался бы в обеих частях.
    """
    out: list = []
    for ch in chunks:
        text = (ch.get("text") if isinstance(ch, dict) else str(ch)) or ""
        if _tok_len(text) <= max_tokens:
            out.append(ch)
            continue
        parts: list[str] = []
        cur: list[str] = []
        cur_tok = 0
        for sent in _sentences(text):
            pieces = _hard_split(sent, max_tokens) if _tok_len(sent) > max_tokens else [sent]
            for piece in pieces:
                st = _tok_len(piece)
                if cur and cur_tok + st > max_tokens:
                    parts.append("".join(cur).rstrip())
                    first_line = piece.strip().split("\n")[0]
                    if _looks_like_heading(first_line):
                        cur, cur_tok = [], 0
                    else:
                        tail = _tail_overlap("".join(cur), overlap)
                        cur = [tail + " "] if tail.strip() else []   # пробел на стыке
                        cur_tok = _tok_len(tail)
                cur.append(piece)
                cur_tok += st
        if cur:
            parts.append("".join(cur).rstrip())
        parts = [p for p in parts if p.strip()]
        if len(parts) <= 1:
            out.append(ch)
            continue
        for k, part in enumerate(parts, 1):
            new = dict(ch) if isinstance(ch, dict) else {"text": part}
            new["text"] = part
            out.append(new)
    return out


def _fold_side_table(body: list, page_no: int | None = None, page_h: float = 0.0) -> list:
    """Собрать боковую таблицу («U Choose At A Glance» на жёлтом фоне) в читаемые строки.

    В таких листах таблица стоит справа от текста, а её ячейки — отдельные блоки PDF:
    подпись, значение, продолжение значения. Построчный разбор мешал их с текстом:
    «Local Teen Birth Rate (2013)* year-old females», «43.4 per 1,000 among 15- to 19-».
    Здесь блоки правой части группируются по вертикали (строка таблицы) и склеиваются
    как «подпись: значение».
    """
    right = [b for b in body if b[0] == "R"]
    if len(right) < 5:
        return body
    lens = sorted(len(b[3].strip()) for b in right)
    if lens[len(lens) // 2] >= 60:          # это обычная колонка текста, не таблица
        return body
    rows: list[list] = []
    for blk in sorted(right, key=lambda b: (b[1], b[2])):
        for row in rows:
            if abs(row[0] - blk[1]) <= 6:
                row[1].append(blk)
                break
        else:
            rows.append([blk[1], [blk]])
    lines: list[str] = []
    for _y, items in rows:
        items.sort(key=lambda b: b[2])
        parts = [it[3].strip().replace("\n", " ") for it in items]
        if len(parts) > 1:
            lines.append(": ".join([parts[0], " ".join(parts[1:])]))
            continue
        one = parts[0]
        # нижний колонтитул: короткая цифра у самого низа страницы
        if page_h and _y > page_h * 0.92 and one.strip().isdigit() and len(one.strip()) <= 3:
            continue
        if page_no is not None and one.strip() == str(page_no):
            continue
        if lines and len(one) <= 14 and ":" not in lines[-1]:
            lines[-1] = f"{lines[-1]}: {one}"   # значение, оторвавшееся от подписи
            continue
        lines.append(one)
    if len(lines) < 4:
        return body
    title = ""
    if ":" not in lines[0] and len(lines[0].split()) <= 6:
        title = lines.pop(0)
    text = (f"Таблица «{title}»:\n" if title else "Таблица:\n") + "\n".join(lines)
    rest = [b for b in body if b[0] != "R"]
    y0 = min(b[1] for b in right)
    return rest + [("F", y0, 0.0, text, 0.0)]


def _balance_sentences(chunks: list) -> None:
    """Не давать фрагменту обрываться на середине предложения.

    Нарезчик режет по лимиту символов, и последняя фраза уезжает в следующий фрагмент
    половиной («…during the merger of the three CCGs. In» | «addition, …»). Переносим
    недописанный хвост в начало следующего фрагмента — порядок текста сохраняется,
    границы становятся смысловыми.

    Двигаем только короткий хвост (до 500 знаков) и только если в текущем фрагменте
    есть более ранняя граница предложения: иначе можно разорвать фрагмент пополам.
    """
    if len(chunks) < 2:
        return
    term = re.compile(r"[.!?…][»\"”')\]]*\s")
    for i in range(len(chunks) - 1):
        cur = chunks[i]
        nxt = chunks[i + 1]
        body = (cur.get("text") if isinstance(cur, dict) else str(cur)) or ""
        tail = body.rstrip()
        if not tail or term.search(tail[-2:] + " ") and re.search(r"[.!?…][»\"”')\]]*$", tail):
            continue
        # ищем последнюю границу предложения в пределах последних 700 знаков
        window = tail[-700:]
        cut = None
        for m in term.finditer(window):
            cut = m.end()
        if not cut:
            continue
        split_at = len(tail) - len(window) + cut
        # не оставляем в конце фрагмента обрывок из одной-двух букв («…further action. a»)
        m_tail = re.search(r"\s(\S{1,2})$", tail[:split_at].rstrip())
        if m_tail:
            split_at = m_tail.start()
        tail_part = tail[split_at:].strip()
        if not tail_part or len(tail_part) > 500:
            continue
        head_part = tail[:split_at].rstrip()
        if len(head_part) < 400:
            continue
        # вводная строка списка («К задачам относятся:») не должна отрываться от списка
        first_line = tail_part.split(chr(10))[0].strip() if tail_part else ""
        if _MARKER_RE.match(first_line) and head_part.endswith(":"):
            line_start = head_part.rfind(chr(10)) + 1
            if line_start > 0:
                split_at = line_start
                tail_part = tail[split_at:].strip()
                head_part = tail[:split_at].rstrip()
        if isinstance(cur, dict):
            cur["text"] = head_part
        next_body = (nxt.get("text") if isinstance(nxt, dict) else str(nxt)) or ""
        if isinstance(nxt, dict):
            nxt["text"] = (tail_part + " " + next_body.lstrip()).strip()


def _pdf_pages_columns(path: Path) -> list[tuple[int, str]]:
    """Текст PDF по страницам: с учётом колонок и без сносок в теле текста.

    Две вещи, которые ломали связность:
      • двухколоночная вёрстка — блоки группируются по колонкам (левая/правая/на всю
        ширину), иначе левая колонка перемешивалась с правой;
      • сноски внизу страницы — раньше они попадали в поток текста и разрывали
        предложение на границе страниц. Теперь сноски собираются отдельно и
        дописываются в конец документа разделом «Сноски и примечания».
    """
    try:
        import pymupdf
    except ImportError:
        try:
            import fitz as pymupdf              # старый алиас
        except ImportError:
            return []
    try:
        doc = pymupdf.open(str(path))
    except Exception:                            # noqa: BLE001 — битый PDF не повод падать
        return []
    pages: list[tuple[int, str]] = []
    footnotes: list[str] = []
    try:
        for page in doc:
            width = float(page.rect.width) or 1.0
            height = float(page.rect.height) or 1.0
            mid = width / 2
            data = page.get_text("dict") or {}
            blocks: list[tuple[str, float, float, str, float]] = []
            sizes: dict[float, int] = {}
            for blk in data.get("blocks") or []:
                if blk.get("type") != 0:
                    continue
                lines = blk.get("lines") or []
                txt = "\n".join("".join(sp.get("text") or "" for sp in ln.get("spans") or [])
                                for ln in lines)
                if not txt.strip():
                    continue
                sz = [float(sp.get("size") or 0) for ln in lines
                      for sp in ln.get("spans") or [] if (sp.get("text") or "").strip()]
                size = sum(sz) / len(sz) if sz else 0.0
                key = round(size, 1)
                sizes[key] = sizes.get(key, 0) + len(txt)
                x0, y0, x1, _y1 = (float(v) for v in (blk.get("bbox") or (0, 0, 0, 0)))
                if x1 <= mid + 5:
                    col = "L"
                elif x0 >= mid - 5:
                    col = "R"
                else:
                    col = "F"
                blocks.append((col, y0, x0, txt, size))
            if not blocks:
                continue
            body_size = max(sizes, key=sizes.get) if sizes else 0.0
            body: list[tuple[str, float, float, str, float]] = []
            for blk in blocks:
                col, y0, x0, txt, size = blk
                small = bool(body_size and size and size <= body_size * 0.97)
                if small and y0 >= height * 0.68 and len(txt.strip()) >= 8:
                    footnotes.append(txt.strip())          # сноска внизу страницы
                    continue
                body.append(blk)
            if not body:
                continue
            body = _fold_side_table(body, page.number + 1, height)
            has_l = any(b[0] == "L" for b in body)
            has_r = any(b[0] == "R" for b in body)
            if not (has_l and has_r):
                ordered = sorted(body, key=lambda b: (b[1], b[2]))
            else:
                ordered = []
                left: list = []
                right: list = []

                def flush() -> None:
                    ordered.extend(sorted(left, key=lambda b: b[1]))
                    ordered.extend(sorted(right, key=lambda b: b[1]))
                    left.clear()
                    right.clear()

                for blk in sorted(body, key=lambda b: (b[1], b[2])):
                    if blk[0] == "F":
                        flush()
                        ordered.append(blk)
                    elif blk[0] == "L":
                        left.append(blk)
                    else:
                        right.append(blk)
                flush()
            raw_text = "\n".join(b[3].strip() for b in ordered if b[3].strip())
            # типографские пробелы (U+200A и подобные) рвут распознавание адресов
            raw_text = re.sub("[\u00a0\u2000-\u200d\u202f\u2007]", " ", raw_text)
            raw_text = re.sub(r"(https?)\s*:\s*/\s*/\s*", r"\1://", raw_text, flags=re.I)
            text = textutil.normalize(_fix_cp1251_mojibake(raw_text))
            if text:
                pages.append((page.number + 1, text))
    finally:
        doc.close()
    if footnotes and pages:
        tail = "\n".join(dict.fromkeys(footnotes))     # без повторов между страницами
        pi, last = pages[-1]
        pages[-1] = (pi, last + "\n\nСноски и примечания:\n" + tail)
    return pages


def _fix_cp1251_mojibake(text: str) -> str:
    """Вернуть кириллицу, прочитанную как latin-1: «ÒÅÎÐÈß» → «ТЕОРИЯ».

    У части PDF (шрифт без Unicode-карты) pymupdf отдаёт cp1251-байты символами
    U+00C0…U+00FF, и русское название попадает в индекс латиницей: в заголовке
    «ÒÅÎÐÈß ÈÇÌÅÍÅÍÈÉ», а поиск по «теория изменений» документ не находит.
    Правило узкое: конвертируем, только если такие символы занимают ≥10 % текста
    страницы и после конвертации кириллица составляет ≥30 % — иначе в обычном
    английском тексте пострадали бы é/ü/ñ.
    """
    if not text:
        return text
    size = max(len(text), 1)
    lat = sum(1 for ch in text if 0xC0 <= ord(ch) <= 0xFF)
    if lat / size < 0.10:
        return text
    out: list[str] = []
    for ch in text:
        code = ord(ch)
        if 0xC0 <= code <= 0xFF:
            try:
                out.append(bytes([code]).decode("cp1251"))
            except UnicodeDecodeError:
                out.append(ch)
        else:
            out.append(ch)
    fixed = "".join(out)
    cyr = sum(1 for ch in fixed if "\u0400" <= ch <= "\u04ff")
    if cyr / size < 0.30:
        return text
    return fixed


def _fix_wrap_hyphens(text: str) -> str:
    """Склеить слова, разорванные переносом между строками.

    В PDF строка обрывается по ширине колонки: «ex-» + «pressed», «инфор-» + «мации».
    Дефис в середине слова мешает и поиску, и эмбеддингу, поэтому склеиваем.

    Исключение — настоящие составные слова: если обе половины есть в словаре
    («социально» + «экономический»), дефис оставляем. Для латиницы словаря нет,
    поэтому там склеиваем всегда: в этих PDF дефис на конце строки — почти всегда перенос.
    """
    lines = text.split("\n")
    out: list[str] = []
    for raw in lines:
        line = raw.rstrip()
        if out and line.strip():
            prev = out[-1]
            m = re.search(r"([^\W\d_]{2,})[-‐‑]$", prev.strip())
            nxt = re.match(r"^[^\w]*([^\W\d_]{1,})", line.strip())
            if m and nxt:
                head, tail = m.group(1), nxt.group(1)
                cyrillic = bool(re.search(r"[А-Яа-яЁё]", head))
                # составное слово — только если первая половина похожа на основу
                # («социально», «учебно»), а не на обычное слово («суще»)
                compound = (cyrillic and len(head) >= 5 and head[-1] in "оеи"
                            and _morph_known(head) and _morph_known(tail))
                if not compound:
                    out[-1] = prev.strip()[:-1] + line.lstrip()
                    continue
        out.append(raw)
    return "\n".join(out)


_URL_LINE_END = re.compile(r"((?:https?://|www\.)[^\s]*?[/=?_&%#:~-]|https?:?)\s*$", re.I)
_URL_CHARS = re.compile(r"^[A-Za-z0-9/_?#=&.\-~%+:;,@!'()\[\]]+$")


def _join_url_lines(text: str) -> str:
    """Склеить адреса, разорванные переводом строки.

    В PDF ссылка в сноске переносится по ширине колонки: «https://unctad.org/system/files/»
    и на следующей строке «documents/…». Без склейки в метаданные попадал обрывок адреса
    («https://unctad.org/system/files/»), а не ссылка. Склеиваем только тогда, когда
    следующая строка целиком похожа на продолжение адреса (нет пробелов и кириллицы).
    """
    lines = text.split("\n")
    out: list[str] = []
    for raw in lines:
        line = raw.rstrip()
        if out and line.strip():
            prev = out[-1].rstrip()
            if _URL_LINE_END.search(prev) and _URL_CHARS.match(line.strip()) \
                    and len(line.strip()) <= 120:
                out[-1] = prev + line.strip()
                continue
        out.append(raw)
    return "\n".join(out)


def _norm_line(line: str) -> str:
    s = re.sub(r"\s+", " ", line or "").strip().lower()
    return re.sub(r"^\d{1,3}\s+", "", s)       # номер страницы перед текстом


_REPEAT_SHARE = 0.3          # с какой доли страниц строка считается колонтитулом
_PAGE_NUM_RE = re.compile(r"^(?:стр\.?|page)?\s*[-–—]?\s*\d{1,4}\s*(?:из\s*\d{1,4}|of\s*\d{1,4})?\s*[-–—]?$",
                          re.I)
# служебные хвосты колонтитулов: «15 Ver 031031», «Разделы документа: …», «Стр. 7 из 44»
_FOOTER_RE = re.compile(r"(?:\b\d{1,3}\s*Ver\.?\s*\d{2,6}\b|^\s*разделы документа\s*:)", re.I)


def _strip_running_lines(pages: list[tuple[int, str]]) -> list[tuple[int, str]]:
    """Убрать колонтитулы и номера страниц из текста страниц.

    В PDF название документа, название вестника и номер страницы печатаются на каждой
    странице. При постраничной нарезке они попадали в каждый фрагмент — и фрагмент из
    одного колонтитула становился отдельным чанком. Строка, которая повторяется на
    `_REPEAT_SHARE` страниц и больше, считается колонтитулом; чистые номера страниц
    убираются всегда. Страница, от которой остался только колонтитул, пропускается.
    """
    if len(pages) < 3:
        return pages
    counts: dict[str, int] = {}
    for _pi, block in pages:
        for line in {_norm_line(ln) for ln in block.split("\n") if ln.strip()}:
            counts[line] = counts.get(line, 0) + 1
    limit = max(3, int(len(pages) * _REPEAT_SHARE))
    repeated = {k for k, n in counts.items() if n >= limit and 3 <= len(k) <= 200}
    out: list[tuple[int, str]] = []
    for pi, block in pages:
        keep = [ln for ln in block.split("\n")
                if ln.strip() and not _PAGE_NUM_RE.match(ln.strip())
                and not re.fullmatch(r"\d{1,2}", ln.strip())   # маркер сноски «2»
                and not _FOOTER_RE.search(ln)
                and _norm_line(ln) not in repeated]
        # страницу выбрасываем только если после снятия колонтитулов не осталось
        # ничего осмысленного: короткий слайд-разделитель — тоже контент, и без него
        # документ выглядел «загруженным частями»
        if len(" ".join(keep)) >= 12:
            out.append((pi, "\n".join(keep)))
    return out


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
    date = file_date(path)
    target = int(item.get("chunk_chars") or 1200)
    hard = int(item.get("max_chars") or 1800)
    # PDF режем ПО СТРАНИЦАМ: номер страницы уходит в метаданные фрагмента, и в выдаче
    # видно «стр. 12», а не «документ целиком». Раньше страницы склеивались в один текст,
    # и page всегда был пустым.
    pages: list[tuple[int, str]] = []
    if ext == "pdf":
        pages = _pdf_pages_columns(path)
        if not pages:                           # запасной путь: старый построчный разбор
            try:
                from .doc_pipeline import pages_from_pdf
                for pi, page in enumerate(pages_from_pdf(str(path)), 1):
                    block = "\n".join(str(ln.get("text") or "") if isinstance(ln, dict) else str(ln)
                                      for ln in (page.get("lines") or []))
                    if block.strip():
                        pages.append((pi, textutil.normalize(block)))
            except Exception:                   # noqa: BLE001 — режем как обычный текст
                pages = []
        pages = [(pi, _glue_list_markers(_join_url_lines(_fix_wrap_hyphens(block))))
                 for pi, block in _strip_running_lines(pages)]
    # ссылки страницы целиком: адрес может обрываться на границе фрагмента, но на
    # странице он присутствует полностью — иначе в метаданные попадал обрывок
    page_links: dict[int, list[dict]] = {}
    manual = (_own_page_links().get(path.name) or {}) if ext == "pdf" else {}
    for pi, block in pages:
        page_links[pi] = _urls_in_text(block)
    for pi_key, urls in manual.items():
        try:
            pi = int(pi_key)
        except (TypeError, ValueError):
            continue
        for url in urls or []:
            page_links.setdefault(pi, []).append({"url": str(url), "text": ""})
    chunks: list[dict] = []
    chunk_pages: list[list[int]] = []
    if pages:
        # Сквозная нарезка по всему документу. Постраничная рвала предложения и мысли
        # на границе страницы («…excluded from decision-» | «-making and socio-…»), и
        # такие обрывки хуже ищутся векторами. Страницы склеиваются в один текст, а
        # номер страницы восстанавливается по позиции фрагмента в этом тексте.
        offsets: list[tuple[int, int]] = []
        parts: list[str] = []
        pos = 0
        for pi, block in pages:
            offsets.append((pos, pi))
            parts.append(block)
            pos += len(block) + 1
        # маркер пункта мог остаться в конце страницы — склеиваем после объединения
        full = _glue_list_markers("\n".join(parts))
        ptr = 0
        for ch in chunk_document(full, target_chars=target, hard_max=hard):
            body = ch.get("text") if isinstance(ch, dict) else str(ch)
            # «Разделы документа: …» — служебный оглавочный чанк нарезчика
            if str(body or "").startswith("Разделы документа:"):
                continue
            probe = (body or "").strip()[:80]
            found = full.find(probe, ptr) if probe else -1
            if found < 0:
                found = ptr
            begin = found
            end = found + max(1, len(body or ""))
            ptr = end
            covered = []
            for idx, (off, pno) in enumerate(offsets):
                next_off = offsets[idx + 1][0] if idx + 1 < len(offsets) else len(full)
                if off < end and next_off > begin:
                    covered.append(pno)
            page_no = covered[0] if covered else None
            if isinstance(ch, dict):
                ch["page"] = page_no
            chunks.append(ch)
            chunk_pages.append(covered)
    else:
        chunks = chunk_document(text, target_chars=target, hard_max=hard)
        chunk_pages = [[] for _ in chunks]
    _balance_sentences(chunks)
    _move_dangling_markers(chunks)
    chunks = _split_long_chunks(chunks, max_tokens=360, overlap=80)
    _overlap_chunks(chunks, overlap=80)
    title = _doc_title(path, pages)
    reg_entry = _docs_registry().get(path.name) or {}
    if reg_entry.get("title"):
        title = str(reg_entry["title"])[:180]
    author = str(reg_entry.get("authors") or "")[:200]
    src_name = item.get("name") or slug
    seen: set[str] = set()
    doc_links = collect_links(path)
    rows: list[dict] = []
    for i, ch in enumerate(chunks, 1):
        body = ch.get("text") if isinstance(ch, dict) else str(ch)
        body = textutil.normalize(body or "")
        # 20 знаков — порог «не пустое». Для PDF порог ниже (12): так сохраняются
        # короткие слайды-разделители и пункты повестки — на презентациях выпадали
        # целые страницы. Дополнительно требуем хотя бы два «настоящих» слова,
        # иначе одиночная подпись или остаток колонтитула не станет фрагментом.
        if len(body) < (12 if ext == "pdf" else 20):
            continue
        if ext == "pdf" and len([w for w in re.findall(r"[^\W\d_]{4,}", body)]) < 2:
            continue
        digest = _sha1_text(body.lower())
        if digest in seen:              # колонтитулы и повторные шапки — один раз
            continue
        seen.add(digest)
        section = _cell(ch.get("section")) if isinstance(ch, dict) else ""
        page_no = ch.get("page") if isinstance(ch, dict) else None
        # Шапка фрагмента: он должен сам говорить, откуда он. Без неё в выдаче видно
        # только «фрагм. 2» и название файла — по такому фрагменту невозможно понять,
        # какой это источник, какой раздел и какая страница.
        head = " · ".join(x for x in (
            f"«{title}»", src_name,
            f"стр. {page_no}" if page_no else "",
            f"раздел: {section}" if section else "",
        ) if x)
        row = {
            "source": slug,
            "doc_id": doc_id,
            "doc_title": title,
            "file": path.name,
            "page": page_no,
            "section": section or None,
            "chunk_no": i,
            "date_from": date,
            "author": author or None,
            "text": textutil.normalize(f"{head}\n{body}"),
            "project": item.get("project") or config.DEFAULT_PROJECT or None,
            "origin": f"источник «{src_name}»",
        }
        picked = links_for_text(doc_links, body)
        if reg_entry.get("url"):
            # ссылка из книги-реестра важнее случайных гиперссылок внутри PDF
            picked = [{"url": str(reg_entry["url"]), "text": title[:200]}] + [
                p for p in picked if p.get("url") != str(reg_entry["url"])]
            row["url"] = str(reg_entry["url"])
        # адреса, напечатанные в тексте, — тоже ссылки фрагмента.
        # Берём и адреса всей страницы: на границе фрагмента ссылка обрывается
        # («…Principles. https»), и из самого фрагмента её не восстановить.
        body = _trim_partial_url(body)
        seen_urls = {str(p.get("url")) for p in picked}
        covered = chunk_pages[i - 1] if i - 1 < len(chunk_pages) else [page_no]
        page_level = [lk for pg in covered for lk in (page_links.get(pg) or [])]
        for link in _urls_in_text(body) + page_level:
            if link["url"] in seen_urls:
                continue
            # подпись = сам адрес: подпись «название документа» у всех ссылок одинаковая
            # и в карточке не различить, куда какая ведёт
            link["text"] = link["url"][:200]
            picked.append(link)
            seen_urls.add(link["url"])
        if picked:
            row["links"] = picked[:MAX_LINKS_PER_CHUNK]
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
        key = _row_name(rec)
        doc_title = f"{title} · {sheet}" if sheet else title
        if key:
            doc_title = f"{doc_title} · {key}"
        row = {
            "source": slug,
            "doc_id": doc_id,
            "doc_title": doc_title[:180],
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
        # адреса, напечатанные в ячейках, тоже делаем ссылками фрагмента
        seen_urls = {str(p.get("url")) for p in picked}
        for link in _urls_in_text(text):
            if link["url"] in seen_urls:
                continue
            link["text"] = key[:200] or link["url"][:200]
            picked.append(link)
            seen_urls.add(link["url"])
        if picked:
            # подпись «Гиперссылка: https://…» в карточке бесполезна — ставим имя записи
            for p in picked:
                cap = (p.get("text") or "").strip().lower()
                if not cap or cap.startswith(("http://", "https://")):
                    p["text"] = key[:200]
            row["links"] = picked
            row["url"] = picked[0]["url"]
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

    # Один и тот же файл под двумя именами (повторное скачивание, копия «- копия»,
    # файл и в папке, и загруженный в базу) не индексируем дважды: содержимое
    # сравниваем по sha1. Приоритет «оставить» — файл из папки пользователя,
    # а не загруженный в kb/data/sources: папка переиндексируется всегда.
    origin_by_path = {str(f["path"]): f.get("origin") for f in files}
    seen_sha: dict[str, dict] = {}
    for p in sorted(plan, key=lambda x: 0 if origin_by_path.get(str(x["path"])) == "folder" else 1):
        sha = p.get("sha1") or ""
        if not sha:
            continue
        keeper = seen_sha.get(sha)
        if keeper is None:
            seen_sha[sha] = p
            continue
        p["status"] = "duplicate"
        p["dup_of"] = keeper["doc_id"]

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
    # копия, которая уже лежала в индексе, теперь дубль: её фрагменты снимаем
    dup_dropped: list[str] = []
    for p in plan:
        if p.get("status") != "duplicate":
            continue
        prev = manifest.get(p["doc_id"]) or {}
        if not prev:
            continue
        gone_parts.extend(prev.get("parts") or [p["doc_id"]])
        gone_files.append(p["doc_id"])
        dup_dropped.append(p["path"].name)
        try:
            jsonl_for(slug, p["doc_id"]).unlink()
        except OSError:
            pass
    if dup_dropped:
        journal(f"копии одного файла не индексируются: {', '.join(dup_dropped)}")
    journal(f"к разбору: {len(pending)}, без изменений: {len(plan) - len(pending)}, "
            f"исчезло файлов: {len(gone_files)}")

    if not pending and not gone_parts and not rebuild:
        step("done", 100, "всё уже в индексе")
        # «всё уже в индексе» — вернуть фактический объём, иначе интерфейс покажет 0
        # фрагментов у источника, где они есть
        early = {"source": slug, "files": len(files), "parsed": 0, "added": 0,
                 "removed": 0, "chunks": sum(present.values()), "skipped": len(plan),
                 "seconds": 0, "message": "изменений нет"}
        early_dups = [{"file": p["path"].name, "path": str(p["path"]), "kept": p.get("dup_of", "")}
                      for p in plan if p.get("status") == "duplicate"]
        if early_dups:
            early["duplicates"] = early_dups
        return early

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
            # переиндексация вернула автоматические doc_title: ручные названия
            # из панели накладываем снова, иначе правка «слетает» после ингеста
            doc_titles.apply(con)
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
    dups = [{"file": p["path"].name, "path": str(p["path"]), "kept": p.get("dup_of", "")}
            for p in plan if p.get("status") == "duplicate"]
    if dups:
        stats["duplicates"] = dups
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
