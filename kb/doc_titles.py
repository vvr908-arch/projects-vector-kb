# -*- coding: utf-8 -*-
"""Ручные названия документов — поверх автоматических.

Зачем: `doc_title` вычисляется при ингесте, и у PDF в него попадает первая строка
титульного листа («U B C P O L I C Y S T U D I O …»), у письма — тема разговора,
у скана — имя файла. Такие имена видны в дереве, в выдаче поиска и в цитатах, и
человеку приходится объяснять, что «этот документ — про оценку программы».
Правка названия в панели должна:

  * сразу менять `doc_title` фрагментов (иначе до пересборки имя остаётся старым);
  * переживать `kb.cli build` и переиндексацию источника — поэтому она лежит
    в таблице `doc_title_override` (переносится в собираемую базу, см. CARRY_TABLES)
    и применяется последним шагом сборки/ингеста.

Ключ — как у узла дерева (`service.locate` и `service.tree`): у книг (ПМИ, Excel,
Мастер-файл) документ — файл (`meta.file`), у почты — цепочка писем
(`meta.conversation_id`), у остальных корпусов — `doc_id`.

У книг `doc_title` — не имя документа, а путь «файл / лист / пункт», и подпись листа
в дереве строится из него (`service._sheet_caption`). Поэтому для книг правится
ТОЛЬКО название узла дерева, а `doc_title` фрагментов остаётся как есть.
"""
from __future__ import annotations

import datetime

from . import store

# Корпуса, у которых узел дерева — файл-книга, а не doc_id фрагмента.
# Тот же список, что `service.BOOK_SOURCES`: разъедутся — правка названия попадёт
# не в те фрагменты и «ничего не изменится».
BOOK_SOURCES = ("pmi", "xlsx", "master")


def _now() -> str:
    return datetime.datetime.now().isoformat(timespec="seconds")


def key_expr(source: str) -> str:
    """SQL-выражение ключа документа для источника (как у узла дерева)."""
    src = str(source or "")
    if src in BOOK_SOURCES:
        return "IFNULL(json_extract(meta_json, '$.file'), doc_id)"
    if src in ("email", "email_thread"):
        return ("IFNULL(NULLIF(json_extract(meta_json, '$.conversation_id'), ''),"
                " doc_id)")
    return "doc_id"


def _source_clause(source: str) -> tuple[str, list]:
    """Предикат «фрагменты этого документа» — почта живёт в двух корпусах."""
    expr = key_expr(source)
    if str(source) in ("email", "email_thread"):
        return f"(source IN ('email', 'email_thread') AND {expr} = ?)", []
    return f"(source = ? AND {expr} = ?)", [str(source)]


def _auto_title(con, source: str, doc_id: str) -> str:
    """Автоматическое имя документа — то, что стоит в базе до правки."""
    pred, extra = _source_clause(source)
    row = con.execute(f"SELECT MIN(doc_title) FROM chunks WHERE {pred}",
                      (*extra, doc_id)).fetchone()
    return (row[0] if row and row[0] else "") or ""


def set_title(con, source: str, doc_id: str, title: str, auto: str | None = None) -> dict:
    """Запомнить название и сразу применить его к фрагментам."""
    source = str(source or "").strip()
    doc_id = str(doc_id or "").strip()
    title = " ".join(str(title or "").split())
    if not source or not doc_id:
        raise ValueError("нужны источник и документ")
    if not title:
        raise ValueError("название не может быть пустым")
    if len(title) > 300:
        title = title[:300].rstrip()
    # прежнее имя запоминаем ОДИН раз (при первой правке): иначе после второго
    # переименования «вернуть как было» вернуло бы предыдущее ручное, а не исходное
    prev = con.execute(
        "SELECT auto FROM doc_title_override WHERE source = ? AND doc_id = ?",
        (source, doc_id)).fetchone()
    prev_auto = (prev[0] if prev and prev[0] else None) or auto or _auto_title(con, source, doc_id)
    con.execute(
        "INSERT OR REPLACE INTO doc_title_override(source, doc_id, title, auto, created) "
        "VALUES (?,?,?,?,?)", (source, doc_id, title, prev_auto, _now()))
    changed = 0
    if source not in BOOK_SOURCES:
        pred, extra = _source_clause(source)
        changed = con.execute(
            f"UPDATE chunks SET doc_title = ? WHERE {pred}",
            (title, *(extra + [doc_id]))).rowcount
    con.commit()
    return {"source": source, "doc_id": doc_id, "title": title, "auto": prev_auto,
            "chunks": int(changed or 0), "book": source in BOOK_SOURCES}


def reset_title(con, source: str, doc_id: str, restore: str | None = None) -> dict:
    """Снять ручное название.

    `restore` — прежнее (автоматическое) имя, если панель его знает; иначе берётся
    из самой записи (`auto`). Без восстановления `doc_title` фрагментов осталось бы
    ручным до пересборки, и «вернуть как было» не возвращало бы ничего.
    """
    source = str(source or "").strip()
    doc_id = str(doc_id or "").strip()
    row = con.execute(
        "SELECT auto FROM doc_title_override WHERE source = ? AND doc_id = ?",
        (source, doc_id)).fetchone()
    auto = restore or (row[0] if row else None)
    removed = con.execute(
        "DELETE FROM doc_title_override WHERE source = ? AND doc_id = ?",
        (source, doc_id)).rowcount
    changed = 0
    if auto and source not in BOOK_SOURCES:
        pred, extra = _source_clause(source)
        changed = con.execute(
            f"UPDATE chunks SET doc_title = ? WHERE {pred}",
            (str(auto)[:300], *(extra + [doc_id]))).rowcount
    con.commit()
    return {"source": source, "doc_id": doc_id, "removed": int(removed or 0),
            "chunks": int(changed or 0), "restored": bool(auto), "auto": auto or ""}


def apply(con) -> int:
    """Применить все ручные названия — после пересборки индекса и ингеста источника."""
    total = 0
    rows = con.execute(
        "SELECT source, doc_id, title FROM doc_title_override").fetchall()
    for source, doc_id, title in rows:
        if source in BOOK_SOURCES:      # книги правятся только в дереве (см. шапку)
            continue
        pred, extra = _source_clause(source)
        total += con.execute(
            f"UPDATE chunks SET doc_title = ? WHERE {pred}",
            (title, *(extra + [doc_id]))).rowcount or 0
    con.commit()
    return total


def items(con) -> list[dict]:
    """Все ручные названия — для панели и диагностики."""
    return [{"source": s, "doc_id": d, "title": t, "created": c}
            for s, d, t, c in con.execute(
                "SELECT source, doc_id, title, created FROM doc_title_override "
                "ORDER BY created DESC")]


def titles_map(con) -> dict[tuple[str, str], str]:
    """Словарь (источник, ключ документа) → ручное название (для дерева)."""
    return {(s, d): t for s, d, t in con.execute(
        "SELECT source, doc_id, title FROM doc_title_override")}


def titles_for(con, source: str, doc_ids: list[str]) -> dict[str, str]:
    """Ручные названия только для нужных документов одного источника."""
    ids = [str(d) for d in (doc_ids or []) if d]
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    return {d: t for d, t in con.execute(
        f"SELECT doc_id, title FROM doc_title_override "
        f"WHERE source = ? AND doc_id IN ({marks})", (str(source), *ids))}
