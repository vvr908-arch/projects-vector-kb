"""Хранилище: SQLite (метаданные + FTS5) и numpy-матрица векторов."""
from __future__ import annotations

import json
import os
import pathlib
import re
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
-- Confluence: дерево пространство → раздел → страница строится по meta_json, и без
-- индексов каждый такой срез — скан таблицы. Пространство в meta_json повторяет
-- source ('confluence:<SPACE>'), но остаётся и отдельным полем: запрос «все страницы
-- пространства» не должен зависеть от формата source.
CREATE INDEX IF NOT EXISTS idx_chunks_space
    ON chunks(json_extract(meta_json, '$.space'));
CREATE INDEX IF NOT EXISTS idx_chunks_section
    ON chunks(json_extract(meta_json, '$.section'));
-- нормализованные коды ЧТЗ/ФР/ФТ по одному в строке: фильтр по коду иначе сканирует
-- таблицу через (',' || fr_codes || ',') LIKE '%,КОД,%' — 4.5 с на запрос при 35 тыс. строк
CREATE TABLE IF NOT EXISTS chunk_codes (
    chunk_id INTEGER NOT NULL,
    kind     TEXT NOT NULL,             -- fr | ft | chtz
    code     TEXT NOT NULL              -- верхний регистр
);
CREATE INDEX IF NOT EXISTS idx_cc_code  ON chunk_codes(code, kind);
CREATE INDEX IF NOT EXISTS idx_cc_chunk ON chunk_codes(chunk_id);
-- kind='attach' — имена вложений письма, по одному в строке (code = нормализованное имя:
-- нижний регистр, ё→е, разделители сведены к пробелу). Отдельной таблицы не заводим:
-- измерение `kind` в chunk_codes уже есть (fr|ft|chtz|bp), и вложение — такое же
-- «значение, по которому фильтруют», а не самостоятельная сущность. Имя файла без этого
-- живёт только в meta_json, и поиск по нему («ПМИ_v4.xlsx») шёл бы LIKE-сканом по JSON.
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
-- Исключение из поиска: источник, файл или фрагмент, признанный устаревшим либо
-- ошибочным. Запись физически остаётся в базе (вложения, ссылки, история), но поиск
-- её не отдаёт — исключение снимается одной кнопкой, без переингеста.
CREATE TABLE IF NOT EXISTS exclusion (
    kind     TEXT NOT NULL,             -- source | section | chat | doc | chunk
    key      TEXT NOT NULL,             -- slug источника | путь раздела | doc_id | id фрагмента
    reason   TEXT,                      -- «устарело», «ошибки в данных»
    created  TEXT NOT NULL,
    mode     TEXT DEFAULT 'hide',       -- hide — скрыть; show — вернуть точкой поверх скрытого
    PRIMARY KEY (kind, key)
);
-- Люди: одно лицо приходит в разном написании («Малов В.А.», «Малов В.»,
-- «Малов Василий»). Ключ — фамилия + первая буква имени, отображаемое имя —
-- самое полное, прочие написания лежат в aliases.
CREATE TABLE IF NOT EXISTS person (
    key      TEXT PRIMARY KEY,
    name     TEXT NOT NULL,
    aliases  TEXT,                      -- JSON-список написаний
    sources  TEXT                       -- через запятую: chat, email, chtz
);
-- Материализованный список скрытых фрагментов. Считать его коррелированными
-- подзапросами на каждом поиске — 4 с на запрос; после изменения исключений
-- список пересобирается один раз, а поиск проверяет id по индексу.
CREATE TABLE IF NOT EXISTS hidden_chunk (id INTEGER PRIMARY KEY);
-- Ручная метка проекта поверх автоматической. Сборка рассчитывает проект из эпизодов,
-- поэтому правка хранится отдельно и применяется после каждой пересборки.
CREATE TABLE IF NOT EXISTS project_override (
    kind     TEXT NOT NULL,             -- source | thread | chat | doc | chunk
    key      TEXT NOT NULL,
    project  TEXT NOT NULL,
    created  TEXT NOT NULL,
    PRIMARY KEY (kind, key)
);
-- Ручное название документа поверх автоматического. У PDF в doc_title попадает первая
-- строка титула («U B C P O L I C Y S T U D I O …»), у письма — тема разговора: такие
-- имена правятся в дереве панели, и правка переживает пересборку индекса.
-- Ключ — как у узла дерева: у книг (ПМИ/Excel) это `meta.file`, у почты — цепочка,
-- у остальных — `doc_id`.
CREATE TABLE IF NOT EXISTS doc_title_override (
    source  TEXT NOT NULL,
    doc_id  TEXT NOT NULL,
    title   TEXT NOT NULL,
    auto    TEXT,                       -- прежнее (автоматическое) имя: вернуть «как было»
    created TEXT NOT NULL,
    PRIMARY KEY (source, doc_id)
);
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
    _ensure_schema(con)
    return con


_schema_ready: set = set()


def _ensure_schema(con: sqlite3.Connection) -> None:
    """Догнать схему на живой базе (новые таблицы и колонки) — один раз за процесс.

    `init_schema` вызывался только для пустой базы, поэтому таблицы `person`,
    `exclusion` и колонка `exclusion.mode` на существующей базе не появлялись вовсе,
    и «включить подраздел поверх скрытого раздела» падало на отсутствующей колонке.
    """
    key = str(getattr(config, "DB_PATH", "?"))
    if key in _schema_ready:
        return
    init_schema(con)
    _schema_ready.add(key)


def init_schema(con: sqlite3.Connection) -> None:
    con.executescript(SCHEMA)
    con.executescript(FTS_SCHEMA)
    # Индекс по метке проекта: счётчики проекта в дереве и список проектов считаются
    # `json_extract(meta_json,'$.project')` по всей базе. Без индекса это полный проход
    # с разбором JSON в каждой строке (0,8–2,4 с на раскрытие ветки), с индексом — обход
    # индекса. Создаётся один раз, дальше `IF NOT EXISTS` мгновенный.
    try:
        con.execute("CREATE INDEX IF NOT EXISTS idx_chunks_project "
                    "ON chunks(json_extract(meta_json,'$.project'))")
    except sqlite3.OperationalError:
        pass
    # Покрывающий индекс для агрегатов корпуса (`GROUP BY source` в списке источников):
    # `idx_chunks_doc(source, doc_id)` не покрывал fr_codes/origin, и каждый агрегат тянул
    # полноширинные строки (замер: 20,7 с вместо 0,15 с на 44 тыс. фрагментов).
    try:
        con.execute("CREATE INDEX IF NOT EXISTS idx_chunks_src_agg "
                    "ON chunks(source, doc_id, fr_codes, origin)")
    except sqlite3.OperationalError:
        pass
    # Дерево ПМИ/Excel группирует по `$.file` (книга), и без индекса это 20 с на ветку:
    # json_extract по каждой строке корпуса Excel.
    try:
        con.execute("CREATE INDEX IF NOT EXISTS idx_chunks_file "
                    "ON chunks(json_extract(meta_json,'$.file'))")
    except sqlite3.OperationalError:
        pass
    # мягкие миграции: колонки, добавленные позже
    for ddl in ("ALTER TABLE task ADD COLUMN status_note TEXT",
                "ALTER TABLE task ADD COLUMN updated_at TEXT",
                "ALTER TABLE llm_usage ADD COLUMN t_embed_ms REAL",
                "ALTER TABLE llm_usage ADD COLUMN t_search_ms REAL",
                "ALTER TABLE llm_usage ADD COLUMN t_llm_ms REAL",
                "ALTER TABLE emb_cache ADD COLUMN last_used TEXT",
                "ALTER TABLE emb_cache ADD COLUMN hits INTEGER DEFAULT 0",
                # перекрытие «скрыт раздел — включён файл внутри»: без колонки режима
                # точечное включение невозможно
                "ALTER TABLE exclusion ADD COLUMN mode TEXT DEFAULT 'hide'"):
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
        else:
            # измерение `attach` появилось позже остальных кодов: на готовой базе его надо
            # донести, иначе поиск по имени вложения и фильтр «с вложением» не работают
            # до следующей полной пересборки
            have_att = con.execute(
                "SELECT COUNT(*) FROM chunk_codes WHERE kind IN ('attach', 'attach_img')").fetchone()[0]
            if not have_att and have:
                m = rebuild_attachments(con)
                if os.environ.get("KB_VERBOSE"):
                    print(f"chunk_codes/attach: наполнено {m} имён вложений", flush=True)
    except sqlite3.OperationalError:
        pass
    con.commit()


def reset(con: sqlite3.Connection) -> None:
    con.executescript("DROP TABLE IF EXISTS chunks_fts; DROP TABLE IF EXISTS chunks; "
                      "DROP TABLE IF EXISTS meta;")
    con.commit()
    init_schema(con)


# --------------------------------------------------------- атомарная пересборка
# Полная сборка идёт в отдельные файлы, живой индекс не трогается: раньше `reset()`
# ронял таблицы в рабочей базе, и обрыв сборки (таймаут, Ctrl-C, падение) оставлял
# корпус недописанным — 24.11 осталось 37 562 чанка против матрицы на 44 751 строку.

_STAGING_STACK: list[tuple] = []


def staging_paths(db: pathlib.Path, vec: pathlib.Path):
    """Временно направить базу и матрицу в файлы сборки (см. `build.build`)."""
    import contextlib

    @contextlib.contextmanager
    def _ctx():
        old = (config.DB_PATH, config.VEC_PATH)
        _STAGING_STACK.append(old)
        config.DB_PATH, config.VEC_PATH = db, vec
        try:
            yield db, vec
        finally:
            config.DB_PATH, config.VEC_PATH = old
            _STAGING_STACK.pop()

    return _ctx()


def verify_build(db: pathlib.Path, vec: pathlib.Path) -> tuple[bool, str]:
    """Проверить собранные файлы ДО подмены живого индекса."""
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            chunks = con.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
            fts = con.execute("SELECT COUNT(*) FROM chunks_fts").fetchone()[0]
            sources = con.execute("SELECT COUNT(DISTINCT source) FROM chunks").fetchone()[0]
        finally:
            con.close()
    except sqlite3.Error as e:
        return False, f"собранная база не читается: {e}"
    try:
        rows = int(np.load(vec, mmap_mode="r").shape[0])
    except Exception as e:                      # noqa: BLE001
        return False, f"матрица векторов не читается: {type(e).__name__}: {e}"
    if chunks <= 0:
        return False, "в собранной базе нет чанков"
    if rows != chunks:
        return False, f"векторов {rows}, чанков {chunks} — индексы разъехались"
    if fts <= 0:
        return False, "полнотекстовый индекс пуст"
    return True, f"чанков {chunks}, источников {sources}, векторов {rows}"


def promote_index(live_db: pathlib.Path, live_vec: pathlib.Path,
                  new_db: pathlib.Path, new_vec: pathlib.Path) -> tuple[bool, str]:
    """Подменить живой индекс собранным. Живой файл уходит в `.prev`.

    На Windows подмена невозможна, если файл держит открытым панель/бот; в этом случае
    пишется маркер `.swap-pending.json`, и подмена выполнится при следующем старте
    (`apply_pending_swap`) — собранный индекс не пропадает.
    """
    marker = config.KB_DIR / ".swap-pending.json"
    # 1) Чекпоинт собранной базы: всё, что лежит в её WAL, должно попасть в основной файл,
    #    иначе перенос одного `kb.sqlite` теряет несохранённые страницы.
    try:
        _c = sqlite3.connect(new_db, timeout=20)
        try:
            _c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            _c.close()
    except sqlite3.Error:
        pass
    # 2) Убрать WAL/SHM ПРЕЖНЕЙ базы. Оставленный рядом чужой WAL делает новую базу
    #    нечитаемой: «database disk image is malformed» (поймано на первой атомарной сборке).
    for suffix in ("-wal", "-shm"):
        old_side = pathlib.Path(str(live_db) + suffix)
        if old_side.exists():
            try:
                old_side.replace(str(live_db) + ".prev" + suffix)
            except OSError:
                try:
                    old_side.unlink()
                except OSError:
                    pass
    for suffix in ("-wal", "-shm"):
        new_side = pathlib.Path(str(new_db) + suffix)
        if new_side.exists():
            try:
                new_side.unlink()
            except OSError:
                pass
    try:
        if live_db.exists():
            os.replace(live_db, str(live_db) + ".prev")
        os.replace(new_db, live_db)
        if live_vec.exists():
            os.replace(live_vec, str(live_vec) + ".prev")
        os.replace(new_vec, live_vec)
    except OSError as e:
        try:
            marker.write_text(json.dumps({"db": str(new_db), "vec": str(new_vec),
                                          "error": f"{type(e).__name__}: {e}"}),
                              encoding="utf-8")
        except OSError:
            pass
        return False, f"живой индекс занят: {type(e).__name__}. Собранный оставлен, подменится при старте"
    try:
        marker.unlink()
    except OSError:
        pass
    return True, "индекс подменён"


# Таблицы, которые НЕ выводятся из корпуса и обязаны переезжать в собираемую базу.
# Атомарная сборка стартует с пустого файла (`kb.build.sqlite`), поэтому всё, что
# лежит в том же файле и создано не сборкой, иначе пропадает после каждой пересборки:
#   emb_cache        — кэш векторов (иначе пересчёт всего корпуса),
#   doc_links        — ссылки на страницы и вложения Confluence (иначе у всех фрагментов
#                      пропадает «Источник»: url_for_hit не находит ни page/file/chtz,
#                      ни запасной «Реестр ТЗ»),
#   exclusion        — ручные исключения из поиска,
#   hidden_chunk     — материализованный список скрытых (согласован с exclusion),
#   project_override — ручные метки проекта поверх автоматических,
#   doc_title_override — ручные названия документов поверх автоматических,
#   person           — справочник лиц с алиасами,
#   llm_usage        — журнал расхода модели (история, восстановлению не подлежит),
#   dialog           — история вопросов-ответов бота,
#   task             — поручения (статусы done/closed — ручные).
CARRY_TABLES: tuple[str, ...] = (
    "emb_cache", "doc_links", "exclusion", "hidden_chunk", "project_override",
    "doc_title_override", "person", "llm_usage", "dialog", "task",
)


def copy_table(src_db: pathlib.Path, dst_db: pathlib.Path, table: str) -> int:
    """Перенести таблицу из живой базы в собираемую (см. `CARRY_TABLES`).

    Кэш эмбеддингов живёт ВНУТРИ базы корпуса, а атомарная сборка стартует с пустого
    файла — без переноса каждый сбор пересчитывал бы векторы для всего корпуса
    (замер: 33 920 «новых» векторов на 37 тыс. чанков вместо десятков новых).
    По той же причине переносятся ссылки, исключения, метки и журналы — они тоже
    лежат в файле базы, но собираются не сборкой.
    """
    if not src_db.exists() or not dst_db.exists():
        return 0
    con = sqlite3.connect(dst_db, timeout=20)
    try:
        con.execute("ATTACH DATABASE ? AS src", (str(src_db),))
        have = con.execute(
            f"SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='{table}'").fetchone()[0]
        if not have:
            return 0
        cols = [r[1] for r in con.execute(f"PRAGMA src.table_info({table})")]
        collist = ", ".join(f'"{c}"' for c in cols)
        con.execute(f'INSERT OR IGNORE INTO {table} ({collist}) '
                    f'SELECT {collist} FROM src.{table}')
        con.commit()
        return con.total_changes
    except sqlite3.Error:
        return 0
    finally:
        try:
            con.execute("DETACH DATABASE src")
        except sqlite3.Error:
            pass
        con.close()


def apply_pending_swap() -> tuple[bool, str]:
    """Выполнить отложенную подмену индекса, если прошлая сборка не смогла."""
    marker = config.KB_DIR / ".swap-pending.json"
    if not marker.exists():
        return False, "нет отложенной подмены"
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return False, f"маркер не читается: {e}"
    new_db, new_vec = pathlib.Path(data["db"]), pathlib.Path(data["vec"])
    if not new_db.exists():
        marker.unlink(missing_ok=True)
        return False, "собранных файлов уже нет — подмена отменена"
    return promote_index(config.DB_PATH, config.VEC_PATH, new_db, new_vec)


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


_ATT_SPLIT = re.compile(r"[^0-9a-zа-я]+")
_IMG_EXT = {"png", "jpg", "jpeg", "gif", "bmp", "webp", "svg", "ico", "tif", "tiff", "emf", "wmf"}
DOC_ATTACH = "attach"


def attachment_kind(name, content_type: str = "") -> str:
    """`attach` — документ (xlsx/docx/pdf/…), `attach_img` — картинка подписи/инлайна.

    В письмах Exchange почти всегда висят `image001.png`, `pastedimage.png`, GUID-аватары:
    это подписи и логотипы, а не вложения. Если считать их вложениями, флаг
    `has_attachments` горит у половины переписки, а письмо-подпись на 200 символов
    перестаёт быть «огрызком» и лезет в топ. Картинки поэтому лежат отдельным
    измерением — их видно, но они не выдают письмо за «письмо с файлом».
    """
    ext = ""
    base = str(name or "").strip()
    if "." in base:
        ext = base.rsplit(".", 1)[-1].lower()
    ct = (content_type or "").lower()
    if ct.startswith("image/") or ext in _IMG_EXT:
        return "attach_img"
    return DOC_ATTACH


def norm_attachment(name) -> str:
    """Имя файла → нормализованная строка для поиска и фильтра.

    Нижний регистр, ё→е, все разделители (`_`, `-`, точка, скобки) сведены к пробелу:
    «ПМИ_v4.xlsx» и запрос «пми v4» дают одну строку, и подчёркивания не мешают
    совпадению. Расширение остаётся в строке как отдельный токен — запрос с `.xlsx`
    и без него одинаково попадает в `LIKE '%…%'`.
    """
    s = str(name or "").strip().lower().replace("ё", "е")
    return " ".join(_ATT_SPLIT.sub(" ", s).split())


def rebuild_attachments(con: sqlite3.Connection) -> int:
    """Перестроить измерение `attach` в `chunk_codes` из `meta_json.attachments`.

    Имя вложения хранится нормализованным (`norm_attachment`), потому что искать по нему
    надо так же, как по коду: точным совпадением нормализованных строк, без LIKE-скана
    по JSON каждого письма. Отображаемое имя остаётся в `meta_json` и достаётся только
    для тех фрагментов, которые попали в выдачу (`search.attachment_names`).
    """
    con.execute("DELETE FROM chunk_codes WHERE kind IN ('attach', 'attach_img')")
    rows = con.execute(
        "SELECT id, meta_json FROM chunks WHERE meta_json LIKE '%\"attachments\"%'").fetchall()
    seen: set[tuple[int, str, str]] = set()
    for cid, raw in rows:
        try:
            meta = json.loads(raw or "{}")
        except (TypeError, ValueError):
            continue
        for att in (meta.get("attachments") or []):
            name = att.get("name") if isinstance(att, dict) else att
            ctype = (att.get("content_type") if isinstance(att, dict) else "") or ""
            norm = norm_attachment(name)
            if norm:
                seen.add((int(cid), attachment_kind(name, ctype), norm))
    con.executemany(
        "INSERT INTO chunk_codes(chunk_id, kind, code) VALUES (?,?,?)",
        [(cid, kind, norm) for cid, kind, norm in sorted(seen)])
    con.commit()
    return len(seen)


def rebuild_codes(con: sqlite3.Connection) -> int:
    """Перестроить нормализованную таблицу кодов `chunk_codes` из `chunks`.

    Источник — те же три поля, что фильтровал прежний LIKE (`fr_codes`, `ft_codes`,
    `chtz`), плюс `codes`: там лежат нормализованные коды процессов (`ПРД.1.7`), и без
    них поиск по коду процесса («ПРД.01.07») перестаёт находить чанк — раньше он
    работал случайно, потому что код процесса ошибочно попадал в `ft_codes`.

    Имена вложений живут в этой же таблице (`kind='attach'`): DELETE выше чистит все
    измерения сразу, поэтому перестройка вложений вызывается здесь же — иначе после
    любой пересборки поиск по имени файла молча перестал бы находить письма.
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
    rebuild_attachments(con)          # DELETE выше стёр и измерение вложений
    return con.execute("SELECT COUNT(*) FROM chunk_codes").fetchone()[0]


def save_vectors(mat: np.ndarray) -> None:
    """Записать матрицу атомарно: временный файл + замена.

    Прямой `np.save` в существующий файл на Windows падает с `OSError 22`, если этот
    файл уже открыт через mmap (так его держит поиск в том же процессе). Запись
    во временный файл и `os.replace` решают это и заодно не оставляют полуфайл
    при обрыве.
    """
    config.KB_DIR.mkdir(parents=True, exist_ok=True)
    tmp = config.VEC_PATH.with_name(config.VEC_PATH.name + ".tmp.npy")
    np.save(tmp, mat.astype(np.float32))
    try:
        os.replace(tmp, config.VEC_PATH)
    except OSError:
        # mmap всё ещё держит целевой файл — отпускаем ссылки и пробуем ещё раз
        import gc
        gc.collect()
        os.replace(tmp, config.VEC_PATH)


def load_vectors() -> np.ndarray:
    if not config.VEC_PATH.exists():
        # Сообщение должно быть действием, а не путём: этот текст доходит до панели.
        raise FileNotFoundError(
            f"матрица векторов не найдена: {config.VEC_PATH}. Индекс без эмбеддингов — "
            f"пересоберите его: python -m kb.cli build")
    return np.load(config.VEC_PATH, mmap_mode="r")


def set_meta(con: sqlite3.Connection, **kv) -> None:
    con.executemany("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                    [(k, json.dumps(v, ensure_ascii=False)) for k, v in kv.items()])
    con.commit()


def get_meta(con: sqlite3.Connection) -> dict:
    out = {}
    for r in con.execute("SELECT key, value FROM meta"):
        try:
            out[r["key"]] = json.loads(r["value"])
        except (TypeError, ValueError):
            # значение, записанное в обход set_meta, не должно ронять диагностику
            out[r["key"]] = r["value"]
    return out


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
