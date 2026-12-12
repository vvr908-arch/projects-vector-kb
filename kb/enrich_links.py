# -*- coding: utf-8 -*-
"""Обогащение метаданных фрагментов гиперссылками (`meta_json.links`).

Зачем отдельный проход: ингест старых корпусов шёл до появления ссылок в метаданных,
а пересобирать весь индекс ради метаданных нельзя — эмбеддинги 39 тыс. фрагментов
стоят десятки минут и денег. Здесь два разных действия:

  • **метаданные** — ссылки извлекаются из текста фрагмента (и из первоисточников
    реестровых источников) и дописываются в `meta_json`; векторы не трогаются;
  • **текст** — если при повторном разборе документа текст фрагмента отличается
    (например, подпись ссылки раньше выпадала), документ переразбирается заново:
    это уже меняет текст, поэтому векторы пересчитываются (`source_ingest.ingest`).

Запуск:
    python -m kb.enrich_links --dry-run          # только отчёт
    python -m kb.enrich_links                    # обогатить метаданные
    python -m kb.enrich_links --source chtz      # один корпус
    python -m kb.enrich_links --reparse          # переразобрать источники с расхождением текста
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time

from . import config, source_ingest, source_registry, store

URL_RE = re.compile(r"(?<![\w\"'(])((?:https?://|mailto:)[^\s<>()\"']+)")
MD_RE = re.compile(r"\[([^\]\n]{1,200})\]\((https?://[^\s)]+)\)")
MAX_LINKS = 20


def _clean(url: str) -> str:
    url = (url or "").strip().rstrip(".,;:)»\"'")
    return url if url.lower().startswith(("http://", "https://", "mailto:")) else ""


def text_links(text: str) -> list[dict]:
    """Ссылки из текста фрагмента: markdown-разметка, затем голые URL."""
    out: list[dict] = []
    spans: list[tuple[int, int]] = []
    for m in MD_RE.finditer(text or ""):
        url = _clean(m.group(2))
        if url:
            out.append({"url": url, "text": re.sub(r"\s+", " ", m.group(1)).strip()[:200]})
            spans.append((m.start(), m.end()))
    for m in URL_RE.finditer(text or ""):
        if any(a <= m.start() < b for a, b in spans):
            continue
        url = _clean(m.group(1))
        if url:
            out.append({"url": url, "text": ""})
    uniq: dict[str, dict] = {}
    for link in out:
        uniq.setdefault(link["url"], link)
    return list(uniq.values())[:MAX_LINKS]


def _merge(existing: list[dict], fresh: list[dict]) -> list[dict]:
    """Объединить ссылки, сохранив уже известные подписи."""
    by_url: dict[str, dict] = {}
    for link in list(existing or []) + list(fresh or []):
        url = _clean(link.get("url") or "")
        if not url:
            continue
        old = by_url.get(url) or {}
        by_url[url] = {"url": url, "text": (old.get("text") or link.get("text") or "")[:200]}
    return list(by_url.values())[:MAX_LINKS]


def _chunk_meta(row) -> dict:
    try:
        meta = json.loads(row["meta_json"] or "{}")
        return meta if isinstance(meta, dict) else {}
    except (TypeError, ValueError):
        return {}


def enrich_all(*, source: str = "", dry_run: bool = False, reparse: bool = False,
               job=None) -> dict:
    """Пройти по фрагментам и дописать ссылки в метаданные."""
    con = store.connect()
    store.init_schema(con)
    where, params = [], []
    if source:
        where.append("source = ?")
        params.append(source)
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    rows = con.execute(
        f"SELECT id, source, doc_id, chunk_no, text, meta_json FROM chunks{clause} "
        f"ORDER BY source, id", params).fetchall()
    total = len(rows)
    touched = same = 0
    per_source: dict[str, int] = {}
    step = max(total // 20, 1)
    try:
        for i, row in enumerate(rows, 1):
            if job is not None and i % step == 0:
                job.check_cancel()
                job.step("enrich", 5 + 85 * i / max(total, 1),
                         f"фрагменты: {i}/{total}, со ссылками {touched}")
            meta = _chunk_meta(row)
            origin_url = str(meta.get("url") or "")
            links = [ln for ln in _merge(meta.get("links") or [], text_links(row["text"]))
                     if ln["url"] != origin_url]
            if not links:
                continue
            if links == (meta.get("links") or []):
                same += 1
                continue
            touched += 1
            per_source[row["source"]] = per_source.get(row["source"], 0) + 1
            if not dry_run:
                meta["links"] = links
                con.execute("UPDATE chunks SET meta_json = ? WHERE id = ?",
                            (json.dumps(meta, ensure_ascii=False), row["id"]))
        if not dry_run:
            con.commit()
            # через store.set_meta: значение в meta хранится JSON-кодированным,
            # сырая строка ломала store.get_meta (и /api/health отдавал 500)
            store.set_meta(con, links_enriched_at=time.strftime("%Y-%m-%dT%H:%M:%S"))
    finally:
        con.close()

    result = {"chunks": total, "enriched": touched, "already": same,
              "by_source": dict(sorted(per_source.items(), key=lambda kv: -kv[1])),
              "dry_run": dry_run}

    # Реестровые источники: ссылки с подписями из самих файлов; при расхождении текста —
    # документ переразбирается (меняется текст → векторы пересчитываются).
    if not source or source_registry.get(source):
        reparse_done = []
        for item in source_registry.items():
            try:
                check = source_ingest.enrich_links_for_source(
                    item["slug"], dry_run=dry_run, reparse=reparse, job=job)
            except Exception as exc:                 # noqa: BLE001 — один источник не срывает проход
                check = {"slug": item["slug"], "error": f"{type(exc).__name__}: {exc}"}
            if check.get("reparsed") or check.get("needs_reparse") or check.get("enriched"):
                reparse_done.append(check)
        if reparse_done:
            result["sources"] = reparse_done
    return result


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="enrich_links",
                                 description="Ссылки в метаданных фрагментов (meta_json.links)")
    ap.add_argument("--source", default="", help="только этот корпус (chat, email, chtz, <slug>)")
    ap.add_argument("--dry-run", action="store_true", help="только посчитать, не писать")
    ap.add_argument("--reparse", action="store_true",
                    help="переразобрать реестровые источники, где текст фрагментов разошёлся")
    args = ap.parse_args(argv)
    out = enrich_all(source=args.source, dry_run=args.dry_run, reparse=args.reparse)
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
