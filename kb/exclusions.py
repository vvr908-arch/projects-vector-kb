# -*- coding: utf-8 -*-
"""Исключение из поиска — с точным включением обратно.

Запись (источник, раздел, файл, чат, фрагмент) не удаляется: исключение — флаг, фрагменты
остаются в базе вместе с вложениями и ссылками, но в выдачу не попадают. Снять исключение
можно одной кнопкой, переингест не нужен.

Два режима:
  hide — скрыть (по умолчанию);
  show — вернуть в поиск точечно, поверх скрытого родителя.

Смысл `show` — в перекрытии по специфичности. Если раздел верхнего уровня скрыт, а нужный
подраздел или файл в нём работать должен, ставится `show` на этот подраздел/файл, и он
снова попадает в выдачу. Специфичность (`_prio`) растёт от корпуса к фрагменту:

    source 10  <  section 30 + глубина пути  <  doc/chat 40  <  chunk 50

Строка видима, если нет скрывающей записи ИЛИ есть включающая запись с большей
специфичностью. Поэтому «раздел скрыт, файл включён» и «корпус скрыт, чат включён»
работают без перечисления исключений вручную.
"""
import datetime
import time


KINDS = ("source", "section", "chat", "doc", "chunk")
MODES = ("hide", "show")


def _prio(ex: str = "ex") -> str:
    """Специфичность записи: чем ближе к фрагменту, тем больше.

    У раздела приоритет зависит от глубины: «3 этап / Реестр ТЗ / Отменено» точнее
    своего родителя «3 этап», и включение подраздела должно перекрывать скрытие родителя.
    """
    depth = f"(LENGTH({ex}.key) - LENGTH(REPLACE({ex}.key, ' / ', ''))) / 3"
    return (f"CASE {ex}.kind WHEN 'chunk' THEN 50 WHEN 'doc' THEN 40 WHEN 'chat' THEN 40 "
            f"WHEN 'source' THEN 10 WHEN 'section' THEN 30 + {depth} ELSE 0 END")


def _cond(alias: str, kind: str, ex: str = "ex") -> str:
    """SQL-предикат «строка chunks попадает под запись этого уровня».

    alias — алиас таблицы chunks (chunks или c), ex — алиас таблицы exclusion.
    Раздел задан путём: совпадает и точный путь, и любой вложенный.
    """
    a = alias
    body = {
        "source": f"{ex}.key = {a}.source",
        "doc": (f"({ex}.key = {a}.doc_id "
                f"OR json_extract({a}.meta_json, '$.file') = {ex}.key)"),
        "chat": f"{a}.source = 'chat' AND {ex}.key = {a}.doc_id",
        "section": (f"{a}.source LIKE 'confluence%' AND ("
                    f"json_extract({a}.meta_json, '$.sections') = {ex}.key "
                    f"OR json_extract({a}.meta_json, '$.sections') LIKE {ex}.key || ' / %' "
                    f"OR json_extract({a}.meta_json, '$.section') = {ex}.key)"),
        "chunk": f"{ex}.key = CAST({a}.id AS TEXT)",
    }[kind]
    return f"({ex}.kind = '{kind}' AND {body})"


def _match(alias: str, ex: str = "ex") -> str:
    """Любая запись (любого уровня), накрывающая строку."""
    return " OR ".join(_cond(alias, k, ex) for k in KINDS)


def _hidden(alias: str = "chunks") -> str:
    """Условие «скрыт»: есть hide-запись, которую не перекрывает более точная show-запись."""
    return (
        "EXISTS (SELECT 1 FROM exclusion h "
        f"WHERE h.mode = 'hide' AND ({_match(alias, 'h')}) "
        f"  AND NOT EXISTS (SELECT 1 FROM exclusion s WHERE s.mode = 'show' "
        f"                  AND ({_match(alias, 's')}) AND {_prio('s')} > {_prio('h')}))"
    )


def _visible(alias: str = "chunks") -> str:
    return f"NOT {_hidden(alias)}"


def add(con, kind: str, key, reason: str = "", mode: str = "hide") -> dict:
    kind = str(kind).strip().lower()
    mode = str(mode or "hide").strip().lower()
    if kind not in KINDS:
        raise ValueError(f"неизвестный уровень исключения: {kind} (ожидается {KINDS})")
    if mode not in MODES:
        raise ValueError(f"неизвестный режим: {mode} (ожидается {MODES})")
    key = str(key).strip()
    if not key:
        raise ValueError("пустой ключ исключения")
    con.execute("INSERT OR REPLACE INTO exclusion(kind, key, reason, created, mode) "
                "VALUES (?,?,?,?,?)",
                (kind, key, reason.strip(),
                 datetime.datetime.now().isoformat(timespec="seconds"), mode))
    con.commit()
    _COUNT_CACHE.clear()
    n = rebuild_hidden(con)
    return {"kind": kind, "key": key, "reason": reason, "mode": mode, "count": n}


def remove(con, kind: str, key) -> int:
    cur = con.execute("DELETE FROM exclusion WHERE kind = ? AND key = ?",
                      (str(kind).strip().lower(), str(key).strip()))
    con.commit()
    _COUNT_CACHE.clear()
    rebuild_hidden(con)
    return cur.rowcount


def items(con) -> list[dict]:
    """Список записей с числом реально скрытых/возвращённых фрагментов.

    `label` — человекочитаемое имя: у файла это `doc_title` (ключом служит doc_id,
    а у книг Excel он выглядит как `xlsx:0400d6…` и в панели ничего не говорит).
    """
    out = []
    for kind, key, reason, created, mode in con.execute(
            "SELECT kind, key, reason, created, IFNULL(mode,'hide') FROM exclusion "
            "ORDER BY created DESC"):
        label = key
        if kind in ("doc", "chunk"):
            data = _counts(con)
            label = (data["doc_title"].get(key) or data["file_title"].get(key) or key)
        out.append({"kind": kind, "key": key, "label": label, "reason": reason or "",
                    "mode": mode, "created": created,
                    "hidden": affected(con, kind, key, mode)})
    return out


_COUNT_CACHE: dict = {}


def _counts(con) -> dict:
    """Построчные счётчики по уровням — одним проходом на уровень.

    `affected` с коррелированными подзапросами на каждую запись упирался в таймаут
    (39 записей × скан 44 тыс. строк). Здесь GROUP BY по индексированным колонкам,
    а для разделов — по полному пути с досчётом вложенных в Python.
    """
    cached = _COUNT_CACHE.get("data")
    # Ключ «сколько строк / сумма символов» сам по себе стоит 0,2 с (скан таблицы),
    # а affected() зовётся на каждую запись — поэтому кэш держим по времени,
    # а менять состав базы заставляет явная инвалидация (add/remove, пересборка).
    if cached and time.time() - _COUNT_CACHE.get("ts", 0) < 300:
        return cached
    out = {"source": {}, "doc": {}, "file": {}, "chat": {}, "section": {}, "chunk": {}}
    for src, n in con.execute("SELECT source, COUNT(*) FROM chunks GROUP BY source"):
        out["source"][src] = n
    for doc, n in con.execute("SELECT doc_id, COUNT(*) FROM chunks GROUP BY doc_id"):
        out["doc"][doc] = n
    for f, n in con.execute(
            "SELECT json_extract(meta_json,'$.file'), COUNT(*) FROM chunks "
            "WHERE json_extract(meta_json,'$.file') IS NOT NULL GROUP BY 1"):
        out["file"][f] = n
    for doc, n in con.execute(
            "SELECT doc_id, COUNT(*) FROM chunks WHERE source='chat' GROUP BY doc_id"):
        out["chat"][doc] = n
    for path, n in con.execute(
            "SELECT json_extract(meta_json,'$.sections'), COUNT(*) FROM chunks "
            "WHERE source LIKE 'confluence%' GROUP BY 1"):
        out["section"][path or ""] = n
    # человекочитаемые имена для панели: одним проходом, иначе подпись каждой записи
    # стоила полного скана по json_extract (35 записей × 1,8 с)
    out["file_title"] = {r[0]: r[1] for r in con.execute(
        "SELECT json_extract(meta_json,'$.file'), MAX(doc_title) FROM chunks "
        "WHERE json_extract(meta_json,'$.file') IS NOT NULL GROUP BY 1")}
    out["doc_title"] = {r[0]: r[1] for r in con.execute(
        "SELECT doc_id, MAX(doc_title) FROM chunks GROUP BY doc_id")}
    out["chunk"] = None            # по фрагменту считается точечно
    _COUNT_CACHE.clear()
    _COUNT_CACHE.update({"data": out, "ts": time.time()})
    return out


def invalidate() -> None:
    """Сбросить счётчики — после пересборки индекса или докачки корпуса."""
    _COUNT_CACHE.clear()


def affected(con, kind: str, key: str, mode: str = "hide") -> int:
    """Сколько фрагментов накрывает запись (для панели: объём, а не точный вклад)."""
    kind = str(kind).strip().lower()
    key = str(key)
    if kind not in KINDS:
        return 0
    if kind == "chunk":
        try:
            return con.execute("SELECT COUNT(*) FROM chunks WHERE id = ?",
                               (int(key),)).fetchone()[0]
        except ValueError:
            return 0
    data = _counts(con)
    if kind == "source":
        return data["source"].get(key, 0)
    if kind == "chat":
        return data["chat"].get(key, 0)
    if kind == "doc":
        return max(data["doc"].get(key, 0), data["file"].get(key, 0))
    if kind == "section":
        # раздел накрывает себя и все вложенные пути
        total = 0
        for path, n in data["section"].items():
            if path == key or path.startswith(key + " / "):
                total += n
        return total
    return 0


def where_sql(alias: str = "chunks") -> str:
    """Условие «не исключён» — по материализованному списку скрытых id."""
    return ("id NOT IN (SELECT id FROM hidden_chunk)" if alias == "chunks"
            else f"{alias}.id NOT IN (SELECT id FROM hidden_chunk)")


def rebuild_hidden(con) -> int:
    """Пересобрать список скрытых фрагментов (после изменения исключений или базы)."""
    con.execute("DELETE FROM hidden_chunk")
    con.execute("INSERT OR IGNORE INTO hidden_chunk(id) SELECT id FROM chunks WHERE " + _hidden())
    con.commit()
    n = con.execute("SELECT COUNT(*) FROM hidden_chunk").fetchone()[0]
    total = con.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    _COUNT_CACHE.clear()
    store_set_meta(con, "hidden", {"chunks": total, "hidden": n})
    return n


def store_set_meta(con, key: str, value) -> None:
    """Записать метку в meta (JSON) — без импорта store, чтобы не плодить циклы."""
    import json as _json
    con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                (key, _json.dumps(value, ensure_ascii=False)))
    con.commit()


def ensure_fresh(con) -> None:
    """Список скрытых id соответствует текущей базе? Если нет — пересобрать.

    Дешёвая сверка: сохранённое число фрагментов против фактического. Пересборка
    нужна после полной сборки индекса или докачки корпуса — там id меняются.
    """
    if not con.execute("SELECT EXISTS(SELECT 1 FROM exclusion)").fetchone()[0]:
        con.execute("DELETE FROM hidden_chunk")
        con.commit()
        return
    total = con.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    row = con.execute("SELECT value FROM meta WHERE key = 'hidden'").fetchone()
    try:
        saved = int(__import__("json").loads(row[0]).get("chunks")) if row else -1
    except Exception:                    # noqa: BLE001
        saved = -1
    if saved != total:
        rebuild_hidden(con)


def hidden_ids(con) -> set[int]:
    """Фрагменты, скрытые с учётом перекрытий — из материализованного списка."""
    return {r[0] for r in con.execute("SELECT id FROM hidden_chunk")}


def is_hidden(con, chunk_id: int) -> bool:
    return con.execute(f"SELECT 1 FROM chunks WHERE {_hidden()} AND chunks.id = ? LIMIT 1",
                       (int(chunk_id),)).fetchone() is not None


def reason_for(con, chunk_id: int) -> str:
    """Причина скрытия, накрывающего фрагмент (для карточки)."""
    row = con.execute(
        "SELECT h.reason FROM chunks c JOIN exclusion h "
        f"ON ({_match('c', 'h')}) "
        f"WHERE c.id = ? AND h.mode = 'hide' "
        f"  AND NOT EXISTS (SELECT 1 FROM exclusion s WHERE s.mode = 'show' "
        f"                  AND ({_match('c', 's')}) AND {_prio('s')} > {_prio('h')}) "
        "ORDER BY " + _prio("h") + " DESC LIMIT 1", (int(chunk_id),)).fetchone()
    return (row[0] if row else "") or ""


def for_source(con) -> dict[str, dict]:
    """Все записи ключом «kind:key» — для дерева и панелей."""
    out: dict[str, dict] = {}
    for kind, key, reason, mode in con.execute(
            "SELECT kind, key, reason, IFNULL(mode,'hide') FROM exclusion"):
        out[f"{kind}:{key}"] = {"kind": kind, "key": key, "reason": reason or "",
                                "mode": mode}
    return out
