# -*- coding: utf-8 -*-
"""Ссылки на первоисточники из книги-реестра (Excel).

Зачем отдельный модуль: ссылка на файл документа живёт не в самом документе, а в
общем реестре — там же, где классификация источников. Индекс собирался без этой
связи, и в выдаче имя документа было текстом: кликнуть и открыть первоисточник
было нельзя. Пересобирать индекс ради ссылок дорого (десятки тысяч фрагментов),
поэтому связь «документ → адрес» читается из реестра и подставляется на лету —
при выдаче поиска, в ответе синтеза и в Telegram-боте.

Раскладка:

    project.yaml → links.registries[]   какие книги-реестры читать и какие в них листы
    kb/data/ref_links.json              кэш разбора (пересобирается по mtime/размеру)

Колонки ищутся по названиям с синонимами, поэтому новый реестр с шапкой
«Название / Гиперссылка» или «title / url / file_path» подключается одной записью
в профиле — без правки кода.

Сопоставление с документом базы идёт по трём ключам, от точного к мягкому:

    1. имя файла (`meta.file`) — основной путь: в реестре есть колонка с путём/именем;
    2. имя файла без расширения (редко, но встречается другой регистр/дефисы);
    3. название документа — когда имена файлов в реестре и в корпусе разошлись.

Документов, которых в реестре нет, это не касается: у них ссылки не будет, и
подставлять «похожую» строку нельзя — лучше пусто, чем чужая ссылка.
"""
from __future__ import annotations

import html as _html
import json
import os
import re
import time
from pathlib import Path

from . import config, project_config

CACHE_VERSION = 2
CACHE_PATH: Path = config.KB_DIR / "ref_links.json"
TTL_S = 10.0                 # как часто проверять, не изменилась ли книга-реестр
_MEM: dict = {}              # кэш в памяти процесса: {"data": ..., "checked": monotonic}

# Синонимы шапок: первое совпадение выигрывает. Регистр и лишние пробелы не важны.
TITLE_COLS = ("название", "title", "report_title", "наименование", "name", "документ")
URL_COLS = ("гиперссылка", "ссылка", "url", "link", "hyperlink")
FILE_COLS = ("pdf", "file_path", "файл", "path", "file", "путь")

_ALNUM = re.compile(r"[^0-9a-zа-я]+")
_HTTP_RE = re.compile(r"^https?://", re.I)


def _norm(value: str) -> str:
    """Сравнимый вид строки: без регистра, ё→е, без разделителей и пунктуации."""
    text = str(value or "").strip().lower().replace("ё", "е")
    return _ALNUM.sub("", text)


def _basename(value: str) -> str:
    text = str(value or "").strip().replace("\\", "/")
    return text.rsplit("/", 1)[-1]


def registries() -> list[dict]:
    """Книги-реестры из профиля (`links.registries`). Пустой список — ссылок нет."""
    conf = project_config.get("links.registries", None)
    out: list[dict] = []
    if not isinstance(conf, list):
        return out
    for item in conf:
        if not isinstance(item, dict):
            continue
        path = str(item.get("path") or "").strip()
        if not path:
            continue
        sheets = item.get("sheets") or item.get("sheet") or []
        if isinstance(sheets, str):
            sheets = [sheets]
        out.append({"path": path,
                    "project": str(item.get("project") or "").strip(),
                    "sheets": [str(s).strip() for s in sheets if str(s).strip()]})
    return out


def _header_index(header: list[str], names: tuple[str, ...]) -> int | None:
    low = [str(h or "").strip().lower() for h in header]
    for name in names:
        for i, cell in enumerate(low):
            if cell == name:
                return i
    # шапка с уточнением в скобках: «Методы (только отчёты)», «PDF-файл»
    for name in names:
        for i, cell in enumerate(low):
            if cell.startswith(name) or name in cell:
                return i
    return None


def _cell_url(cell, value) -> str:
    """Адрес из ячейки: значение, а если оно пустое — цель гиперссылки Excel."""
    text = str(value or "").strip()
    if _HTTP_RE.match(text):
        return text
    try:
        link = getattr(cell, "hyperlink", None)
        target = getattr(link, "target", "") if link is not None else ""
    except Exception:                                   # noqa: BLE001 — битая ссылка Excel
        target = ""
    target = str(target or "").strip()
    return target if _HTTP_RE.match(target) else ""


def _read_book(path: str, sheets: list[str]) -> tuple[dict, dict, list[dict], str]:
    """Один реестр → (по файлу, по названию, пары «название/адрес», ошибка).

    Читается без pandas: openpyxl уже есть в окружении проекта, а реестры небольшие.
    Для каждой строки берётся только адрес, начинающийся с http(s): в колонке ссылок
    попадаются пометки «нет», почта и локальные пути — они не годятся как гиперссылка.
    """
    by_file: dict[str, str] = {}
    by_title: dict[str, str] = {}
    pairs: list[dict] = []
    try:
        import openpyxl
    except ImportError:
        return by_file, by_title, pairs, "openpyxl не установлен"
    if not os.path.exists(path):
        return by_file, by_title, pairs, "файл реестра не найден"
    try:
        wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
    except Exception as exc:                            # noqa: BLE001 — занят Excel, битый xlsx
        return by_file, by_title, pairs, f"{type(exc).__name__}: {exc}"
    try:
        names = [n for n in sheets if n in wb.sheetnames] or list(wb.sheetnames)
        for name in names:
            ws = wb[name]
            rows = ws.iter_rows(values_only=False)
            try:
                head_cells = next(rows)
            except StopIteration:
                continue
            header = [c.value for c in head_cells]
            i_title = _header_index(header, TITLE_COLS)
            i_url = _header_index(header, URL_COLS)
            i_file = _header_index(header, FILE_COLS)
            if i_url is None:
                continue                    # лист без колонки ссылок — не реестр источников
            for row in rows:
                if i_url >= len(row):
                    continue
                url = _cell_url(row[i_url], row[i_url].value)
                if not url:
                    continue
                title = ""
                if i_title is not None and i_title < len(row):
                    title = str(row[i_title].value or "").strip()
                fname = ""
                if i_file is not None and i_file < len(row):
                    fname = _basename(row[i_file].value)
                if fname:
                    by_file.setdefault(_norm(fname), url)
                    stem = os.path.splitext(fname)[0]
                    by_file.setdefault(_norm(stem), url)
                if title:
                    by_title.setdefault(_norm(title), url)
                    pairs.append({"title": title, "url": url,
                                  "file": fname, "sheet": name})
    finally:
        try:
            wb.close()
        except Exception:                               # noqa: BLE001
            pass
    return by_file, by_title, pairs, ""


def _stamps() -> list[dict]:
    out = []
    for reg in registries():
        try:
            st = os.stat(reg["path"])
            out.append({"path": reg["path"], "mtime": int(st.st_mtime), "size": st.st_size})
        except OSError:
            out.append({"path": reg["path"], "mtime": 0, "size": 0})
    return out


def load(force: bool = False) -> dict:
    """Кэш реестров: перечитывается, только если книга изменилась.

    Kэш держит память процесса панели/бота: чтение xlsx на каждый фрагмент выдачи
    было бы заметно медленнее самого поиска. Проверка «книга изменилась» — тоже
    не бесплатная (stat двух файлов), поэтому она идёт не чаще раза в TTL секунд.
    """
    global _MEM
    now = time.monotonic()
    if not force and _MEM.get("data") and now - _MEM.get("checked", 0) < TTL_S:
        return _MEM["data"]
    stamps = _stamps()
    want = {"version": CACHE_VERSION, "built": "", "sources": stamps,
            "by_file": {}, "by_title": {}, "pairs": []}
    if not force:
        cached = None
        try:
            cached = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cached = None
        if (cached and cached.get("version") == CACHE_VERSION
                and cached.get("sources") == stamps):
            _MEM = {"data": cached, "checked": now}
            return cached
    by_file: dict[str, str] = {}
    by_title: dict[str, str] = {}
    pairs: list[dict] = []
    errors: list[str] = []
    for reg in registries():
        f1, t1, p1, err = _read_book(reg["path"], reg["sheets"])
        if err:
            errors.append(f"{_basename(reg['path'])}: {err}")
        for key, url in f1.items():
            by_file.setdefault(key, url)
        for key, url in t1.items():
            by_title.setdefault(key, url)
        pairs.extend(p1)
    want.update({"by_file": by_file, "by_title": by_title, "pairs": pairs,
                 "built": time.strftime("%Y-%m-%dT%H:%M:%S"), "errors": errors})
    try:
        CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        CACHE_PATH.write_text(json.dumps(want, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass                                            # кэш — удобство, не условие работы
    _MEM = {"data": want, "checked": time.monotonic()}
    return want


def url_for(file: str | None = None, title: str | None = None) -> str | None:
    """Адрес первоисточника по имени файла или названию документа."""
    data = load()
    for value in (file, title):
        if not value:
            continue
        key = _norm(_basename(value)) or _norm(value)
        if key and key in data["by_file"]:
            return data["by_file"][key]
        stem = os.path.splitext(_basename(str(value)))[0]
        key = _norm(stem)
        if key and key in data["by_file"]:
            return data["by_file"][key]
    if title:
        key = _norm(title)
        if key and key in data["by_title"]:
            return data["by_title"][key]
    return None


# ─── линкификация текста ответа ───────────────────────────────────────────────
# Ответ модели называет документы словами («Aid Delivery Methods: Project Cycle
# Management Guidelines»), а не файлами. Сопоставляем названия из реестра и метки
# групп с текстом ответа и оборачиваем найденное в ссылку.

MIN_ALIAS = 22          # короче — слишком много ложных совпадений в обычном тексте
MAX_LINKED = 12         # больше ссылок в одном ответе только мешает читать


def doc_pairs(groups: list[dict] | None) -> list[dict]:
    """Пары «название → адрес» для документов текущей выдачи.

    `groups` — группы фрагментов из `ask.group_hits` (там уже есть `url`,
    подставленный `links.url_for`). Метка группы содержит «, стр. N» и
    « · N фрагм.» — из неё берётся только название.
    """
    out: list[dict] = []
    for g in groups or []:
        first = g.get("first") or {}
        url = g.get("url")
        title = str(first.get("doc_title") or "").strip()
        label = str(g.get("label") or "")
        label = re.sub(r",\s*стр\..*$", "", label)
        label = re.sub(r"\s*·\s*\d+\s*фрагм\.?$", "", label).strip()
        if not url:
            url = url_for(first.get("file"), title)
        if not url:
            continue
        aliases: list[str] = []

        def push(value: str) -> None:
            value = re.sub(r"\s+", " ", str(value or "")).strip()
            if len(value) >= MIN_ALIAS and value not in aliases:
                aliases.append(value)

        push(label)
        push(title)
        # у построчных фрагментов реестра заголовок склеен: «<книга> · <лист> · <строка>»;
        # модель называет саму строку, без служебного префикса
        if " · " in title:
            push(title.rsplit(" · ", 1)[-1])
        # название из реестра: оно записано так, как его пишет человек. Для книги-реестра
        # файл — сама книга, и подстановка «первой попавшейся» строки была бы неверной.
        fname = str(first.get("file") or "")
        if fname and not fname.lower().endswith((".xlsx", ".xls", ".csv")):
            key = _norm(_basename(fname))
            for pair in load()["pairs"]:
                if pair.get("file") and _norm(_basename(pair["file"])) == key:
                    push(pair["title"])
                    break
        if aliases:
            out.append({"url": url, "aliases": aliases})
    return out


def linkify(text: str, pairs: list[dict], *, html: bool = False,
            limit: int = MAX_LINKED) -> str:
    """Обернуть упоминания документов ссылками: markdown (панель) или `<a>` (бот).

    Работает без регулярных выражений по всему тексту: алиасы сортируются по
    длине, каждый ищется как подстрока без учёта регистра, занятые диапазоны
    помечаются — иначе короткое название внутри длинного дало бы вложенные ссылки.
    """
    if not text or not pairs:
        return text
    items = []
    for pair in pairs:
        for alias in pair.get("aliases") or []:
            alias = str(alias).strip()
            if len(alias) >= MIN_ALIAS and not any(ch in alias for ch in "[]()<>"):
                items.append((alias, pair["url"]))
    items.sort(key=lambda it: -len(it[0]))
    taken: list[tuple[int, int]] = []
    out = text
    done = 0
    for alias, url in items:
        if done >= limit:
            break
        needle = _html.escape(alias, quote=False) if html else alias
        low_out = out.lower()
        low_needle = needle.lower()
        start = 0
        while done < limit:
            pos = low_out.find(low_needle, start)
            if pos < 0:
                break
            end = pos + len(needle)
            if any(a < end and pos < b for a, b in taken):
                start = pos + 1
                continue
            shown = out[pos:end]
            # проверка границ: «Тheory of Change» не должна находиться внутри слова
            before = out[pos - 1] if pos > 0 else " "
            after = out[end] if end < len(out) else " "
            if (before.isalnum() or after.isalnum()) and not html:
                start = pos + 1
                continue
            if html:
                href = _html.escape(url, quote=True)
                repl = f'<a href="{href}" target="_blank" rel="noopener">{shown}</a>'
            else:
                repl = f"[{shown}]({url})"
            out = out[:pos] + repl + out[end:]
            delta = len(repl) - (end - pos)
            taken = [(a, b + delta) if a >= end else (a, b) for a, b in taken]
            taken.append((pos, end + delta))
            low_out = out.lower()
            done += 1
            start = end + delta
    return out


CITE_RE = re.compile(r"\[S\d+[^\]]{0,40}\]")


def linkify_cites(text: str, groups: list[dict] | None, *, html: bool = False) -> str:
    """Метки [S1]…[Sn] в тексте ответа → ссылки на файлы этих источников.

    Номер метки — позиция группы в выдаче (так же нумерует `ask._context`).
    Источник без адреса (нет записи в книге-реестре) остаётся текстом: подставлять
    чужую ссылку нельзя.
    """
    if not text or not groups:
        return text
    urls = {}
    for i, g in enumerate(groups, 1):
        url = g.get("url")
        if url:
            urls[i] = url
    if not urls:
        return text

    def one(n: int) -> str:
        url = urls.get(n)
        if not url:
            return f"[S{n}]"
        if html:
            # Telegram HTML: только href (лишние атрибуты ломают parse_mode=HTML)
            return f'<a href="{_html.escape(url, quote=True)}">S{n}</a>'
        return f"[S{n}]({url})"

    def repl(m: re.Match) -> str:
        nums = [int(x) for x in re.findall(r"S(\d+)", m.group(0))]
        if not nums:
            return m.group(0)
        return ", ".join(one(n) for n in nums)

    return CITE_RE.sub(repl, text)


def linkify_answer(text: str, groups: list[dict] | None, *, html: bool = False) -> str:
    """Разметить упоминания документов в тексте ответа ссылками.

    `html=True` — текст уже прошёл `html.escape` (Telegram); `False` — markdown
    для веб-панели (`renderRich` понимает `[текст](адрес)`).
    Выключатель — `links.linkify_answer` в профиле.
    """
    if not text or not groups:
        return text
    if not project_config.get("links.linkify_answer", True):
        return text
    try:
        text = linkify(text, doc_pairs(groups), html=html)
        return linkify_cites(text, groups, html=html)
    except Exception:                                  # noqa: BLE001 — разметка не срывает ответ
        return text


def status() -> dict:
    """Короткая сводка для диагностики: сколько записей, когда собрано."""
    data = load()
    return {"registries": [r["path"] for r in registries()],
            "files": len(data.get("by_file") or {}),
            "titles": len(data.get("by_title") or {}),
            "pairs": len(data.get("pairs") or []),
            "built": data.get("built"), "errors": data.get("errors") or []}


# ─── разовый проход: адрес реестра → meta_json документа ─────────────────────

def apply(*, dry_run: bool = False, force: bool = False, job=None) -> dict:
    """Вписать адрес из реестра в метаданные документов (`meta_json.url`).

    Зачем: `links.url_for_hit` смотрит `meta.url` первым, поэтому после прохода
    ссылка есть в любой выдаче без чтения Excel. Векторы не пересчитываются —
    меняется только `meta_json` (индекс от этого не рассыпается).

    Правила:
      • существующий `meta.url` не перезаписывается (у документов-реестров там
        адрес конкретной строки, а не файла);
      • документ без записи в реестре остаётся без ссылки;
      • `force` пересчитывает и те документы, у которых url уже стоит, но взят
        из реестра (`url_from` = ref_links) — нужно после правки книги.
    """
    from . import store
    data = load(force=True)
    con = store.connect()
    store.init_schema(con)
    rows = con.execute("SELECT doc_id, source, meta_json, COUNT(*) AS n "
                       "FROM chunks GROUP BY doc_id").fetchall()
    total = len(rows)
    matched = skipped = 0
    per_source: dict[str, int] = {}
    samples: list[dict] = []
    changed: list[dict] = []
    step = max(total // 20, 1)
    try:
        for i, row in enumerate(rows, 1):
            if job is not None and i % step == 0:
                job.check_cancel()
                job.step("ref_links", 5 + 90 * i / max(total, 1),
                         f"документы: {i}/{total}, со ссылкой {matched}")
            try:
                meta = json.loads(row["meta_json"] or "{}")
            except (TypeError, ValueError):
                meta = {}
            has_url = str(meta.get("url") or "").startswith("http")
            if has_url and not (force and meta.get("url_from") == "ref_links"):
                skipped += 1
                continue
            url = url_for(meta.get("file"), row["doc_id"].split("/")[-1])
            if not url and not meta.get("file"):
                url = url_for(None, meta.get("doc_title"))
            if not url:
                skipped += 1
                continue
            matched += 1
            per_source[row["source"]] = per_source.get(row["source"], 0) + 1
            changed.append({"doc_id": row["doc_id"], "url": url})
            if len(samples) < 12:
                samples.append({"doc_id": row["doc_id"], "source": row["source"],
                                "chunks": row["n"], "url": url})
            if dry_run:
                continue
            con.execute(
                "UPDATE chunks SET meta_json = json_set(meta_json, '$.url', ?, "
                "'$.url_from', 'ref_links') WHERE doc_id = ?",
                (url, row["doc_id"]))
        if not dry_run:
            con.commit()
            store.set_meta(con, reflinks_applied_at=time.strftime("%Y-%m-%dT%H:%M:%S"),
                           reflinks_registries=[r["path"] for r in registries()])
            # журнал изменений: по нему можно откатить проход (--revert), не гадая,
            # у каких документов url был своим до него
            try:
                (config.KB_DIR / "ref_links_applied.json").write_text(
                    json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                                "changed": changed}, ensure_ascii=False), encoding="utf-8")
            except OSError:
                pass
    finally:
        con.close()
    return {"documents": total, "linked": matched, "skipped": skipped,
            "by_source": dict(sorted(per_source.items(), key=lambda kv: -kv[1])),
            "samples": samples, "dry_run": dry_run,
            "registry": status()}


def revert() -> dict:
    """Снять ссылки, вписанные проходом `apply` (по журналу изменений)."""
    from . import store
    path = config.KB_DIR / "ref_links_applied.json"
    try:
        journal = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"reverted": 0, "error": "журнал не найден: kb/data/ref_links_applied.json"}
    con = store.connect()
    try:
        for item in journal.get("changed") or []:
            con.execute(
                "UPDATE chunks SET meta_json = json_remove(meta_json, '$.url', '$.url_from') "
                "WHERE doc_id = ? AND json_extract(meta_json, '$.url_from') = 'ref_links'",
                (item["doc_id"],))
        con.commit()
    finally:
        con.close()
    try:
        path.unlink()
    except OSError:
        pass
    return {"reverted": len(journal.get("changed") or [])}


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="ref_links",
                                 description="Ссылки на первоисточники из книги-реестра")
    ap.add_argument("--apply", action="store_true",
                    help="вписать адреса реестра в meta_json документов")
    ap.add_argument("--dry-run", action="store_true", help="показать, что будет сделано")
    ap.add_argument("--force", action="store_true", help="перезаписать ссылки, взятые из реестра")
    ap.add_argument("--status", action="store_true", help="показать содержимое кэша реестров")
    ap.add_argument("--revert", action="store_true", help="снять ссылки, вписанные проходом --apply")
    args = ap.parse_args(argv)
    if args.revert:
        out = revert()
    elif args.apply or args.dry_run:
        out = apply(dry_run=args.dry_run, force=args.force)
    else:
        out = status()
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
