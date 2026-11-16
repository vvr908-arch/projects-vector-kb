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
    """Значение поля из текста фрагмента вида «Поле: значение | Поле: значение».

    ВАЖНО: {{2,60}} в шаблоне — f-строка иначе превращает {2,60} в кортеж (2, 60)
    и регулярка молча ломается (значение уезжает до конца строки).
    """
    m = re.search(rf"(?:^|\| |\. ){re.escape(name)}: (.*?)(?= \| [А-ЯЁ][^|:]{{2,60}}: |$)",
                  text, re.S)
    return (m.group(1) if m else "").strip()


def master_record(con, code: str) -> dict | None:
    """Запись реестра ФР из мастер-файла по коду ФР/ФТ."""
    base = code.split(".")[0]
    rows = con.execute(
        "SELECT id, doc_title, text, fr_codes, ft_codes, origin, meta_json FROM chunks "
        "WHERE origin LIKE '%мастер%' AND (fr_codes LIKE ? OR ft_codes LIKE ? OR text LIKE ?) "
        "ORDER BY CASE WHEN fr_codes LIKE ? THEN 0 ELSE 1 END, id",
        (f"%{base}%", f"%{base}%", f"%{code}%", f"%{base}%")).fetchall()
    for row in rows:
        text = row["text"] or ""
        fr = _field(text, "Код ФР") or row["fr_codes"] or ""
        ft = _field(text, "Код ФТ") or row["ft_codes"] or ""
        if code not in {fr.strip().upper(), ft.strip().upper()} and code not in codes_in(text):
            continue
        return {
            "code": code,
            "ft": ft.strip(),
            "fr": fr.strip(),
            "name": _field(text, "Наименование"),
            "concept": _field(text, "Концепция реализация") or _field(text, "Концепция реализации"),
            "cls": _field(text, "Класс требования"),
            "chtz": _field(text, "ЧТЗ"),
            "prio": _field(text, "Приоритет"),
            "block": _field(text, "Раздел учета"),
            "object": _field(text, "Объект системы"),
            "doc_title": row["doc_title"],
            "meta": _safe_json(row["meta_json"]),
        }
    return None


def _safe_json(raw) -> dict:
    try:
        return json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}


def chtz_for(con, code: str) -> dict:
    """Есть ли ЧТЗ по коду: сначала прямая страница/вложение, затем упоминание кода в ЧТЗ."""
    base = code.split(".")[0]
    info = {"code": "", "title": "", "url": None, "mentioned": []}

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
        return info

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
        return info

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
    return info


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


def build(code: str) -> dict:
    """Собрать карточку по коду требования."""
    code = norm_code(code)
    con = store.connect()
    try:
        rec = master_record(con, code)
        chtz = chtz_for(con, code)
        disc = discussions(con, code, limit=6)
    finally:
        con.close()
    return {"code": code, "master": rec, "chtz": chtz, "discussions": disc}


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
    lines.append("ЧТЗ: " + (_html_link(text, url) if url else _esc(text)))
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

