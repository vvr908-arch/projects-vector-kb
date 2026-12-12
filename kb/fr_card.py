# -*- coding: utf-8 -*-
"""Карточка «ФТ → ФР → ЧТЗ → обсуждения» по коду требования.

Используется ботом (/fr <код> и авто-режим при кодах в вопросе) и CLI (kb.cli fr <код>).
Ответ детерминированный: а) запись реестра ФР из мастер-файла, б) наличие ЧТЗ,
в) обсуждения (Telegram, почта, встречи, БИТ.Линк), где код упоминается.
"""
from __future__ import annotations

import html
import json
import re

from . import config, links, metadata, project_config, store

CODE_RE = re.compile(r"\b([А-ЯЁA-Z]{2,4})[.\s_-]?(\d{1,3})(?:[._](\d{1,2}))?\b")

DISCUSSION_ORIGINS = ("Telegram", "Почта (внутренняя)", "Почта (заказчик)", "БИТ.Линк",
                      "Демонстрация моделирования", "Q&A по сквозному примеру", "Confluence")

# латинские двойники кодов (PDF/OCR иногда ломает кириллицу)
LAT2CYR = str.maketrans("ABEKMHOPCTXУZ", "АВЕКМНОРСТХУЗ")


def norm_code(raw: str) -> str:
    """ПРД 43 / прд-43 / ПРД.43 -> ПРД43."""
    text = (raw or "").strip().upper().translate(LAT2CYR)
    m = CODE_RE.search(text)
    if not m:
        return ""
    # ведущие нули значимы: СКЛ03 ≠ СКЛ3 (коды проекта пишутся двузначными)
    digits = m.group(2)
    if len(digits) == 1:
        digits = "0" + digits
    code = f"{m.group(1)}{digits}"
    if m.group(3):
        sub = m.group(3)
        code += f".{sub if len(sub) > 1 else '0' + sub}"
    return code


def codes_in(text: str) -> list[str]:
    out = []
    for m in CODE_RE.finditer((text or "").upper()):
        digits = m.group(2) if len(m.group(2)) > 1 else "0" + m.group(2)
        code = f"{m.group(1)}{digits}" + (f".{m.group(3)}" if m.group(3) else "")
        if code not in out:
            out.append(code)
    return out


def _field(text: str, name: str) -> str:
    """Значение поля из текста фрагмента вида «Поле: значение» — построчно или через « | ».

    Запись реестра пишется полями с новой строки (без «|»), но старые фрагменты и
    другие источники ещё держат « | » — принимаем оба разделителя.

    ВАЖНО: {{2,60}} в шаблоне — f-строка иначе превращает {2,60} в кортеж (2, 60)
    и регулярка молча ломается (значение уезжает до конца строки).
    """
    m = re.search(rf"(?:^|\| |\n|\. ){re.escape(name)}: (.*?)"
                  rf"(?=(?: \| |\n)[А-ЯЁ][^|:\n]{{2,60}}: |\Z)", text, re.S)
    return (m.group(1) if m else "").strip()


def master_record(con, code: str) -> dict | None:
    """Запись реестра ФР из мастер-файла по коду ФР/ФТ."""
    base = code.split(".")[0]
    rows = con.execute(
        "SELECT id, doc_title, text, fr_codes, ft_codes, origin, meta_json FROM chunks "
        "WHERE (source = 'master' OR origin LIKE '%мастер%') AND (fr_codes LIKE ? OR ft_codes LIKE ? OR text LIKE ?) "
        # реестр ФР — первоисточник карточки; «Реестр отчетов»/«Реестр печатных форм»
        # цепляются за тот же код (поле «Код ФТ (обследование)»), и раньше карточка ФР
        # показывала запись чужого листа
        "ORDER BY CASE WHEN doc_title LIKE '%Реестр ФР (новый)%' THEN 0 "
        "WHEN doc_title LIKE '%Реестр ФР%' THEN 1 "
        "WHEN doc_title LIKE '%Реестр%' THEN 3 ELSE 2 END, "
        "CASE WHEN fr_codes LIKE ? THEN 0 ELSE 1 END, id",
        (f"%{base}%", f"%{base}%", f"%{code}%", f"%{base}%")).fetchall()
    for row in rows:
        text = row["text"] or ""
        fr = _field(text, "Код ФР") or row["fr_codes"] or ""
        ft = _field(text, "Код ФТ") or row["ft_codes"] or ""
        if code not in {fr.strip().upper(), ft.strip().upper()} and code not in codes_in(text):
            continue
        rec = {
            "code": code,
            # id фрагмента реестра ФР: по нему карточка панели ведёт к самой записи
            # мастер-файла («показать в базе»), а не только к внешнему файлу
            "id": int(row["id"]),
            "ft": ft.strip(),
            "fr": fr.strip(),
            "name": _field(text, "Наименование"),
            "concept": _field(text, "Концепция реализация") or _field(text, "Концепция реализации"),
            "cls": _field(text, "Класс требования"),
            "chtz": _field(text, "ЧТЗ"),
            "prio": _field(text, "Приоритет"),
            "block": _field(text, "Раздел учета"),
            "object": _field(text, "Объект системы"),
            "formulation": (_field(text, "Первоначальное описание")
                            or _field(text, "Описание бизнес-требования в ИТ-решении на обследовании")
                            or _field(text, "Название ФР")),
            "ta_comment": _field(text, "Комментарий с учетом замечаний ТА"),
            "doc_title": re.sub(r"\s*\(часть \d+ из \d+\)$", "", row["doc_title"] or ""),
            "meta": _safe_json(row["meta_json"]),
        }
        # фрагмент индекса режет ячейку до 700 символов — если упёрлись в предел,
        # дотягиваем значения из первоисточника (открытие книги ≈10 с, поэтому
        # только по факту обрезки, а не на каждый запрос карточки)
        if any(len(rec.get(k) or "") >= 690 for k in ("formulation", "ta_comment", "concept")):
            rec = _merge_file_values(rec, code)
        return rec
    # чанк не нашёлся (код мог остаться только в ячейке листа) — берём из файла целиком
    return master_record_from_file(code)


# ---------------------------------------------------------------- первоисточник
_MASTER_ROWS: tuple[float, list[dict]] | None = None       # (mtime файла, строки листа)


def _master_rows() -> list[dict]:
    """Строки листа «Реестр ФР (новый)» прямо из мастер-файла, значения не обрезаны.

    Фрагмент индекса режет ячейку до `master_value_chars` (700) — формулировка ФР и
    комментарий ТА в карточке обрезались на полуслове. Карточка читает первоисточник;
    кэш по mtime, чтобы открытие книги не повторялось на каждый запрос.
    """
    global _MASTER_ROWS
    try:
        from .ingest_master import master_path
        path = master_path()
    except Exception:
        return []
    if not path or not path.exists():
        return []
    mtime = path.stat().st_mtime
    if _MASTER_ROWS and _MASTER_ROWS[0] == mtime:
        return _MASTER_ROWS[1]
    try:
        from openpyxl import load_workbook
        wb = load_workbook(str(path), read_only=True, data_only=True)
    except Exception:
        return []
    rows: list[dict] = []
    try:
        if "Реестр ФР (новый)" in wb.sheetnames:
            it = wb["Реестр ФР (новый)"].iter_rows(values_only=True)
            head = [str(h or "").strip() for h in next(it, [])]
            for raw in it:
                rec = {}
                for i, name in enumerate(head):
                    if not name:
                        continue
                    val = raw[i] if i < len(raw) else None
                    rec[name] = " ".join(str(val).split()) if val is not None else ""
                if any(rec.values()):
                    rows.append(rec)
    finally:
        try:
            wb.close()
        except Exception:
            pass
    _MASTER_ROWS = (mtime, rows)
    return rows


def _codes_of(value: str) -> set[str]:
    return {norm_code(p) for p in re.split(r"[,;/]", value or "") if p.strip()}


def master_record_from_file(code: str) -> dict | None:
    """Запись реестра ФР из мастер-файла: полные значения ячеек, без id фрагмента."""
    for row in _master_rows():
        codes = _codes_of(row.get("Код ФР", "")) | _codes_of(row.get("Код ФТ", ""))
        if code in codes or code.split(".")[0] in {c.split(".")[0] for c in codes}:
            rec = {"code": code, "id": None,
                   "fr": row.get("Код ФР", ""), "ft": row.get("Код ФТ", ""),
                   "name": row.get("Наименование", ""),
                   "concept": row.get("Концепция реализация", ""),
                   "cls": row.get("Класс требования", ""),
                   "chtz": row.get("ЧТЗ", ""), "prio": row.get("Приоритет", ""),
                   "block": row.get("Раздел учета", ""), "object": row.get("Объект системы", ""),
                   "formulation": (row.get("Первоначальное описание")
                                   or row.get("Описание бизнес-требования в ИТ-решении на обследовании")),
                   "ta_comment": row.get("Комментарий с учетом замечаний ТА", ""),
                   "doc_title": "", "meta": {}, "from_file": True}
            return rec
    return None


def _merge_file_values(rec: dict, code: str) -> dict:
    """Дополнить запись индекса полными значениями первоисточника (не обрезанными)."""
    full = master_record_from_file(code)
    if not full:
        return rec
    for key, src in (("name", "name"), ("concept", "concept"), ("cls", "cls"),
                     ("chtz", "chtz"), ("prio", "prio"), ("block", "block"),
                     ("object", "object"), ("formulation", "formulation"),
                     ("ta_comment", "ta_comment"), ("fr", "fr"), ("ft", "ft")):
        if full.get(src):
            rec[key] = full[src]
    return rec


def _safe_json(raw) -> dict:
    try:
        return json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}


def _with_chunk(con, info: dict) -> dict:
    """Дополнить карточку id первого фрагмента текста ЧТЗ — для перехода внутрь базы.

    Сравнивать через `UPPER()` нельзя: SQLite поднимает регистр только у латиницы, и по
    кириллическому коду («ШЛГ15») условие не срабатывало — кнопки «Текст ЧТЗ» не было.
    """
    code = str(info.get("code") or "")
    if code:
        first = con.execute(
            "SELECT id FROM chunks WHERE source='chtz' AND (chtz = ? OR chtz = ?) "
            "ORDER BY chunk_no, id LIMIT 1", (code, code.upper())).fetchone()
        if first:
            info["chunk_id"] = int(first["id"])
    return info


def chtz_for(con, code: str) -> dict:
    """Есть ли ЧТЗ по коду: сначала прямая страница/вложение, затем упоминание кода в ЧТЗ."""
    base = code.split(".")[0]
    info = {"code": "", "title": "", "url": None, "chunk_id": None, "mentioned": []}

    row = con.execute("SELECT url, title FROM doc_links WHERE key IN (?,?)",
                      (f"chtz:{code}", f"chtz:{base}")).fetchone()
    chunks = con.execute(
        "SELECT DISTINCT chtz, doc_title, page, source, doc_id FROM chunks "
        "WHERE source='chtz' AND (chtz = ? OR chtz = ?) LIMIT 3", (code, base)).fetchall()
    if chunks:
        c = chunks[0]
        info["code"] = (c["chtz"] or code).upper()
        info["title"] = c["doc_title"] or ""
        info["url"] = row["url"] if row else None
        if not info["url"]:
            info["url"] = links.url_for(con, {"source": c["source"], "doc_id": c["doc_id"],
                                              "chtz": c["chtz"], "doc_title": c["doc_title"]})
        return _with_chunk(con, info)

    # код ФР → связанное ЧТЗ: в имени ЧТЗ второй код — это ФР (ЧТЗ МВА06 СКЛ03),
    # у одного ЧТЗ может быть несколько ФР
    # ВАЖНО: fr_codes в chunks включает коды, УПОМЯНУТЫЕ в тексте, поэтому цепляет чужие ЧТЗ.
    # Берём только объявленные коды из meta_json[fr] (meta.fr = коды ФР, покрытые этим ЧТЗ).
    rel = []
    for cand in con.execute("SELECT DISTINCT chtz, doc_title, page, source, doc_id, meta_json "
                            "FROM chunks WHERE source='chtz'").fetchall():
        meta = _safe_json(cand["meta_json"])
        declared = {str(x).upper() for x in (meta.get("fr") or [])}
        if base in declared:
            rel.append(cand)
        if len(rel) >= 3:
            break
    for m in rel:
        code_chtz = (m["chtz"] or "").upper()
        if not code_chtz:
            continue
        url = con.execute("SELECT url FROM doc_links WHERE key=?", (f"chtz:{code_chtz}",)).fetchone()
        info["code"] = code_chtz
        info["title"] = m["doc_title"] or ""
        info["url"] = url["url"] if url else links.url_for(
            con, {"source": m["source"], "doc_id": m["doc_id"], "chtz": m["chtz"],
                  "doc_title": m["doc_title"]})
        return _with_chunk(con, info)

    # код ФР мог попасть в текст ЧТЗ (страница/файл другого кода)
    mentions = con.execute(
        "SELECT DISTINCT chtz, doc_title, page, source, doc_id FROM chunks "
        "WHERE source='chtz' AND (doc_title LIKE ? OR text LIKE ?) LIMIT 4",
        (f"%{base}%", f"%{base}%")).fetchall()
    for m in mentions:
        if (m["chtz"] or "").upper() in {x["code"] for x in info["mentioned"]}:
            continue
        url = con.execute("SELECT url FROM doc_links WHERE key=?", (f"chtz:{(m['chtz'] or '').upper()}",)).fetchone()
        info["mentioned"].append({
            "code": (m["chtz"] or "").upper(),
            "title": m["doc_title"] or "",
            "url": url["url"] if url else links.url_for(con, {"source": m["source"], "doc_id": m["doc_id"],
                                                              "chtz": m["chtz"], "doc_title": m["doc_title"]}),
        })
    return _with_chunk(con, info)


def discussions(con, code: str, limit: int = 4) -> list[dict]:
    """Обсуждения кода в чатах, почте, встречах и на демонстрациях."""
    base = code.split(".")[0]
    marks = ",".join("?" * len(DISCUSSION_ORIGINS))
    rows = con.execute(
        f"SELECT origin, doc_title, text, author, meta_json, page, source, doc_id, chtz, fr_codes "
        f"FROM chunks WHERE origin IN ({marks}) AND (fr_codes LIKE ? OR ft_codes LIKE ? OR text LIKE ?) "
        f"ORDER BY id DESC LIMIT ?",
        (*DISCUSSION_ORIGINS, f"%{base}%", f"%{base}%", f"%{code}%", limit * 8)).fetchall()
    # свежие сверху: дата берётся из meta_json, при отсутствии — порядок вставки (id)
    def _date(r):
        return str(_safe_json(r["meta_json"]).get("date_from") or "")[:10]
    rows = sorted(rows, key=lambda r: (_date(r), r["origin"]), reverse=True)
    out, seen, per_origin = [], set(), {}
    for r in rows:
        if per_origin.get(r["origin"], 0) >= 2:
            continue
        text = (r["text"] or "").strip()
        if not text:
            continue
        snippet = _snippet(text, base)
        key = (r["doc_title"], snippet[:80])
        if key in seen:
            continue
        seen.add(key)
        per_origin[r["origin"]] = per_origin.get(r["origin"], 0) + 1
        meta = _safe_json(r["meta_json"])
        url = meta.get("url") or links.url_for(con, dict(r))
        out.append({
            "origin": r["origin"],
            "doc_title": (r["doc_title"] or "")[:120],
            "date": str(meta.get("date_from") or "")[:10],
            "author": r["author"] or "",
            "snippet": snippet,
            "url": url,
        })
        if len(out) >= limit:
            break
    return out


def _snippet(text: str, code: str, width: int = 260) -> str:
    """Фрагмент вокруг кода: от начала предложения, по границам слов."""
    flat = " ".join(text.split())
    pos = flat.upper().find(code.upper())
    if pos < 0:
        return flat[:width]
    start = max(0, pos - width // 3)
    # сдвиг назад — до начала предложения
    tail = flat[start:pos]
    cut = max(tail.rfind(". "), tail.rfind("! "), tail.rfind("? "))
    if cut > 0:
        start += cut + 2
    # выравнивание по границе слова
    while start > 0 and flat[start - 1] not in " .!?,;:":
        start -= 1
    finish = min(len(flat), start + width)
    while finish < len(flat) and flat[finish] not in " .!?,;:":
        finish += 1
    return flat[start:finish].strip(" ,;")


def chtz_record_id(con, chtz_code: str) -> int | None:
    """id сводной карточки ЧТЗ — курированная запись «База ЧТЗ (доработки)».

    Карточка `/fr` собирается из реестров и раньше не давала никакой связи с этой
    записью индекса: по ЧТЗ были видны ФР и обсуждения, но не состав доработки.
    """
    code = (chtz_code or "").strip().upper()
    if not code:
        return None
    row = con.execute(
        "SELECT id FROM chunks WHERE source='project' AND origin LIKE '%База ЧТЗ%' "
        "AND UPPER(chtz)=? ORDER BY id LIMIT 1", (code,)).fetchone()
    return int(row["id"]) if row else None


def chtz_overview(code: str, text_limit: int = 40, disc_limit: int = 10) -> dict:
    """Все слои по одному ЧТЗ — для режима «показать чанки этого ЧТЗ».

    Слои: сводная карточка доработки (source=project «База ЧТЗ»), кэш метаданных
    по объектам, сам текст ЧТЗ (source=chtz, по разделам), обсуждения кода.
    Код принимается любой: ФР (СКЛ03) тоже приводит к своему ЧТЗ.
    """
    con = store.connect()
    try:
        info = chtz_for(con, norm_code(code) or code)
        chtz_code = (info.get("code") or code or "").strip().upper()
        out = {"code": chtz_code, "title": info.get("title") or "", "url": info.get("url"),
               "card": None, "objects": [], "text": [], "discussions": []}
        if not chtz_code:
            return out

        row = con.execute(
            "SELECT id, doc_title, text FROM chunks WHERE source='project' "
            "AND origin LIKE '%База ЧТЗ%' AND UPPER(chtz)=? ORDER BY id LIMIT 1",
            (chtz_code,)).fetchone()
        if row:
            out["card"] = {"id": int(row["id"]), "doc_title": row["doc_title"] or "",
                           "text": row["text"] or ""}

        # Объект мог быть доработан по нескольким ЧТЗ: в chunks одно поле chtz (первый код
        # по алфавиту), а принадлежность к остальным видна только в тексте («… (ЧТЗ МВА06)»,
        # «Источник: ЧТЗ ВАС06, МВА06»). Поле codes здесь не помогает: codes_norm хранит
        # коды бизнес-процессов (ЗКП2.1), а не ЧТЗ. Без поиска по тексту «Корректировка
        # назначений товаров» показывалась только у ВАС06 и терялась в карточке МВА06.
        for r in con.execute(
                "SELECT id, doc_title, text, chtz FROM chunks WHERE source='project' "
                "AND origin LIKE '%Кэш метаданных%' AND (UPPER(chtz)=? OR text LIKE ?) "
                "ORDER BY id",
                (chtz_code, f"%{chtz_code}%")).fetchall():
            out["objects"].append({"id": int(r["id"]), "doc_title": r["doc_title"] or "",
                                   "text": r["text"] or "", "chtz": r["chtz"] or ""})

        for r in con.execute(
                "SELECT id, chunk_no, chars, meta_json FROM chunks WHERE source='chtz' "
                "AND UPPER(chtz)=? ORDER BY chunk_no, id LIMIT ?",
                (chtz_code, text_limit)).fetchall():
            meta = _safe_json(r["meta_json"])
            out["text"].append({"id": int(r["id"]), "chunk_no": r["chunk_no"],
                                "section": meta.get("section") or "", "chars": r["chars"] or 0})

        # Обсуждения — только переписка (почта, чаты, встречи, демонстрации). Служебные
        # страницы Confluence сюда не идут: там реестры и протоколы с упоминанием кода,
        # а не обсуждение, и они вытесняли живые сообщения.
        talk_origins = tuple(o for o in DISCUSSION_ORIGINS if o != "Confluence")
        marks = ",".join("?" * len(talk_origins))
        raw_disc: list[dict] = []
        for r in con.execute(
                f"SELECT id, origin, doc_title, author, text, meta_json FROM chunks "
                f"WHERE origin IN ({marks}) AND (UPPER(chtz)=? OR text LIKE ?) "
                f"ORDER BY id DESC LIMIT ?",
                (*talk_origins, chtz_code, f"%{chtz_code}%", disc_limit * 6)).fetchall():
            meta = _safe_json(r["meta_json"])
            raw_disc.append({
                "id": int(r["id"]), "origin": r["origin"] or "",
                "date": str(meta.get("date_from") or "")[:10],
                "author": r["author"] or "", "doc_title": r["doc_title"] or "",
                "snippet": _snippet(r["text"] or "", chtz_code, width=180),
            })
        # одна почтовая цепочка даёт десяток «Re:»-писем с тем же кодом в теме: берём
        # не больше двух на источник и один фрагмент на цепочку, иначе живые сообщения
        # вытесняются копиями
        seen_chain, per_origin = set(), {}
        for d in raw_disc:
            chain = (d["origin"], (d["doc_title"] or "")[:80])
            if per_origin.get(d["origin"], 0) >= 2 or chain in seen_chain:
                continue
            seen_chain.add(chain)
            per_origin[d["origin"]] = per_origin.get(d["origin"], 0) + 1
            out["discussions"].append(d)
            if len(out["discussions"]) >= disc_limit:
                break
        return out
    finally:
        con.close()


def _section_head(sec: str) -> tuple[str, str]:
    """Раздел → (верхний уровень, остаток). Дедуп идёт по полному пути, а показ — вложенным."""
    parts = [p.strip() for p in (sec or "").split("→") if p.strip()]
    if not parts:
        return "без раздела (титул, оглавление)", ""
    return parts[0], " → ".join(parts[1:])


def format_overview(ov: dict) -> str:
    """Текст режима «чанки ЧТЗ»: каждый слой со своим id (открывается `/id N`)."""
    code = ov.get("code") or "?"
    lines = [f"ЧТЗ {code}" + (f" — {ov['title'][:90]}" if ov.get("title") else "")]
    card = ov.get("card")
    lines.append("")
    lines.append("Сводная карточка доработки (База ЧТЗ):")
    lines.append(f"  id {card['id']} · {len(card['text'])} симв." if card
                 else "  записи нет (ЧТЗ не заведено в базе доработок)")
    objects = ov.get("objects") or []
    lines.append("")
    lines.append(f"Кэш метаданных (объекты, {len(objects)}):")
    if objects:
        for o in objects:
            extra = o.get("chtz") or ""
            mark = f" · первый код: {extra}" if extra and extra.upper() != code else ""
            lines.append(f"  id {o['id']} · {o['doc_title']}{mark}")
        if len(objects) > 20:
            lines.append(f"  … и ещё {len(objects) - 20}")
    else:
        lines.append("  записей нет")

    # Текст ЧТЗ: один раздел часто разбит на несколько чанков («часть N из M», длинные
    # таблицы). Показываем раздел один раз с диапазоном id — иначе 39 строк на 16 разделов
    # и название раздела не влезает в строку.
    text_chunks = ov.get("text") or []
    groups: dict[str, list[dict]] = {}
    order: list[str] = []
    for t in text_chunks:
        key = t["section"] or ""
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(t)
    lines.append("")
    lines.append(f"Текст ЧТЗ: {len(text_chunks)} фрагментов, {len(groups)} разделов "
                 f"(открыть: /id N)")
    # Собираем по верхнему уровню: раздел без подразделов печатается ОДНОЙ строкой,
    # id — первым (по нему сразу идём в /id N), количество чанков — в конце.
    grouped: dict[str, list[dict]] = {}
    group_order: list[str] = []
    for key in order:
        top, tail = _section_head(key)
        if top not in grouped:
            grouped[top] = []
            group_order.append(top)
        items = groups[key]
        ids = sorted(i["id"] for i in items)
        grouped[top].append({"tail": tail, "id": ids[0], "n": len(ids)})
    for top in group_order:
        entries = grouped[top]
        def _line(entry: dict, prefix: str, label: str) -> str:
            cnt = f" ({entry['n']} фрагм.)" if entry["n"] > 1 else ""
            return f"{prefix}id {entry['id']} · {label}{cnt}"
        if len(entries) == 1:
            entry = entries[0]
            label = f"{top} → {entry['tail']}" if entry["tail"] else top
            lines.append(_line(entry, "  ", label))
        else:
            lines.append(f"  {top}:")
            for entry in entries:
                lines.append(_line(entry, "    ", entry["tail"] or "(раздел целиком)"))

    disc = ov.get("discussions") or []
    lines.append("")
    lines.append(f"Обсуждения ({len(disc)}):")
    if disc:
        for d in disc[:8]:
            head = " · ".join(x for x in (d.get("date"), d.get("origin"), d.get("author")) if x)
            lines.append(f"  id {d['id']} · {head}: «{d['snippet'][:110]}»")
    else:
        lines.append("  не найдено")
    lines.append("")
    lines.append("открыть фрагмент целиком: /id N")
    return "\n".join(lines)


def build(code: str) -> dict:
    """Собрать карточку по коду требования."""
    code = norm_code(code)
    con = store.connect()
    try:
        rec = master_record(con, code)
        chtz = chtz_for(con, code)
        disc = discussions(con, code, limit=6)
        card_id = chtz_record_id(con, chtz.get("code") or "")
    finally:
        con.close()
    return {"code": code, "master": rec, "chtz": chtz, "discussions": disc,
            "chtz_card_id": card_id}


MASTER_FILE = project_config.get("sources.files.master_file") or ""
CHTZ_CODE_RE = re.compile(r"^[А-ЯЁ]{2,4}\d{1,3}(?:[._]\d{1,2})?$")


def verdict(card: dict) -> tuple[str, str]:
    """(текст вердикта, url) — реализован ли ФР в ЧТЗ."""
    chtz = card.get("chtz") or {}
    if chtz.get("code"):
        title = f"{chtz['code']}" + (f" — {chtz['title'][:80]}" if chtz.get("title") else "")
        return f"реализован в ЧТЗ {title}", chtz.get("url")
    mentions = [m for m in (chtz.get("mentioned") or []) if m.get("code")]
    if mentions:
        first = mentions[0]
        return (f"по коду ЧТЗ не заведено; код входит в ЧТЗ {first['code']}",
                first.get("url"))
    rec = card.get("master") or {}
    raw = (rec.get("chtz") or "").strip()
    if CHTZ_CODE_RE.match(raw.upper()):
        con = store.connect()
        try:
            row = con.execute("SELECT url FROM doc_links WHERE key=?", (f"chtz:{raw.upper()}",)).fetchone()
        finally:
            con.close()
        return f"реализован в ЧТЗ {raw.upper()}", (row["url"] if row else None)
    if raw:
        return "не реализован: ЧТЗ не заведено (в мастер-файле — «%s»)" % raw, None
    return "не реализован: ЧТЗ не заведено", None


def _esc(value: str) -> str:
    return (value or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _clip(text: str, limit: int = 1200) -> str:
    """Обрезка длинного значения по границе слова: сообщение бота не должно рваться."""
    t = (text or "").strip()
    if len(t) <= limit:
        return t
    cut = t[:limit].rsplit(" ", 1)[0]
    return cut + " …"


def _html_link(title: str, url: str | None) -> str:
    if not url:
        return _esc(title)
    return f'<a href="{url.replace(chr(34), "%22")}">{_esc(title)}</a>'


def to_html(card: dict, master_path: str | None = None, max_discussions: int = 4) -> str:
    """Карточка для Telegram (HTML)."""
    code = card.get("code") or ""
    rec = card.get("master")
    lines = []
    if not rec:
        lines.append(f"<b>{_esc(code)}</b> — в реестре ФР мастер-файла код не найден")
    else:
        head = f"<b>{_esc(code)}</b>"
        pairs = []
        if rec.get("ft"):
            pairs.append(f"ФТ {_esc(rec['ft'])}")
        if rec.get("fr") and rec.get("fr") != rec.get("ft"):
            pairs.append(f"ФР {_esc(rec['fr'])}")
        elif rec.get("fr"):
            pairs.append(f"ФР {_esc(rec['fr'])}")
        if pairs:
            head += " · " + " · ".join(pairs)
        lines.append(head)
        meta_bits = [rec.get("name"), rec.get("cls"), rec.get("object")]
        meta_bits = [b for b in meta_bits if b]
        if meta_bits:
            lines.append(_esc(" · ".join(meta_bits)))
        lines.append(f"Мастер-файл: {_esc(MASTER_FILE)} → лист «Реестр ФР (новый)»"
                     + (f" ({_esc(master_path)})" if master_path else ""))
    text, url = verdict(card)
    # ЧТЗ по ФР нет — показываем саму формулировку (как зафиксирована в мастер-файле)
    # и комментарий с учётом замечаний ТА: иначе карточка отвечает «ЧТЗ не заведено»
    # и не даёт понять, о каком требовании речь
    if rec and text.startswith("не реализован"):
        # «Первоначальное описание» заполнено не у всех записей: у части требований
        # описание живёт в «Концепции реализации», и без подстановки карточка состояла
        # бы из одного названия («Разработка ПФ»)
        desc = rec.get("formulation") or rec.get("concept")
        if desc:
            label = ("Формулировка ФР (мастер-файл)" if rec.get("formulation")
                     else "Описание ФР (мастер-файл, концепция реализации)")
            lines.append(label + ": " + _esc(_clip(desc)))
        if rec.get("ta_comment"):
            lines.append("Комментарий с учётом замечаний ТА: " + _esc(_clip(rec["ta_comment"])))
    lines.append("ЧТЗ: " + (_html_link(text, url) if url else _esc(text)))
    card_id = card.get("chtz_card_id")
    if card_id:
        # связь карточки требования с записью индекса: раньше «состав доработки» был
        # отдельной сущностью без единой ссылки из карточки /fr
        lines.append(f"Состав доработки: карточка ЧТЗ — фрагмент id {card_id}")
    mentions = (card.get("chtz") or {}).get("mentioned") or []
    mentioned_in_verdict = "входит в ЧТЗ" in text
    if mentions and not mentioned_in_verdict:
        items = "; ".join(_html_link(f"{m['code']}", m.get("url")) for m in mentions if m.get("code"))
        if items:
            lines.append("Упоминается в ЧТЗ: " + items)
    disc = card.get("discussions") or []
    if disc:
        lines.append("<b>Обсуждения:</b>")
        for d in disc[:max_discussions]:
            head = " · ".join(x for x in (d.get("date"), d.get("origin"), d.get("author")) if x)
            lines.append(f"  • {_esc(head)}: «{_esc(d.get('snippet', '')[:220])}»")
            if d.get("url"):
                lines.append(f"    {_html_link('открыть', d['url'])}")
    elif rec:
        lines.append("Обсуждений по коду не найдено")
    return "\n".join(lines)


def to_text(card: dict, max_discussions: int = 4) -> str:
    """Тот же ответ простым текстом (CLI, логи)."""
    html_text = to_html(card, max_discussions=max_discussions)
    html_text = re.sub(r"<a href=\"([^\"]+)\">([^<]*)</a>", r"\2 — \1", html_text)
    html_text = re.sub(r"</?b>", "", html_text)
    html_text = html.unescape(html_text)                      # &lt; &amp; → < &
    html_text = re.sub(r"открыть — (https?://\S+)", "открыть ↗", html_text)
    return html_text

