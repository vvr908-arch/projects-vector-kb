"""Ссылки на страницы ЧТЗ в Confluence по коду.

В JSON ЧТЗ (scripts/chtz_chunks.json) ссылок нет — только код, тема и имя файла.
Поэтому адреса страниц берутся из Confluence поиском по коду и пишутся в doc_links:
    chtz:<КОД> -> страница ЧТЗ (приоритетнее вложения)

Запуск: python -m kb.conf_links [--limit N]
"""
from __future__ import annotations

import argparse
import json
import re
import time
from pathlib import Path

import requests
import urllib3

from . import project_config, store

urllib3.disable_warnings()

_CONF = project_config.source("confluence")
BASE = (_CONF.get("base_url") or "").rstrip("/")
SPACE = _CONF.get("space") or ""
PROJECT = project_config.home()
NOISE = re.compile(r"протокол|испытан|тестирован|замечан|реестр", re.I)


def session() -> requests.Session:
    from .ingest_confluence import auth_headers
    s = requests.Session()
    s.verify = bool(_conf.get("verify_ssl", True))
    s.headers.update(auth_headers(_CONF))
    return s


def chtz_codes() -> list[str]:
    raw = PROJECT / "scripts/chtz_chunks.json"
    codes = set()
    if raw.exists():
        for chunk in json.loads(raw.read_text(encoding="utf-8")):
            code = (chunk.get("meta") or {}).get("chtz")
            if code:
                codes.add(str(code).upper())
    return sorted(codes)


def find_page(s: requests.Session, code: str) -> dict | None:
    api = BASE + (_CONF.get("rest_prefix") or "/rest/api")
    r = s.get(f"{api}/content/search", timeout=60, params={
        "cql": f'space={SPACE} and title~"{code}"',
        "limit": 10, "expand": "version",
    })
    if not r.ok:
        return None
    best, best_score = None, -1
    prefix = f"ЧТЗ {code}".upper()
    for item in r.json().get("results", []):
        title = item.get("title") or ""
        up = title.upper()
        if NOISE.search(title) or code.upper() not in up:
            continue
        webui = (item.get("_links") or {}).get("webui")
        if not webui:
            continue
        score = 0
        if up.startswith(prefix):
            score += 3
        if "согласован" not in title.lower():
            score += 2
        if up.startswith("ЧТЗ"):
            score += 1
        if score > best_score:
            best, best_score = {"id": str(item["id"]), "title": title,
                                "url": BASE + webui}, score
    return best


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="conf_links")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args(argv)

    codes = chtz_codes()
    if args.limit:
        codes = codes[: args.limit]
    s = session()
    con = store.connect()
    store.init_schema(con)

    found = missing = 0
    for code in codes:
        page = find_page(s, code)
        if not page:
            missing += 1
            continue
        con.execute("INSERT OR REPLACE INTO doc_links VALUES (?,?,?,?)",
                    (f"chtz:{code}", page["url"], page["title"], "chtz_page"))
        found += 1
        print(f"{code}: {page['title'][:70]}")
        time.sleep(0.15)
    con.commit()
    total = con.execute("SELECT COUNT(*) FROM doc_links WHERE kind='chtz_page'").fetchone()[0]
    con.close()
    print(f"\nнайдено страниц ЧТЗ: {found}, не найдено: {missing}, в базе ссылок: {total}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
