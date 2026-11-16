"""Хранилище: SQLite (метаданные + FTS5) и numpy-матрица векторов."""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timedelta

import numpy as np

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS chunks (
    id          INTEGER PRIMARY KEY,
    source      TEXT NOT NULL,          -- chtz | modeling | chat | confluence
    doc_id      TEXT NOT NULL,
    doc_title   TEXT,
    page        INTEGER,
    chunk_no    INTEGER,
    chars       INTEGER,
    text        TEXT NOT NULL,
    text_lemma  TEXT NOT NULL,
    chtz        TEXT,                   -- код ЧТЗ
    bp_code     TEXT,                   -- основной код бизнес-процесса (ПРД, ПЛА, ...)
    bp_codes    TEXT,                   -- ВСЕ коды БП чанка через запятую
    bp_name     TEXT,                   -- наименования бизнес-процессов
    codes       TEXT,                   -- нормализованные коды (ЗКП2.1) через запятую
    ft_codes    TEXT,                   -- коды ФТ через запятую
    fr_codes    TEXT,                   -- коды ФР через запятую
    fr_title    TEXT,                   -- краткое наименование основного ФР
    author      TEXT,                   -- автор сообщения (для чатов)
    origin      TEXT,                   -- источник данных: файл, Confluence, Telegram
    search_lc   TEXT,                   -- нижний регистр по всем текстовым метаданным
    meta_json   TEXT
);
CREATE INDEX IF NOT EXISTS idx_chunks_doc   ON chunks(source, doc_id);
CREATE INDEX IF NOT EXISTS idx_chunks_chtz  ON chunks(chtz);
CREATE INDEX IF NOT EXISTS idx_chunks_bp    ON chunks(bp_code);
CREATE INDEX IF NOT EXISTS idx_chunks_bps   ON chunks(bp_codes);
CREATE INDEX IF NOT EXISTS idx_chunks_codes ON chunks(codes);
CREATE INDEX IF NOT EXISTS idx_chunks_ft    ON chunks(ft_codes);
CREATE INDEX IF NOT EXISTS idx_chunks_fr    ON chunks(fr_codes);
-- фильтр «только проект» идёт через json_extract(meta_json,'$.project') на каждом поиске:
-- без индекса это скан 35 тыс. строк (1.3 с), и вызывается он дважды за запрос
CREATE INDEX IF NOT EXISTS idx_chunks_project
    ON chunks(json_extract(meta_json, '$.project'));
-- нормализованные коды ЧТЗ/ФР/ФТ по одному в строке: фильтр по коду иначе сканирует
-- таблицу через (',' || fr_codes || ',') LIKE '%,КОД,%' — 4.5 с на запрос при 35 тыс. строк
CREATE TABLE IF NOT EXISTS chunk_codes (
    chunk_id INTEGER NOT NULL,
    kind     TEXT NOT NULL,             -- fr | ft | chtz
    code     TEXT NOT NULL              -- верхний регистр
);
CREATE INDEX IF NOT EXISTS idx_cc_code  ON chunk_codes(code, kind);
CREATE INDEX IF NOT EXISTS idx_cc_chunk ON chunk_codes(chunk_id);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS doc_links (
    key   TEXT PRIMARY KEY,     -- page:<id> | file:<норм.имя> | chtz:<КОД>
    url   TEXT NOT NULL,
    title TEXT,
    kind  TEXT                  -- page | attachment | chtz_page
);
CREATE TABLE IF NOT EXISTS llm_usage (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    ts                TEXT NOT NULL,
    user_id           INTEGER,
    username          TEXT,
    chat_id           INTEGER,
    kind              TEXT,      -- ask | find | digest | tasks | close
    question          TEXT,
    model             TEXT,
    prompt_tokens     INTEGER,
    cached_tokens     INTEGER,
    completion_tokens INTEGER,
    reasoning_tokens  INTEGER,
    total_tokens      INTEGER,
    cost_usd          REAL,
    elapsed_s         REAL
);
CREATE INDEX IF NOT EXISTS idx_usage_user ON llm_usage(user_id);
CREATE INDEX IF NOT EXISTS idx_usage_ts   ON llm_usage(ts);
CREATE TABLE IF NOT EXISTS dialog (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    ts       TEXT NOT NULL,
    chat_id  INTEGER,
    user_id  INTEGER,
    question TEXT,
    answer   TEXT
);
CREATE INDEX IF NOT EXISTS idx_dialog_who ON dialog(chat_id, user_id, id);
CREATE TABLE IF NOT EXISTS emb_cache (
    key     TEXT PRIMARY KEY,   -- md5 нормализованного текста
    vector  BLOB NOT NULL,
    dim     INTEGER,
    created TEXT,
    last_used TEXT,             -- когда вектор последний раз отдавался из кэша (для GC)
    hits    INTEGER DEFAULT 0   -- сколько раз использован
);
CREATE TABLE IF NOT EXISTS task (
    task_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    statement    TEXT NOT NULL,
    owner        TEXT,
    due          TEXT,
    chat_id      TEXT,
    source_chunk INTEGER,
    created_at   TEXT,
    status       TEXT NOT NULL DEFAULT 'open',   -- open | done | maybe_done
    closed_at    TEXT,
    closed_by    TEXT,
    evidence     TEXT,                            -- ссылка/цитата подтверждения
    evidence_chunk INTEGER,
    confidence   REAL,
    UNIQUE (statement, source_chunk)
);
CREATE INDEX IF NOT EXISTS idx_task_status ON task(status);
CREATE INDEX IF NOT EXISTS idx_task_chat ON task(chat_id);
"""

FTS_SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
    text_lemma,
    content='chunks',
    content_rowid='id',
    tokenize="unicode61 remove_diacritics 2"
);
"""


def connect() -> sqlite3.Connection:
    config.KB_DIR.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(config.DB_PATH, timeout=20)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    # ингест и поручения пишут подолгу: читатель не должен падать с "database is locked"
    con.execute("PRAGMA busy_timeout=15000")
    # схема доводится до текущей версии на существующей базе: без этого новый объект
    # (chunk_codes) появился бы только после полной пересборки, а поиск по коду падал бы
    if not con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chunk_codes'").fetchone():
        init_schema(con)
    return con


def init_schema(con: sqlite3.Connection) -> None:
    con.executescript(SCHEMA)
    con.executescript(FTS_SCHEMA)
    # мягкие миграции: колонки, добавленные позже
    for ddl in ("ALTER TABLE task ADD COLUMN status_note TEXT",
                "ALTER TABLE task ADD COLUMN updated_at TEXT",
                "ALTER TABLE llm_usage ADD COLUMN t_embed_ms REAL",
                "ALTER TABLE llm_usage ADD COLUMN t_search_ms REAL",
                "ALTER TABLE llm_usage ADD COLUMN t_llm_ms REAL",
                "ALTER TABLE emb_cache ADD COLUMN last_used TEXT",
                "ALTER TABLE emb_cache ADD COLUMN hits INTEGER DEFAULT 0"):
        try:
            con.execute(ddl)
        except sqlite3.OperationalError:
            pass
    # chunk_codes появилась позже chunks: на существующей базе наполняем её сразу,
    # иначе первый же поиск по коду не найдёт ничего
    try:
        empty = con.execute("SELECT COUNT(*) FROM chunk_codes").fetchone()[0] == 0
        have = con.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
        if empty and have:
            n = rebuild_codes(con)
            if os.environ.get("KB_VERBOSE"):
                print(f"chunk_codes: наполнено {n} записей из {have} чанков", flush=True)
    except sqlite3.OperationalError:
        pass
    con.commit()


def reset(con: sqlite3.Connection) -> None:
    con.executescript("DROP TABLE IF EXISTS chunks_fts; DROP TABLE IF EXISTS chunks; "
                      "DROP TABLE IF EXISTS meta;")
    con.commit()
    init_schema(con)


def insert_chunks(con: sqlite3.Connection, rows: list[dict]) -> None:
    con.executemany(
        """INSERT INTO chunks (source, doc_id, doc_title, page, chunk_no, chars,
                               text, text_lemma, chtz, bp_code, bp_codes, bp_name, codes,
                               ft_codes, fr_codes, fr_title, author, origin,
                               search_lc, meta_json)
           VALUES (:source, :doc_id, :doc_title, :page, :chunk_no, :chars,
                   :text, :text_lemma, :chtz, :bp_code, :bp_codes, :bp_name, :codes,
                   :ft_codes, :fr_codes, :fr_title, :author, :origin,
                   :search_lc, :meta_json)""",
        rows,
    )
    con.commit()


def rebuild_fts(con: sqlite3.Connection) -> None:
    con.execute("INSERT INTO chunks_fts(chunks_fts) VALUES('rebuild')")
    con.commit()


def rebuild_codes(con: sqlite3.Connection) -> int:
    """Перестроить нормализованную таблицу кодов `chunk_codes` из `chunks`.

    Источник — те же три поля, что фильтровал прежний LIKE (`fr_codes`, `ft_codes`,
    `chtz`), плюс `codes`: там лежат нормализованные коды процессов (`ПРД.1.7`), и без
    них поиск по коду процесса («ПРД.01.07») перестаёт находить чанк — раньше он
    работал случайно, потому что код процесса ошибочно попадал в `ft_codes`.
    """
    con.execute("DELETE FROM chunk_codes")
    rows = con.execute(
        "SELECT id, chtz, fr_codes, ft_codes, codes FROM chunks").fetchall()
    batch: list[tuple[int, str, str]] = []
    for cid, chtz, frs, fts, codes in rows:
        if chtz:
            batch.append((cid, "chtz", str(chtz).strip().upper()))
        for kind, raw in (("fr", frs), ("ft", fts)):
            for code in (raw or "").split(","):
                code = code.strip().upper()
                if code:
                    batch.append((cid, kind, code))
        for code in (codes or "").split(","):
            code = code.strip().upper()
            if "." in code:
                batch.append((cid, "bp", code))
    con.executemany(
        "INSERT INTO chunk_codes(chunk_id, kind, code) VALUES (?,?,?)", batch)
    con.commit()
    return con.execute("SELECT COUNT(*) FROM chunk_codes").fetchone()[0]


def save_vectors(mat: np.ndarray) -> None:
    config.KB_DIR.mkdir(parents=True, exist_ok=True)
    np.save(config.VEC_PATH, mat.astype(np.float32))


def load_vectors() -> np.ndarray:
    return np.load(config.VEC_PATH, mmap_mode="r")


def set_meta(con: sqlite3.Connection, **kv) -> None:
    con.executemany("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                    [(k, json.dumps(v, ensure_ascii=False)) for k, v in kv.items()])
    con.commit()


def get_meta(con: sqlite3.Connection) -> dict:
    return {r["key"]: json.loads(r["value"]) for r in con.execute("SELECT key, value FROM meta")}


def log_usage(con, *, user_id=None, username=None, chat_id=None, kind="ask",
              question=None, model=None, usage=None, elapsed=None, timings=None) -> None:
    """Пишет расход по одному вызову модели: кэш, reasoning, стоимость и фазы времени."""
    usage = usage or {}
    timings = timings or {}
    out_details = usage.get("completion_tokens_details") or {}
    in_details = usage.get("prompt_tokens_details") or {}
    con.execute(
        """INSERT INTO llm_usage (ts, user_id, username, chat_id, kind, question, model,
                                  prompt_tokens, cached_tokens, completion_tokens,
                                  reasoning_tokens, total_tokens, cost_usd, elapsed_s,
                                  t_embed_ms, t_search_ms, t_llm_ms)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (datetime.now().isoformat(timespec="seconds"), user_id, username, chat_id, kind,
         (question or "")[:500], model,
         usage.get("prompt_tokens"), in_details.get("cached_tokens"),
         usage.get("completion_tokens"), out_details.get("reasoning_tokens"),
         usage.get("total_tokens"), usage.get("cost"), elapsed,
         timings.get("t_embed_ms"), timings.get("t_search_ms"), timings.get("t_llm_ms")))
    con.commit()


def usage_by_user(con, days: int = 30) -> list[dict]:
    """Сводка расходов по авторам вопросов."""
    rows = con.execute(
        """SELECT COALESCE(username, 'id:' || user_id) AS who,
                  COUNT(*) AS requests,
                  COALESCE(SUM(prompt_tokens), 0) AS tokens_in,
                  COALESCE(SUM(cached_tokens), 0) AS tokens_cached,
                  COALESCE(SUM(completion_tokens), 0) AS tokens_out,
                  COALESCE(SUM(reasoning_tokens), 0) AS tokens_reasoning,
                  ROUND(COALESCE(SUM(cost_usd), 0), 4) AS cost_usd,
                  ROUND(COALESCE(SUM(elapsed_s), 0), 1) AS seconds
           FROM llm_usage
           WHERE ts >= date('now', ?)
           GROUP BY who
           ORDER BY cost_usd DESC""",
        (f"-{int(days)} days",)).fetchall()
    return [dict(r) for r in rows]


def usage_total(con, days: int = 30) -> dict:
    row = con.execute(
        """SELECT COUNT(*) AS requests,
                  COALESCE(SUM(prompt_tokens), 0) AS tokens_in,
                  COALESCE(SUM(cached_tokens), 0) AS tokens_cached,
                  COALESCE(SUM(completion_tokens), 0) AS tokens_out,
                  COALESCE(SUM(reasoning_tokens), 0) AS tokens_reasoning,
                  ROUND(COALESCE(SUM(cost_usd), 0), 4) AS cost_usd,
                  ROUND(COALESCE(SUM(elapsed_s), 0), 1) AS seconds
           FROM llm_usage WHERE ts >= date('now', ?)""",
        (f"-{int(days)} days",)).fetchone()
    return dict(row) if row else {}


def add_dialog(con, *, chat_id=None, user_id=None, question="", answer="") -> None:
    con.execute("INSERT INTO dialog (ts, chat_id, user_id, question, answer) VALUES (?,?,?,?,?)",
                (datetime.now().isoformat(timespec="seconds"), chat_id, user_id,
                 (question or "")[:500], (answer or "")[:800]))
    con.commit()


def last_dialog(con, *, chat_id=None, user_id=None, limit: int = 2) -> list[dict]:
    """Последние вопросы диалога — для уточнений вида «а там что?»."""
    rows = con.execute(
        """SELECT question, answer, ts FROM dialog
           WHERE chat_id = ? AND user_id = ? ORDER BY id DESC LIMIT ?""",
        (chat_id, user_id, int(limit))).fetchall()
    return [dict(r) for r in reversed(rows)]


def get_embeddings(con, keys: list[str]) -> dict[str, "np.ndarray"]:
    """Векторы из кэша по списку ключей (md5 текста)."""
    if not keys:
        return {}
    out: dict[str, np.ndarray] = {}
    step = 500
    for i in range(0, len(keys), step):
        part = keys[i:i + step]
        marks = ",".join("?" * len(part))
        for row in con.execute(f"SELECT key, vector FROM emb_cache WHERE key IN ({marks})", part):
            out[row["key"]] = np.frombuffer(row["vector"], dtype=np.float32)
    return out


def put_embeddings(con, items: list[tuple[str, "np.ndarray"]]) -> None:
    """Пишет векторы в кэш. Кэш не критичен: если база занята — просто пропускаем запись,
    иначе поиск падает с «database is locked» во время долгого ингеста."""
    now = datetime.now().isoformat(timespec="seconds")
    try:
        con.executemany(
            "INSERT OR REPLACE INTO emb_cache (key, vector, dim, created, last_used, hits) "
            "VALUES (?,?,?,?,?,0)",
            [(key, np.asarray(vec, dtype=np.float32).tobytes(), int(len(vec)), now, now)
             for key, vec in items])
        con.commit()
    except sqlite3.OperationalError:
        pass


def touch_embeddings(con, keys: list[str]) -> None:
    """Отметить использование векторов: по `last_used` сборщик мусора решает, что удалять.

    Пишем без транзакции на ключ — один UPDATE на пачку. Ошибку блокировки глотаем:
    отметка нужна только для GC, из-за неё поиск падать не должен.
    """
    if not keys:
        return
    now = datetime.now().isoformat(timespec="seconds")
    try:
        for i in range(0, len(keys), 500):
            part = keys[i:i + 500]
            marks = ",".join("?" * len(part))
            con.execute(
                f"UPDATE emb_cache SET last_used=?, hits=COALESCE(hits, 0) + 1 "
                f"WHERE key IN ({marks})", [now, *part])
        con.commit()
    except sqlite3.OperationalError:
        pass


def gc_embeddings(con, keep: set[str], days: int = 30) -> dict:
    """Удалить из кэша векторы, не участвовавшие в текущей сборке и не использованные `days` дней.

    Зачем: ключ — md5 текста, поэтому каждая правка текста (шапка письма, перегенерация резюме,
    другая нарезка) оставляет в кэше мёртвый вектор, а сам текст нигде не хранится — восстановить
    смысл орфана потом нельзя. Без сборки мусора кэш растёт вечно (на 15.11 было 28 тыс. лишних
    векторов ≈ 115 МБ). `keep` — ключи всех текстов, переданных в эмбеддер при этой сборке.
    """
    cutoff = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
    cand = [r[0] for r in con.execute(
        "SELECT key FROM emb_cache WHERE COALESCE(last_used, created) < ?", (cutoff,))]
    victims = [k for k in cand if k not in keep]
    deleted = 0
    try:
        for i in range(0, len(victims), 4000):
            part = victims[i:i + 4000]
            marks = ",".join("?" * len(part))
            con.execute(f"DELETE FROM emb_cache WHERE key IN ({marks})", part)
            deleted += len(part)
        con.commit()
    except sqlite3.OperationalError as e:
        return {"error": str(e), "deleted": deleted, "candidates": len(cand)}
    left = con.execute("SELECT COUNT(*) FROM emb_cache").fetchone()[0]
    return {"days": days, "candidates": len(cand), "deleted": deleted,
            "kept_in_index": len(cand) - len(victims), "left": left}


def stats(con: sqlite3.Connection) -> dict:
    out: dict = {}
    for r in con.execute("SELECT source, COUNT(*) n, SUM(chars) chars FROM chunks GROUP BY source"):
        out[r["source"]] = {"chunks": r["n"], "chars": r["chars"]}
    out["total"] = sum(v["chunks"] for v in out.values() if isinstance(v, dict))
    out["с кодами ФР"] = con.execute(
        "SELECT COUNT(*) FROM chunks WHERE fr_codes IS NOT NULL AND fr_codes != ''").fetchone()[0]
    return out


def get_chunks(con: sqlite3.Connection, ids: list[int]) -> dict[int, dict]:
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    rows = con.execute(f"SELECT * FROM chunks WHERE id IN ({marks})", ids).fetchall()
    return {r["id"]: dict(r) for r in rows}
