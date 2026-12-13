"""Связь документов базы знаний со страницами Confluence.

Строит таблицу doc_links из бронзовых данных ингеста Confluence:
  page:<page_id>   → ссылка на страницу
  file:<имя>       → ссылка на вложение (по нормализованному имени файла)
  chtz:<КОД>       → та же ссылка вложения, найденная по коду ЧТЗ в имени

Ссылка на вложение — ВСЕГДА просмотр (`?preview=/<pageId>/<attachmentId>/<имя>`), а не
`/download/attachments/...`: адрес скачивания браузер встречает загрузкой файла, и клик
по «Источник» в веб-панели даёт docx на диск вместо открытой страницы. Формат адреса
согласован с заказчиком (пример — ЧТЗ ШЛГ15 СКЛ37, страница 246593784).

Запуск:
    python -m kb.links                 # пересобрать doc_links из выгрузки Confluence
    python -m kb.links --fix-chunks    # переписать ссылки в meta_json фрагментов
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

from . import config, store

RAW = config.RAW_DIR / "confluence"
CODE_RE = re.compile(r"\b([А-ЯЁ]{2,4})[.\s_-]?(\d{2,3})\b", re.I)
# адрес скачивания вложения: /download/attachments/<pageId>/<имя-файла>
DOWNLOAD_RE = re.compile(r"^/download/attachments/(\d+)/([^/]+)$")


def norm_name(name: str) -> str:
    """Имя файла к сравнимому виду: без расширения, регистра и разделителей."""
    name = (name or "").lower()
    name = re.sub(r"\.(docx?|xlsx?|pdf|pptx?|xls)$", "", name)
    name = re.sub(r"[\s_+\-.()]+", "", name)
    return name[:120]


def view_url(page_url: str, page_id, attachment_id, name: str) -> str:
    """Адрес просмотра вложения в контексте страницы: `<page>?preview=/<pid>/<aid>/<имя>`.

    Именно он открывает просмотрщик Confluence; `/download/attachments/...` отдаёт сам
    файл (`Content-Disposition`), и пользователь получает скачивание. Без id вложения
    или без адреса страницы адрес собрать нельзя — возвращаем пусто, вызывающий берёт
    адрес скачивания как раньше (лучше скачать, чем не иметь ссылки вовсе).
    """
    page_url = (page_url or "").split("?")[0].rstrip("/")
    pid, aid = str(page_id or "").strip(), str(attachment_id or "").strip()
    if not (page_url and pid and aid and name):
        return ""
    return f"{page_url}?preview=/{pid}/{aid}/{quote(name)}"


def build_links() -> dict:
    con = store.connect()
    store.init_schema(con)
    con.execute("DELETE FROM doc_links")
    pages = files = codes = 0
    if not RAW.exists():
        con.commit()
        con.close()
        return {"pages": 0, "files": 0, "codes": 0}

    for path in RAW.glob("*.jsonl"):
        with path.open(encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                url = row.get("url")
                title = row.get("title") or ""
                if url and row.get("page_id"):
                    con.execute("INSERT OR REPLACE INTO doc_links VALUES (?,?,?,?)",
                                (f"page:{row['page_id']}", url, title, "page"))
                    pages += 1
                for att in row.get("attachments") or []:
                    a_url = att.get("url")
                    a_title = att.get("title") or ""
                    if not a_url or not a_title:
                        continue
                    if re.search(r"\.(svg|png|jpe?g|gif|bmp)$", a_title, re.I):
                        continue          # картинки-скриншоты не документы
                    # просмотр вместо скачивания: id вложения уже есть в выгрузке,
                    # адрес страницы — в самой записи (page_url выше)
                    a_url = (att.get("view_url") or view_url(url, row.get("page_id"),
                                                             att.get("attachment_id"),
                                                             a_title) or a_url)
                    con.execute("INSERT OR REPLACE INTO doc_links VALUES (?,?,?,?)",
                                (f"file:{norm_name(a_title)}", a_url, a_title, "attachment"))
                    files += 1
                    for m in CODE_RE.finditer(a_title):
                        code = (m.group(1) + m.group(2)).upper()
                        con.execute("INSERT OR REPLACE INTO doc_links VALUES (?,?,?,?)",
                                    (f"chtz:{code}", a_url, a_title, "attachment"))
                        codes += 1
    con.commit()
    con.close()
    return {"pages": pages, "files": files, "codes": codes}


def preview_map() -> dict[tuple[str, str], str]:
    """Карта (page_id, имя файла) → адрес просмотра — по выгрузке Confluence."""
    out: dict[tuple[str, str], str] = {}
    if not RAW.exists():
        return out
    for path in RAW.glob("*.jsonl"):
        with path.open(encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                pid = str(row.get("page_id") or "")
                for att in row.get("attachments") or []:
                    title = str(att.get("title") or "")
                    if not (pid and title):
                        continue
                    url = att.get("view_url") or view_url(row.get("url"), pid,
                                                          att.get("attachment_id"), title)
                    if url:
                        out[(pid, title)] = url
    return out


def _swap_url(url: str, mapping: dict[tuple[str, str], str]) -> tuple[str, bool]:
    """Адрес скачивания → адрес просмотра. Возвращает (адрес, изменился ли)."""
    url = url or ""
    if "/download/attachments/" not in url:
        return url, False
    m = DOWNLOAD_RE.match(urlparse(url).path)
    if not m:
        return url, False
    fresh = mapping.get((m.group(1), unquote(m.group(2))))
    return (fresh, True) if fresh and fresh != url else (url, False)


def fix_chunk_urls(dry_run: bool = False) -> dict:
    """Переписать ссылки на вложения в meta_json фрагментов: скачивание → просмотр.

    Ингест старых корпусов писал в метаданные адрес скачивания, и вся выдача по страницам
    Confluence отдавала файл на диск. Тексты фрагментов не меняются, поэтому векторы
    пересчитывать не нужно: правится только meta_json (`url`, `urls`, `links`).
    """
    mapping = preview_map()
    con = store.connect()
    store.init_schema(con)
    rows = con.execute("SELECT id, meta_json FROM chunks "
                       "WHERE meta_json LIKE '%/download/attachments/%'").fetchall()
    changed = urls_fixed = 0
    try:
        for row in rows:
            try:
                meta = json.loads(row["meta_json"] or "{}")
            except (TypeError, ValueError):
                continue
            if not isinstance(meta, dict):
                continue
            touched = False
            fresh, hit = _swap_url(str(meta.get("url") or ""), mapping)
            if hit:
                meta["url"] = fresh
                touched = True
                urls_fixed += 1
            if isinstance(meta.get("urls"), dict):
                for key, value in list(meta["urls"].items()):
                    fresh, hit = _swap_url(str(value or ""), mapping)
                    if hit:
                        meta["urls"][key] = fresh
                        touched = True
                        urls_fixed += 1
            if isinstance(meta.get("links"), list):
                for link in meta["links"]:
                    if isinstance(link, dict):
                        fresh, hit = _swap_url(str(link.get("url") or ""), mapping)
                        if hit:
                            link["url"] = fresh
                            touched = True
                            urls_fixed += 1
            if not touched:
                continue
            changed += 1
            if not dry_run:
                con.execute("UPDATE chunks SET meta_json = ? WHERE id = ?",
                            (json.dumps(meta, ensure_ascii=False), row["id"]))
        if not dry_run:
            con.commit()
    finally:
        con.close()
    return {"chunks": len(rows), "changed": changed, "urls": urls_fixed,
            "preview_pairs": len(mapping), "dry_run": dry_run}


def url_for_hit(con, hit: dict) -> tuple[str | None, str]:
    """Ссылка на первоисточник фрагмента и её вид.

    Вид важен вызывающему: `meta` — URL из метаданных (письмо, запись встречи),
    `page` — страница Confluence, `file` — вложение по имени файла, `chtz` — вложение
    по коду ЧТЗ, `registry` — подмена «Реестром ТЗ», когда страницы самой ЧТЗ нет:
    такую ссылку нельзя выдавать за источник, её надо помечать.
    """
    try:
        meta = json.loads(hit.get("meta_json") or "{}")
    except (TypeError, ValueError):
        meta = {}
    if meta.get("url"):
        return meta["url"], "meta"
    candidates = []
    if hit.get("doc_id"):
        candidates.append(("page", "page:", str(hit["doc_id"])))
    if meta.get("file"):
        candidates.append(("file", "file:", norm_name(meta["file"])))
    if hit.get("chtz"):
        candidates.append(("chtz", "chtz:", str(hit["chtz"]).upper()))
    for kind, prefix, value in candidates:
        if value.startswith("file:"):
            value = value[len("file:"):]
        row = con.execute("SELECT url FROM doc_links WHERE key=?",
                          (prefix + value,)).fetchone()
        if row:
            return row[0], kind
    # для ЧТЗ ссылки на саму страницу может не быть — даём реестр ТЗ, где они лежат
    if hit.get("chtz"):
        row = con.execute(
            "SELECT url FROM doc_links WHERE title LIKE '%Реестр технических заданий%' LIMIT 1"
        ).fetchone()
        if row:
            return row[0], "registry"
    # книга-реестр источников: адрес файла документа живёт в Excel, а не в самом
    # документе. Проход `kb.ref_links --apply` обычно уже вписал его в meta_json,
    # здесь — фолбэк для документов, добавленных после прохода.
    try:
        from . import ref_links
        book_url = ref_links.url_for(meta.get("file"), hit.get("doc_title"))
    except Exception:                                  # noqa: BLE001 — нет openpyxl/книги
        book_url = None
    if book_url:
        return book_url, "book"
    return None, ""


def url_for(con, hit: dict) -> str | None:
    """Ищет ссылку на первоисточник фрагмента: метаданные → страница → файл → код ЧТЗ."""
    return url_for_hit(con, hit)[0]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="links")
    ap.add_argument("--fix-chunks", action="store_true",
                    help="переписать ссылки на вложения в meta_json фрагментов (скачивание → просмотр)")
    ap.add_argument("--dry-run", action="store_true", help="не писать, только посчитать")
    args = ap.parse_args(argv)
    if args.fix_chunks:
        print(json.dumps(fix_chunk_urls(dry_run=args.dry_run), ensure_ascii=False))
        return 0
    print(build_links())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
