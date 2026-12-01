# -*- coding: utf-8 -*-
"""Ручная метка проекта — поверх автоматической.

Проект фрагмента определяется автоматически (`projects.project_for`: по имени файла,
теме, адресам, кодам ФР). Автоматика ошибается на стыках: письмо от подрядчика по чужой
теме уходит в «другое», цепочка с общим ящиком попадает не туда, файл называется
нейтрально. Тогда метку ставят руками — на источник, файл, чат, цепочку писем или
отдельный фрагмент, и она должна переживать пересборку индекса.

Приоритет — по специфичности: source < thread/chat/doc < chunk. Правка пишется и в
`project_override` (чтобы примениться после `kb.cli build`), и сразу в `meta_json`
фрагментов (чтобы поиск по проекту заработал без пересборки).
"""
import datetime


KINDS = ("source", "thread", "chat", "doc", "chunk")
# порядок применения: широкие правила первыми, точные — поверх
_ORDER = ("source", "thread", "chat", "doc", "chunk")


def _pred(kind: str, key: str) -> tuple[str, list]:
    """Условие «какие фрагменты покрывает запись»."""
    if kind == "source":
        return "source = ?", [key]
    if kind == "doc":
        return ("(doc_id = ? OR json_extract(meta_json, '$.file') = ?)", [key, key])
    if kind == "chat":
        return "(source = 'chat' AND doc_id = ?)", [key]
    if kind == "thread":
        return "json_extract(meta_json, '$.conversation_id') = ?", [key]
    if kind == "chunk":
        return "id = ?", [int(key)]
    raise ValueError(f"неизвестный уровень проекта: {kind} (ожидается {KINDS})")


def set_override(con, kind: str, key, project: str) -> dict:
    """Запомнить проект и применить его к фрагментам сразу."""
    kind = str(kind).strip().lower()
    if kind not in KINDS:
        raise ValueError(f"неизвестный уровень проекта: {kind} (ожидается {KINDS})")
    key = str(key).strip()
    project = str(project or "").strip()
    if not key or not project:
        raise ValueError("нужны и ключ, и проект")
    con.execute("INSERT OR REPLACE INTO project_override(kind, key, project, created) "
                "VALUES (?,?,?,?)",
                (kind, key, project, datetime.datetime.now().isoformat(timespec="seconds")))
    n = _apply_one(con, kind, key, project)
    con.commit()
    return {"kind": kind, "key": key, "project": project, "chunks": n}


def reset_override(con, kind: str, key, project_for=None) -> dict:
    """Снять ручную метку и вернуть автоматическую.

    Без пересчёта `meta_json` осталась бы ручная метка «в никуда»: запись в
    `project_override` уже удалена, а проект фрагмента — прежний. Поэтому автоматику
    считаем всегда, по умолчанию — тем же `projects.project_for`, что и сборка.
    """
    kind = str(kind).strip().lower()
    key = str(key).strip()
    if project_for is None:
        from . import projects as _projects
        project_for = _projects.project_for
    cur = con.execute("DELETE FROM project_override WHERE kind = ? AND key = ?",
                      (kind, key)).rowcount
    con.commit()
    reverted = 0
    if project_for:
        sql, params = _pred(kind, key)
        rows = con.execute(f"SELECT id, source, doc_title, text, meta_json FROM chunks "
                           f"WHERE {sql}", params).fetchall()
        for cid, source, title, text, meta_json in rows:
            import json as _json
            try:
                meta = _json.loads(meta_json or "{}")
            except (TypeError, ValueError):
                meta = {}
            project = project_for({"source": source, "doc_title": title, "text": text,
                                   "subject": meta.get("subject")}, source)
            con.execute("UPDATE chunks SET meta_json = json_set(meta_json, '$.project', ?) "
                        "WHERE id = ?", (project, cid))
            reverted += 1
        con.commit()
    return {"kind": kind, "key": key, "removed": cur, "reverted": reverted}


def _apply_one(con, kind: str, key: str, project: str) -> int:
    sql, params = _pred(kind, key)
    cur = con.execute(f"UPDATE chunks SET meta_json = json_set(meta_json, '$.project', ?) "
                      f"WHERE {sql}", [project] + params)
    return cur.rowcount


def apply_all(con) -> int:
    """Применить все ручные метки — после полной пересборки индекса.

    Пересборка строит `meta_json` заново из эпизодов, и ручные правки в ней не живут:
    без этого вызова проект возвращается к автоматическому после каждого build.
    """
    total = 0
    for kind in _ORDER:
        for key, project in con.execute(
                "SELECT key, project FROM project_override WHERE kind = ?", (kind,)).fetchall():
            total += _apply_one(con, kind, key, project)
    con.commit()
    return total


def items(con) -> list[dict]:
    """Все ручные метки — для панели."""
    return [{"kind": k, "key": key, "project": p, "created": c}
            for k, key, p, c in con.execute(
                "SELECT kind, key, project, created FROM project_override "
                "ORDER BY created DESC")]


def for_keys(con) -> dict[str, dict]:
    """Словарь «kind:key» → запись (для интерфейса)."""
    return {f"{k}:{key}": {"kind": k, "key": key, "project": p, "created": c}
            for k, key, p, c in con.execute(
                "SELECT kind, key, project, created FROM project_override")}
