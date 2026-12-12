# -*- coding: utf-8 -*-
"""Шаг «ЧТЗ-вложения из Confluence»: последний .docx с «ЧТЗ» в имени → ЧТЗ_docx.

Правило отбора (задано пользователем): на каждой странице Confluence берётся вложение
`.docx`, в имени которого есть «ЧТЗ», и которое добавлено ПОСЛЕДНИМ; если такого файла
нет в `ЧТЗ_docx` — он скачивается и добавляется в корпус.

Зачем отдельный шаг: `kb.ingest_confluence` — читатель страниц, а не загрузчик. Вложения
он сохраняет только ссылками (`title/size/url/download_url/attachment_id` в
`kb/data/raw/confluence/*.jsonl`), а флаг `attachments: links_only` в профиле проекта
не читает ни один модуль — возможности скачивать вложения у конвейера просто нет.
Из-за этого новая страница ЧТЗ попадает в базу как «карточка регистрации» (~470 символов
версий и имён вложений), а текст ЧТЗ, объекты и связь с ФР не появляются, пока человек
вручную не положит docx в `ЧТЗ_docx`.

Порядок работы (соответствует ручной процедуре, ни одного нового формата не заводим):

    1. отбор и скачивание       → ЧТЗ_docx/<имя из Confluence>   (этот модуль)
    2. docx → txt               → ЧТЗ_txt/<имя>.txt              (scripts/docx2txt.py)
    3. запись в реестры         → chtz_base.json, scripts/chtz_index.json
    4. чанки ЧТЗ                → scripts/chtz_chunks.json       (scripts/build_vdb.py)
    5. карточки доработок       → kb/data/raw/project/*.jsonl    (kb.ingest_project_dor)
    6. индекс                   → ночной шаг `kb.cli build`

Шаги 2–5 включаются флагом `--rebuild` (шаг 6 — штатный ночной, вручную `kb.cli build`).

Имя файла сохраняется как в Confluence (заменяются только символы, недопустимые в
Windows): от него зависит `links.norm_name`, по которому `kb.build` привязывает к
документу дату версии вложения, и по нему же ищутся коды ЧТЗ (`codes_in_filename`).

Запуск:
    python -m kb.ingest_chtz_attachments --dry-run     # только показать план
    python -m kb.ingest_chtz_attachments --rebuild     # скачать + пересобрать реестр/чанки
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

from . import config, project_config

# Печать идёт в консоль, а в выводе есть «←» (строка «[есть] … ← страница …»). На cp1251
# консоли print падал с UnicodeEncodeError и шаг завершался «код 1» до полезной работы —
# так ночной прогон обрывался на этом шаге (03–06.12, шаги после него не выполнялись).
# Замена символа вместо исключения: смысл строки важнее точной кодировки.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(errors="replace")
    except (AttributeError, ValueError):      # pythonw (поток = None) или подмена объекта
        pass

BASE = config.BASE
RAW = config.RAW_DIR / "confluence"
DOCX_DIR = BASE / "ЧТЗ_docx"
TXT_DIR = BASE / "ЧТЗ_txt"
INDEX = BASE / "scripts/chtz_index.json"
CHTZ_BASE = project_config.path_of("1c.chtz_base") or (BASE / "chtz_base.json")
MANIFEST = config.KB_DIR / "chtz_downloaded.json"

# Вложение-ЧТЗ: имя начинается с «ЧТЗ» и это документ Word. Протоколы, замечания и
# реестры на тех же страницах — не ЧТЗ (тот же фильтр, что в kb/conf_links.py).
_TITLE_RE = re.compile(r"^ЧТЗ.*\.docx$", re.IGNORECASE)
_NOISE = re.compile(r"протокол|испытан|тестирован|замечан|реестр", re.IGNORECASE)
# `?version=3&modificationDate=1792578631607` в download_url: версия и дата вложения.
_VER_RE = re.compile(r"version=(\d+)")
_DATE_RE = re.compile(r"modificationDate=(\d{13})")
# код ЧТЗ из имени файла: `ЧТЗ_КАВ_01_ЗКП14_…` → КАВ01 (разделитель между буквами и номером)
_CODE_RE = re.compile(r"(?<![0-9А-ЯЁ])([А-ЯЁ]{2,4})[\s._-]?(\d{2,3}(?:\.\d{1,2})?)(?![0-9])")
_BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_HEAD_RE = re.compile(r"(?i)^ЧТЗ[\s._-]*")          # служебный префикс «ЧТЗ» в имени файла
_VER_RE_NAME = re.compile(r"(?i)^[вv]?\d+([._]\d+)*$")   # «v11», «в1», «1_1» — версия, не тема


def safe_name(title: str) -> str:
    """Имя вложения → безопасное имя файла (остальное сохраняем как в Confluence)."""
    name = _BAD_CHARS.sub("_", (title or "").strip())
    name = re.sub(r"\s+", " ", name).strip(" .")
    return name


def name_codes(stem: str) -> list[str]:
    """Коды из имени файла в порядке появления: `ЧТЗ_ШЛГ11_ПРВ31_x` → ['ШЛГ11', 'ПРВ31']."""
    out: list[str] = []
    for m in _CODE_RE.finditer(stem.upper()):
        code = f"{m.group(1)}{m.group(2)}"
        if code not in out:
            out.append(code)
    return out


def primary_code(title: str) -> str | None:
    """Код ЧТЗ из имени: служебный «ЧТЗ» отбрасывается, берётся первый код.

    Префикс снимается, потому что имена в Confluence пишут по-разному — `ЧТЗ_КАВ_01_…`,
    `ЧТЗ ШЛГ11 ПРВ31 …`, `ЧТЗКИВ10_ПРД71 …`; без снятия первый случай даёт `КАВ01` (верно),
    а `ЧТЗКИВ10` — код `ПРД71` вместо `КИВ10` (буква «З» из «ЧТЗ» ломает границу слова).
    """
    stem = _HEAD_RE.sub("", safe_name(title))
    codes = name_codes(stem)
    return codes[0] if codes else None


def name_parts(name: str) -> tuple[str, list[str], str]:
    """(код ЧТЗ, коды ФР, тема) из имени файла — свой разбор вместо `rebuild_json.parse_name`.

    Тот скрипт делит имя по `_` и на именах с пробелами («ЧТЗ ШЛГ11 ПРВ31 Ввод остатков…»)
    отдаёт тему пустой, а на «ЧТЗКИВ10_…» — код `ЧТЗКИВ10`; пустая тема потом роняет запись
    в ингесте (`if not topic: continue`), и скачанный ЧТЗ в реестр не попадает вовсе.
    """
    stem = re.sub(r"\.(docx?|pdf)$", "", name, flags=re.IGNORECASE)
    chtz = primary_code(name) or ""
    frs = [c for c in name_codes(_HEAD_RE.sub("", stem)) if c != chtz]
    words = [w for w in re.split(r"[_\s]+", _HEAD_RE.sub("", stem)) if w]
    words = [w for w in words if not _VER_RE_NAME.match(w) and not re.fullmatch(r"\d{6,8}", w)]
    topic = " ".join(words).strip(" -–.,")
    return chtz, frs, topic


def local_codes() -> dict[str, str]:
    """Код ЧТЗ → имя локального файла (что уже лежит в ЧТЗ_docx)."""
    out: dict[str, str] = {}
    for p in sorted(DOCX_DIR.glob("*.docx")):
        if p.name.startswith("~$") or p.name.startswith("__"):
            continue
        code = primary_code(p.name)
        if code:
            out.setdefault(code, p.name)
    return out


def page_records() -> list[dict]:
    """Страницы из выгрузки Confluence (dump читается локально, без обращений к API)."""
    pages: list[dict] = []
    for path in sorted(RAW.glob("*.jsonl")):
        with path.open(encoding="utf-8") as fh:
            for line in fh:
                if not line.strip():
                    continue
                try:
                    pages.append(json.loads(line))
                except ValueError:
                    continue
    return pages


def page_attachments(page: dict) -> list[dict]:
    atts = page.get("attachments") or []
    if isinstance(atts, str):
        try:
            atts = json.loads(atts)
        except ValueError:
            atts = []
    return atts


def candidates() -> list[dict]:
    """Все вложения-ЧТЗ из дампа: код, дата версии, номер версии, страница, вложение.

    Внутри кода берётся самое свежее (дата версии, затем номер) — это и есть «добавлен
    последним». Выбирать последнее вложение СТРАНИЦЫ нельзя: страницы бывают
    много-ЧТЗ (на одной 20–28 вложений разных ЧТЗ, например страница «ЧТЗ КАВ09 РЕГ31»
    содержит ещё и КАВ06, ААБ09, ААБ06) — правило «последний на странице» принесло бы
    чужой документ.
    """
    out: list[dict] = []
    for page in page_records():
        for att in page_attachments(page):
            title = str(att.get("title") or "").strip()
            if not _TITLE_RE.match(title) or _NOISE.search(title):
                continue
            blob = f"{att.get('download_url') or ''} {att.get('url') or ''}"
            out.append({
                "code": primary_code(title) or "",
                "name": safe_name(title),
                "date": int(m.group(1)) if (m := _DATE_RE.search(blob)) else 0,
                "version": int(m.group(1)) if (m := _VER_RE.search(blob)) else 0,
                "page": page,
                "att": att,
            })
    return out


def session():
    """Сессия Confluence — те же авторизация и SSL-настройки, что у ингеста."""
    import requests
    import urllib3

    from .ingest_confluence import auth_headers

    urllib3.disable_warnings()
    conf = project_config.source("confluence")
    s = requests.Session()
    s.verify = bool(conf.get("verify_ssl", True))
    s.headers.update(auth_headers(conf))
    return s


def download(s, att: dict, target: Path) -> tuple[bool, str]:
    """Скачать вложение в `target` атомарно. Возвращает (ок, сообщение)."""
    url = str(att.get("download_url") or att.get("url") or "")
    if not url:
        return False, "нет download_url"
    r = s.get(url, timeout=180, allow_redirects=True)
    if not r.ok:
        return False, f"HTTP {r.status_code}"
    data = r.content
    if not data.startswith(b"PK"):                 # docx — это zip
        return False, f"не docx ({len(data)} б, {data[:4]!r})"
    expect = att.get("size")
    if isinstance(expect, int) and expect and abs(len(data) - expect) > 1024:
        return False, f"размер не совпал: {len(data)} ≠ {expect}"
    tmp = target.with_suffix(target.suffix + ".part")
    tmp.write_bytes(data)
    tmp.replace(target)
    return True, f"{len(data)} б"


def upsert_registries(name: str, page_id: str, page_url: str) -> dict | None:
    """Дописать ЧТЗ в `chtz_base.json` и `scripts/chtz_index.json`.

    `scripts/rebuild_json.py` для этого НЕ годится: он собирает реестр с нуля и теряет
    `confluence_page_id`/`confluence_url`/`author`, по которым работает `update_stale.py`.
    Поэтому запись добавляется точечно, а разбор текста берётся у того же скрипта
    (`extract_text`/`find_objects`/`find_ntz_objects`), чтобы формат не разъезжался.
    """
    import sys

    sys.path.insert(0, str(BASE / "scripts"))
    import rebuild_json as rj                                  # noqa: PLC0415

    docx_path = DOCX_DIR / name
    if not docx_path.exists():
        return None
    chtz, frs, topic = name_parts(name)
    text = rj.extract_text(str(docx_path))
    entry = {
        "file": name,
        "docx_path": str(docx_path),
        "txt_path": str(TXT_DIR / (docx_path.stem + ".txt")),
        "chtz": chtz,
        "fr_codes": frs,
        "topic": topic,
        "chars": len(text),
        "objects": rj.find_objects(text),
        "ntz_objects": rj.find_ntz_objects(text),
        "external": bool(re.search(r"внешн(?:яя|ей|юю|его)", text, re.IGNORECASE)),
        "confluence_page_id": str(page_id or ""),
        "confluence_url": str(page_url or ""),
    }
    base = json.loads(CHTZ_BASE.read_text(encoding="utf-8"))
    items = base if isinstance(base, dict) else {i["file"]: i for i in base}
    pid = entry["confluence_page_id"]
    # Запись той же страницы переносим только тогда, когда её файл исчез с диска.
    # На много-ЧТЗ страницах (одна страница — десятки ЧТЗ) совпадение page_id не значит
    # «та же доработка»: так терялся КАВ01, лежащий на одной странице с КИВ10.
    old_key = next((k for k, v in items.items()
                    if str(v.get("confluence_page_id") or "") == pid), None)
    if old_key and old_key != name and not (DOCX_DIR / old_key).exists():
        old = items.pop(old_key)
        for keep in ("author", "developer", "tester"):
            if old.get(keep):
                entry[keep] = old[keep]
    items[name] = entry
    config.write_if_changed(CHTZ_BASE, json.dumps(items, ensure_ascii=False, indent=1))

    idx = json.loads(INDEX.read_text(encoding="utf-8")) if INDEX.exists() else []
    idx = [r for r in idx if str(r.get("page_id")) != pid]
    idx.append({"file": name, "chtz": chtz, "fr": (frs or [""])[0], "page_id": pid,
                "topic": topic, "docx_path": str(docx_path),
                "txt_path": entry["txt_path"]})
    config.write_if_changed(INDEX, json.dumps(idx, ensure_ascii=False, indent=1))
    return {"chtz": chtz, "fr": frs, "objects": len(entry["objects"]),
            "ntz": len(entry["ntz_objects"]), "chars": entry["chars"]}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="ingest_chtz_attachments")
    ap.add_argument("--dry-run", action="store_true", help="только показать план")
    ap.add_argument("--rebuild", action="store_true",
                    help="после скачивания: docx→txt, реестры, чанки ЧТЗ, карточки доработок")
    ap.add_argument("--page", default="", help="только эта страница (page_id)")
    ap.add_argument("--code", default="", help="только этот код ЧТЗ (через запятую)")
    ap.add_argument("--all-versions", action="store_true",
                    help="качать и тогда, когда ЧТЗ с таким кодом уже есть (добавит рядом)")
    ap.add_argument("--registries-only", action="store_true",
                    help="не качать: перезаписать реестр и пересобрать чанки по манифесту")
    a = ap.parse_args(argv)

    if a.registries_only:
        manifest = json.loads(MANIFEST.read_text(encoding="utf-8")) if MANIFEST.exists() else {}
        items = [{"name": n, "page_id": str(m.get("page_id") or ""),
                  "page_url": str(m.get("page_url") or "")}
                 for n, m in manifest.items()
                 if m.get("status") == "downloaded" and (DOCX_DIR / n).exists()]
        if not items:
            print("в манифесте нет скачанных файлов — нечего заводить в реестр")
            return 0
        return rebuild(items, skip_txt=True)

    DOCX_DIR.mkdir(parents=True, exist_ok=True)
    have = local_codes()
    only = {c.strip().upper() for c in a.code.split(",") if c.strip()}
    s = None if a.dry_run else session()
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8")) if MANIFEST.exists() else {}

    plan: list[dict] = []                            # выбранное: код → самое свежее вложение
    by_code: dict[str, dict] = {}
    no_code: list[str] = []
    for cand in candidates():
        pid = str(cand["page"].get("page_id") or "")
        if a.page and pid != a.page:
            continue
        if only and cand["code"] not in only:
            continue
        if not cand["code"]:
            no_code.append(f"{pid}: {cand['name'][:60]}")
            continue
        key = cand["code"]
        prev = by_code.get(key)
        if prev is None or (cand["date"], cand["version"]) > (prev["date"], prev["version"]):
            by_code[key] = cand
    plan = [by_code[k] for k in sorted(by_code)]

    added: list[tuple[str, dict, dict]] = []          # (имя файла, страница, вложение)
    skipped = failed = 0
    for cand in plan:
        page, att, name, code = cand["page"], cand["att"], cand["name"], cand["code"]
        target = DOCX_DIR / name
        if target.exists() and not a.all_versions:
            skipped += 1
            continue
        if code in have and not a.all_versions:
            print(f"  [есть] {code:10} локально: {have[code][:60]} ← страница "
                  f"{page.get('page_id')}, в Confluence: {name[:60]}")
            skipped += 1
            continue
        if a.dry_run:
            print(f"  [скачать] {code:10} {name[:70]} (стр. {page.get('page_id')})")
            continue
        ok, msg = download(s, att, target)
        manifest[name] = {
            "page_id": str(page.get("page_id") or ""), "page_url": str(page.get("url") or ""),
            "attachment_url": str(att.get("download_url") or ""), "code": code,
            "version": cand["version"] or None,
            "modified_ms": cand["date"] or None,
            "size": att.get("size"),
            "sha1": hashlib.sha1(target.read_bytes()).hexdigest() if ok else None,
            "status": "downloaded" if ok else "error",
            "note": msg,
        }
        if ok:
            added.append((name, page, att))
            print(f"  [OK] {code:10} {name[:60]} — {msg}")
        else:
            failed += 1
            print(f"  [ОШИБКА] {name[:60]} — {msg}")

    if not a.dry_run:
        MANIFEST.parent.mkdir(parents=True, exist_ok=True)
        config.write_if_changed(MANIFEST, json.dumps(manifest, ensure_ascii=False, indent=1))
    if no_code:
        print(f"\nбез кода ЧТЗ в имени (не добавлены, разобрать руками): {len(no_code)}")
        for line in no_code[:10]:
            print(f"  · {line}")
    print(f"\nвложений-ЧТЗ в дампе: {len(plan) + skipped + len(no_code)}; "
          f"добавлено: {len(added)}; уже в папке (пропущено): {skipped}; "
          f"ошибок: {failed}")
    if a.dry_run:
        print("--dry-run: файлы не скачаны")
        return 0

    if a.rebuild:
        items = [{"name": n, "page_id": str(p.get("page_id") or ""),
                  "page_url": str(p.get("url") or "")} for n, p, _ in added]
        if not items:
            # Файлы могли быть скачаны в предыдущем запуске: берём из манифеста те, что
            # уже лежат в папке, но ещё не заведены в реестре ЧТЗ.
            base = json.loads(CHTZ_BASE.read_text(encoding="utf-8"))
            known = {str(v.get("file")) for v in base.values()}
            items = [{"name": n, "page_id": str(m.get("page_id") or ""),
                      "page_url": str(m.get("page_url") or "")}
                     for n, m in manifest.items()
                     if m.get("status") == "downloaded" and n not in known
                     and (DOCX_DIR / n).exists()]
        if not items:
            print("нечего пересобирать: новых файлов нет")
            return 0
        return rebuild(items)
    return 0


def rebuild(items: list[dict], skip_txt: bool = False) -> int:
    """Шаги 2–5 ручной процедуры: txt → реестры → чанки ЧТЗ → карточки доработок."""
    import subprocess
    import sys

    py = sys.executable
    print("\n=== запись в реестры: chtz_base.json, scripts/chtz_index.json")
    for it in items:
        res = upsert_registries(it["name"], it["page_id"], it["page_url"])
        if res:
            print(f"  {res['chtz'] or '—':10} {it['name'][:55]} — код {res['chtz']}, "
                  f"ФР {','.join(res['fr']) or '—'}, объектов {res['objects']}, "
                  f"ТЧ {res['ntz']}, {res['chars']} симв.")
        else:
            print(f"  {it['name'][:55]} — запись не сделана (файл не найден)")

    steps = [
        # docx2txt возвращает 1, если хоть один файл не открылся (в папке годами лежат
        # битые «docx»: `…ПРД182…v12_fixed.docx` — не zip, `[Content_Types].xml` отсутствует).
        # Это не повод не заводить скачанные ЧТЗ, поэтому шаг только предупреждает.
        ("чанки ЧТЗ (chtz_chunks.json)", [py, str(BASE / "scripts/build_vdb.py")], False),
        ("карточки доработок", [py, "-m", "kb.ingest_project_dor"], False),
    ]
    if not skip_txt:
        steps.insert(0, ("docx → ЧТЗ_txt", [py, str(BASE / "scripts/docx2txt.py")], True))
    for title, cmd, tolerated in steps:
        print(f"\n=== {title}: {' '.join(cmd[-3:])}", flush=True)
        rc = subprocess.call(cmd, cwd=str(BASE))
        if rc and not tolerated:
            print(f"шаг «{title}» упал: код {rc}")
            return rc
        if rc:
            print(f"шаг «{title}»: код {rc} — продолжаю (часть файлов не обработана)")
    print("\nготово: реестр ЧТЗ, чанки и карточки доработок обновлены; "
          "индекс подхватит ночной `kb.cli build` (или запустить вручную)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
