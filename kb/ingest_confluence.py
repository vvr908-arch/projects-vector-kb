# -*- coding: utf-8 -*-
"""Ингест Confluence: страницы пространства + ссылки на вложения (файлы не скачиваются).

Настройка — профиль проекта (`project.yaml`, секция `sources.confluence`):
    sources:
      confluence:
        base_url: https://confluence.example.ru
        space: PROJ                  # или spaces: [PROJ, ARCH]
        verify_ssl: false
        auth: bearer                 # bearer (PAT) | basic (Cloud: email + token)
        token_env: CONFLUENCE_TOKEN
        email_env: CONFLUENCE_EMAIL  # только для auth: basic
        rest_prefix: /rest/api       # Cloud: /wiki/rest/api

Токен берётся из окружения/.env проекта (`project_config.secret`), а не из кода.

Пишет JSONL: <data>/raw/confluence/<space>.jsonl
Запуск: python -m kb.ingest_confluence [--limit N] [--space KEY]
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

import requests
import urllib3
from bs4 import BeautifulSoup

from . import config, links, project_config

urllib3.disable_warnings()

TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")
# путь адреса скачивания вложения: /download/attachments/<pageId>/<имя>
DOWNLOAD_PATH_RE = re.compile(r"^/download/attachments/(\d+)/([^/]+)$")


def _is_header_row(cells) -> bool:
    """Шапка — по ОФОРМЛЕНИЮ первой строки: все ячейки `th` либо все жирные.

    По числу колонок шапку не определить (двухколоночная таблица тоже имеет шапку),
    а значения первой строки, принятые за шапку, врут в метаданных.
    """
    if not cells:
        return False
    if all(c.name == "th" for c in cells):
        return True
    bold = 0
    for c in cells:
        style = (c.get("style") or "").lower()
        if c.find(["strong", "b"]) or "font-weight" in style and "bold" in style:
            bold += 1
    return bold == len(cells)


def _cell_text(cell) -> str:
    """Текст ячейки так, как он читается в Confluence.

    Дата в таблицах Confluence — это `<time datetime="2025-11-25" />`, то есть значение
    В АТРИБУТЕ: `get_text()` даёт пустоту, и строка реестра оставалась без даты
    (именно поэтому у «Видео Встреч» даты пропадали). Ячейка-вложение — макрос
    `<ri:attachment ri:filename="…">`, у которого текста нет вовсе; подписью служит имя файла.
    """
    text = WS_RE.sub(" ", cell.get_text(" ", strip=True)).strip()
    if text:
        return text
    t = cell.find("time")
    if t is not None:
        raw = (t.get("datetime") or "").strip()
        m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", raw)
        if m:
            return f"{m.group(3)}.{m.group(2)}.{m.group(1)}"
        if raw:
            return raw
    for ri in cell.find_all(re.compile(r"attachment$")):
        name = (ri.get("ri:filename") or ri.get("filename") or "").strip()
        if name:
            return name
    return text


def _norm_attach(name: str) -> str:
    """Имя вложения к сравнимому виду: без разделителей и регистра.

    В таблицах реестра макрос несёт имя файла в другом написании разделителей
    (`…_Документы_20250602.docx` против `…Документы 20250602.docx`), поэтому точное
    совпадение по имени вложения не срабатывает. Обрезку длинных имён (как в
    `links.norm_name`) здесь не делать: она схлопнула бы разные версии файла в один ключ.
    """
    return re.sub(r"[\s_+\-.()]+", "", (name or "").lower())


def attach_index(attachments: list[dict] | None) -> dict[str, str]:
    """Вложения по нормализованному имени; неоднозначные имена в индекс не идут."""
    seen: dict[str, str] = {}
    dup: set[str] = set()
    for a in attachments or []:
        title = str(a.get("title") or "")
        url = str(a.get("url") or "")
        if not title or not url:
            continue
        key = _norm_attach(title)
        if key in seen and seen[key] != url:
            dup.add(key)
        seen.setdefault(key, url)
    for key in dup:
        seen.pop(key, None)
    return seen


def _cell_links(cell, attach_map: dict, base_url: str, page_id: str,
                att_index: dict | None = None) -> list[tuple[str, str]]:
    """Все ссылки ячейки: обычные `<a href>` и макросы вложений/страниц.

    Макрос вложения разворачивается в адрес просмотра из `attachments` страницы
    (там он с версией и точным именем); если имени нет в списке — собираем типовой
    download-URL. Без этого видео и протоколы в реестре встреч не имеют адреса:
    `cell.find("a")` макрос не видит.

    `att_index` — вложения по нормализованному имени: в таблицах реестра имя файла
    часто отличается разделителями от реального (`…_Документы_20250602.docx` против
    `…Документы 20250602.docx`), точного совпадения нет, и адрес оставался адресом
    скачивания даже когда файл на странице есть.
    """
    out: list[tuple[str, str]] = []
    for a in cell.find_all("a", href=True):
        href = (a.get("href") or "").strip()
        if href.startswith("/"):
            href = base_url + href
        if href.startswith("http"):
            # «файл версии N» Confluence размечает в тексте как обычную ссылку на
            # /download/attachments/… — если это вложение есть на странице, отдаём
            # адрес просмотра: иначе клик по ячейке снова скачивает файл
            m = DOWNLOAD_PATH_RE.match(urlparse(href).path)
            if m:
                name = unquote(m.group(2))
                fresh = attach_map.get(name) or (att_index or {}).get(_norm_attach(name))
                if fresh:
                    href = fresh
            out.append((href, WS_RE.sub(" ", a.get_text(" ", strip=True)).strip()))
    for ri in cell.find_all(re.compile(r"attachment$")):
        name = (ri.get("ri:filename") or ri.get("filename") or "").strip()
        if not name:
            continue
        url = attach_map.get(name) or (att_index or {}).get(_norm_attach(name)) or (
            f"{base_url}/download/attachments/{page_id}/{quote(name)}")
        out.append((url, name))
    for pg in cell.find_all(re.compile(r"^page$")):
        title = (pg.get("ri:content-title") or "").strip()
        pid = (pg.get("ri:content-id") or "").strip()
        if pid:
            out.append((f"{base_url}/pages/viewpage.action?pageId={pid}", title))
    uniq: dict[str, tuple[str, str]] = {}
    for url, text in out:
        uniq.setdefault(url, (url, text))
    return list(uniq.values())


def page_tables(html: str, attachments: list[dict] | None = None,
                base_url: str = "", page_id: str = "") -> list[dict]:
    """Таблицы страницы в структурном виде: шапка, строки значений, ссылки ячеек.

    `plain(html)` схлопывает таблицу в строку — реестр («Дата | Тема | Протокол …»)
    превращается в кашу, где дата оторвана от своей строки (на «Видео Встреч» так
    и было: 254 записи → 10 фрагментов с обрывками). Поэтому таблицы хранятся
    структурой и нарезаются построчно: одна запись = один фрагмент.

    Ссылки собираются по ячейкам (`links`: «строка:колонка» → список адресов,
    `link_texts` — подписи): реестр встреч держит в «Видео» вложение, в «Протоколе»
    номер, а в «Транскрибации» — ссылку, и терять адрес нельзя.

    Вложенные таблицы пропускаются: их текст уже входит во внешнюю.
    """
    attach_map = {str(a.get("title") or ""): str(a.get("url") or "")
                  for a in (attachments or [])}
    att_index = attach_index(attachments)
    soup = BeautifulSoup(html or "", "lxml")
    out: list[dict] = []
    for idx, tbl in enumerate(soup.find_all("table")):
        if tbl.find_parent("table"):
            continue
        trs = tbl.find_all("tr")
        if len(trs) < 2:
            continue
        header: list[str] = []
        rows: list[list[str]] = []
        links: dict[str, list[str]] = {}
        link_texts: dict[str, list[str]] = {}
        for r_i, tr in enumerate(trs):
            cells = tr.find_all(["th", "td"])
            if not cells:
                continue
            texts, cell_links = [], []
            for cell in cells:
                texts.append(_cell_text(cell))
                cell_links.append(_cell_links(cell, attach_map, base_url, page_id, att_index))
            if r_i == 0 and _is_header_row(cells):
                header = texts
                continue
            # строка целиком из `th` ниже шапки — это подзаголовок таблицы
            # («Дата | Видео» после строки-названия раздела), а не запись реестра
            if cells and all(c.name == "th" for c in cells) and any(texts):
                continue
            if not any(texts) and not any(cell_links):
                continue                      # пустая строка реестра — не данные
            row_key = len(rows)
            for c_i, found in enumerate(cell_links):
                if not found:
                    continue
                links[f"{row_key}:{c_i}"] = [u for u, _t in found]
                link_texts[f"{row_key}:{c_i}"] = [t for _u, t in found]
            rows.append(texts)
        if rows:
            out.append({"index": idx, "header": header, "rows": rows,
                        "links": links, "link_texts": link_texts})
    return out


def _norm_tokens(value: str) -> list[str]:
    s = str(value or "").lower().replace("ё", "е")
    return [t for t in re.split(r"[^0-9a-zа-я]+", s) if len(t) >= 3]


def _file_match(value: str, attachments: list[dict], used: set[str]) -> dict | None:
    """Вложение, которое относится к строке таблицы (например, «Виды номенклатуры» →
    «Виды номенклатуры.xlsx»).

    Нужно там, где файл в таблице был оформлен не ссылкой, а просто отсутствовал:
    в старой выгрузке колонка «Файл» пустая, а имена лежат в `attachments` страницы.
    Совпадение считается по началу слов (планов ≈ Планы), неоднозначность — отказ.
    """
    words = _norm_tokens(value)
    if not words:
        return None
    scored: list[tuple[int, dict]] = []
    for a in attachments:
        title = str(a.get("title") or "")
        url = str(a.get("url") or "")
        if not title or not url or title in used:
            continue
        stem_tokens = _norm_tokens(Path(title).stem)
        score = sum(1 for w in words if any(s.startswith(w[:4]) for s in stem_tokens))
        if score:
            scored.append((score, a))
    if not scored:
        return None
    scored.sort(key=lambda x: -x[0])
    if len(scored) > 1 and scored[0][0] == scored[1][0]:
        return None                       # двое равных кандидатов — не угадываем
    return scored[0][1]


def tables_to_text(tables: list[dict], attachments: list[dict] | None = None,
                   chunk_chars: int = 1800) -> tuple[str, list[dict]]:
    """Таблицы страницы → текст «Колонка: значение · …» по строкам + ссылки.

    Страницы-списки (Концепция по НСИ, Участники проекта) не режутся построчно —
    строк меньше порога реестра, — и раньше попадали в индекс сплющенным `plain`:
    «Справочник Файл Дата Аналитик Виды номенклатуры 24.06.2025 …». Здесь та же
    строка читается с именами колонок, а файлы строки уходят в ссылки.
    """
    atts = [a for a in (attachments or []) if a.get("title") and a.get("url")]
    used: set[str] = set()
    lines: list[str] = []
    links: list[dict] = []
    for tbl in tables:
        header = [str(h or "").strip() for h in (tbl.get("header") or [])]
        tbl_links = tbl.get("links") or {}
        tbl_texts = tbl.get("link_texts") or {}
        for r_i, row in enumerate(tbl.get("rows") or []):
            parts: list[str] = []
            for c_i, cell in enumerate(row):
                name = header[c_i] if c_i < len(header) else f"колонка {c_i + 1}"
                value = (cell or "").strip()
                urls = tbl_links.get(f"{r_i}:{c_i}") or []
                texts = tbl_texts.get(f"{r_i}:{c_i}") or []
                if isinstance(urls, str):
                    urls, texts = [urls], [""]
                if not value and not urls and "файл" in name.lower():
                    match = _file_match(row[0] if row else "", atts, used)
                    if match:
                        value = str(match["title"])
                        urls = [str(match["url"])]
                        used.add(value)
                if not value and not urls:
                    continue
                parts.append(f"{name}: {value or 'ссылка'}")
                for n, url in enumerate(urls):
                    caption = (texts[n] if n < len(texts) else "") or value
                    links.append({"url": url,
                                  "text": (f"{name}: {caption}" if caption else name)[:200]})
            if parts:
                lines.append(" · ".join(parts))
    return "\n".join(lines), links


def _load_jsonl(path: Path) -> dict[str, dict]:
    """Существующая выгрузка как словарь по page_id: ингест мерджит, а не перезаписывает.

    `open("w")` на полном дампе стирает историю, если API отдал меньше страниц
    (лимит, сбой, сужение `--space`), и прогон при этом выглядит успешным.
    """
    out: dict[str, dict] = {}
    if not path.exists():
        return out
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            pid = str(rec.get("page_id") or "")
            if pid:
                out[pid] = rec
    return out


def _write_jsonl(path: Path, recs: dict[str, dict]) -> None:
    """Атомарная запись через .tmp + replace: обрыв не оставляет полуфайл."""
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        for rec in recs.values():
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    os.replace(tmp, path)


def plain(html: str) -> str:
    """Разметка страницы в плоский текст."""
    return WS_RE.sub(" ", TAG_RE.sub(" ", html or "")).strip()


def text_outside_tables(html: str) -> str:
    """Текст страницы БЕЗ таблиц: вводные абзацы, пояснения, ссылки на диск.

    В построчном режиме реестра таблицы уходят в строки, и без этого поля вводный
    текст («Видео более ранних встреч — на Яндекс Диске: …») потерялся бы совсем.
    """
    soup = BeautifulSoup(html or "", "lxml")
    for tbl in soup.find_all("table"):
        tbl.decompose()
    return WS_RE.sub(" ", soup.get_text(" ", strip=True)).strip()


def _legacy_token(conf: dict) -> str:
    """Совместимость с Windows creds.dat: DPAPI-расшифровка через PowerShell."""
    path = Path(str(conf.get("legacy_creds") or "").replace("%LOCALAPPDATA%",
                __import__("os").environ.get("LOCALAPPDATA", "")).replace("%USERPROFILE%",
                __import__("os").environ.get("USERPROFILE", ""))).expanduser()
    if not path or not path.exists() or not shutil.which("powershell"):
        return ""
    field = conf.get("legacy_field") or "CONFLUENCE_PERSONAL_TOKEN"
    ps = (f"$enc = Get-Content '{path}' -Raw | ConvertFrom-Json; "
          f"$sec = $enc.{field} | ConvertTo-SecureString; "
          f"[Runtime.InteropServices.Marshal]::PtrToStringAuto("
          f"[Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec))")
    out = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                         capture_output=True, text=True, timeout=60,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return (out.stdout or "").strip()


def auth_headers(conf: dict) -> dict:
    """Заголовки авторизации: bearer (PAT) или basic (Cloud: email + API-токен)."""
    token_env = conf.get("token_env") or "CONFLUENCE_TOKEN"
    token = project_config.secret(token_env)
    if not token:
        token = _legacy_token(conf)
    if not token:
        raise SystemExit(
            f"нет токена Confluence: задайте {token_env} в окружении или "
            f"{config.BASE}/.env (либо legacy_creds в профиле)")
    if (conf.get("auth") or "bearer").lower() == "basic":
        email = project_config.secret(conf.get("email_env") or "CONFLUENCE_EMAIL")
        if not email:
            raise SystemExit("auth: basic требует CONFLUENCE_EMAIL (email_env в профиле)")
        raw = f"{email}:{token}".encode("utf-8")
        return {"Authorization": "Basic " + base64.b64encode(raw).decode(),
                "Accept": "application/json"}
    return {"Authorization": f"Bearer {token}", "Accept": "application/json"}


def spaces_from(conf: dict, override: str = "") -> list[str]:
    if override:
        return [s.strip() for s in override.split(",") if s.strip()]
    many = conf.get("spaces") or []
    if many:
        return [str(s) for s in many]
    one = conf.get("space") or ""
    return [one] if one else []


def fetch_space(s: requests.Session, api: str, space: str, limit: int = 0) -> list[dict]:
    pages, start = [], 0
    while True:
        r = s.get(f"{api}/content", timeout=90,
                  params={"spaceKey": space, "type": "page", "limit": 100, "start": start,
                          "expand": "body.storage,version,ancestors,space"})
        if not r.ok:
            print(f"  ошибка списка страниц: {r.status_code} {r.text[:200]}", flush=True)
            break
        batch = r.json().get("results", [])
        pages.extend(batch)
        if len(batch) < 100 or (limit and len(pages) >= limit):
            break
        start += 100
    return pages[:limit] if limit else pages


def fetch_attachments(s: requests.Session, api: str, page_id: str) -> list[dict]:
    """Вложения страницы — ВСЕ, постранично.

    Confluence отдаёт максимум 200 записей на запрос, а у страниц-реестров вложений
    больше (у «Видео Встреч» — 458): без добора часть файлов не попадала в выгрузку,
    и ссылка на них оставалась адресом скачивания (id вложения неизвестен).
    """
    out: list[dict] = []
    start = 0
    while True:
        r = s.get(f"{api}/content/{page_id}/child/attachment", timeout=60,
                  params={"limit": 200, "start": start})
        if not r.ok:
            print(f"  вложения {page_id}: {r.status_code} {r.text[:160]}", flush=True)
            break
        batch = r.json().get("results", [])
        out.extend(batch)
        if len(batch) < 200:
            break
        start += 200
    return out


def _attachments_payload(s: requests.Session, api: str, base: str, pid: str,
                         page_webui: str = "") -> list[dict]:
    """Вложения страницы в виде записей выгрузки (ссылка — на просмотр, не на скачивание)."""
    page_url = base + (page_webui or "")
    out: list[dict] = []
    for a in fetch_attachments(s, api, pid):
        ext = a.get("extensions") or {}
        download = ((a.get("_links") or {}).get("download") or "")
        download_url = (base + download) if download else None
        out.append({
            "title": a.get("title"),
            "size": ext.get("fileSize"),
            "media_type": ext.get("mediaType"),
            "url": (links.view_url(page_url, pid, a.get("id"), a.get("title"))
                    or download_url),
            "download_url": download_url,
            "attachment_id": a.get("id"),
        })
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="ingest_confluence")
    ap.add_argument("--limit", type=int, default=0, help="страниц на пространство (0 — все)")
    ap.add_argument("--space", default="", help="переопределить пространство(а) через запятую")
    ap.add_argument("--out-dir", default="")
    args = ap.parse_args(argv)

    conf = project_config.source("confluence")
    base = (conf.get("base_url") or "").rstrip("/")
    if not base:
        raise SystemExit("в профиле не задан sources.confluence.base_url")
    api = base + (conf.get("rest_prefix") or "/rest/api")
    spaces = spaces_from(conf, args.space)
    if not spaces:
        raise SystemExit("в профиле не задан sources.confluence.space (или spaces)")

    s = requests.Session()
    s.verify = bool(conf.get("verify_ssl", True))
    s.headers.update(auth_headers(conf))

    out_dir = Path(args.out_dir) if args.out_dir else config.RAW_DIR / "confluence"
    out_dir.mkdir(parents=True, exist_ok=True)
    written_total = 0
    fetched_total = 0

    for space in spaces:
        pages = fetch_space(s, api, space, args.limit)
        print(f"[{space}] страниц получено: {len(pages)}", flush=True)
        out_path = out_dir / f"{space}.jsonl"
        stored = _load_jsonl(out_path)
        before = len(stored)
        space_name_fallback = str(conf.get("space_name") or space)
        written = 0
        unchanged = 0
        attachments_only = 0
        for p in pages:
            pid = p["id"]
            html = ((p.get("body") or {}).get("storage") or {}).get("value") or ""
            ver = (p.get("version") or {}).get("number")
            html_sha = hashlib.sha256(html.encode("utf-8")).hexdigest()
            old = stored.get(str(pid))
            # Неизменную страницу не разбираем заново: версия и хэш storage-разметки
            # совпали — значит текст, таблицы и предки те же, и пересчёт plain/tables
            # (самая дорогая часть шага) ничего не даёт. Вложения сравниваем отдельно:
            # они меняются без инкремента версии страницы.
            if (old and old.get("html_sha256") == html_sha
                    and old.get("version") == ver):
                atts_new = []
                try:
                    atts_new = _attachments_payload(
                        s, api, base, pid, ((p.get("_links") or {}).get("webui") or ""))
                except Exception as e:
                    print(f"  вложения {pid}: {type(e).__name__}: {e}", flush=True)
                    continue                     # старая запись целее, чем без вложений
                if atts_new == (old.get("attachments") or []):
                    unchanged += 1
                    continue
                stored[str(pid)] = dict(old, attachments=atts_new)
                attachments_only += 1
                written += 1
                continue
            atts = []
            try:
                atts = _attachments_payload(s, api, base, pid,
                                            ((p.get("_links") or {}).get("webui") or ""))
            except Exception as e:
                print(f"  вложения {pid}: {type(e).__name__}: {e}", flush=True)

            # Полная цепочка предков С id, без обрезки: глубина дерева в проекте — до 5,
            # а `[-3:]` резал корень пространства («Проект ERP») у глубоких страниц,
            # и раздел верхнего уровня терялся. id нужен, чтобы различать одноимённые
            # разделы в разных ветках.
            anc = p.get("ancestors") or []
            rec = {
                "page_id": pid,
                "title": p.get("title"),
                "space": space,
                "space_name": ((p.get("space") or {}).get("name") or space_name_fallback),
                "url": base + ((p.get("_links") or {}).get("webui") or ""),
                "version": (p.get("version") or {}).get("number"),
                "updated": (p.get("version") or {}).get("when"),
                # хэш исходной storage-разметки: по нему следующий прогон отличает
                # неизменную страницу от изменённой, не полагаясь только на номер версии
                "html_sha256": html_sha,
                "author": ((p.get("version") or {}).get("by") or {}).get("displayName"),
                "parent_id": (anc[-1].get("id") if anc else None),
                "depth": len(anc),
                "ancestors": [{"id": a.get("id"), "title": a.get("title")} for a in anc],
                "text": plain(html),
                "html_chars": len(html),
                # Таблицы структурой: из них собирается построчный режим для реестров
                # (одна строка = один фрагмент). Текст в `text` остаётся как был —
                # для обычного режима и для обратной совместимости.
                "tables": page_tables(html, atts, base, pid),
                "text_outside": text_outside_tables(html),
                "attachments": atts,
            }
            stored[str(pid)] = rec
            written += 1
            if written % 50 == 0:
                _write_jsonl(out_path, stored)      # сброс на диск: обрыв не съест прогресс
                print(f"  {written} страниц...", flush=True)
        # Файл трогаем только когда есть что записать: mtime выгрузки — это признак
        # свежести для `kb.health`, и лишняя перезапись при неизменном пространстве
        # поднимает ложный FAIL «эпизоды старее выгрузки».
        if written or len(stored) != before:
            _write_jsonl(out_path, stored)
        else:
            print(f"[{space}] файл не изменён — mtime оставлен прежним", flush=True)

        size = out_path.stat().st_size if out_path.exists() else 0
        print(f"[{space}] изменено {written} (из них только вложения: {attachments_only}), "
              f"без изменений {unchanged}, в файле {len(stored)} (было {before}) "
              f"-> {out_path} ({size / 1e6:.1f} МБ)", flush=True)
        written_total += written
        fetched_total += len(pages)

    # «ничего не записано» — признак сломанного доступа, а не того, что страницы не
    # менялись: при неизменном пространстве written_total честно равен нулю.
    if not fetched_total:
        print("ничего не получено: проверьте space, права токена и base_url", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
