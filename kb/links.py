"""Связь документов базы знаний со страницами Confluence.

Строит таблицу doc_links из бронзовых данных ингеста Confluence:
  page:<page_id>   → ссылка на страницу
  file:<имя>       → ссылка на вложение (по нормализованному имени файла)
  chtz:<КОД>       → та же ссылка вложения, найденная по коду ЧТЗ в имени

Запуск: python -m kb.links [--rebuild]
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

from . import config, store

RAW = config.RAW_DIR / "confluence"
CODE_RE = re.compile(r"\b([А-ЯЁ]{2,4})[.\s_-]?(\d{2,3})\b", re.I)


def norm_name(name: str) -> str:
    """Имя файла к сравнимому виду: без расширения, регистра и разделителей."""
    name = (name or "").lower()
    name = re.sub(r"\.(docx?|xlsx?|pdf|pptx?|xls)$", "", name)
    name = re.sub(r"[\s_+\-.()]+", "", name)
    return name[:120]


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
    return None, ""


def url_for(con, hit: dict) -> str | None:
    """Ищет ссылку на первоисточник фрагмента: метаданные → страница → файл → код ЧТЗ."""
    return url_for_hit(con, hit)[0]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="links")
    ap.parse_args(argv)
    print(build_links())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
