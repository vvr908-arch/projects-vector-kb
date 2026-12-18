# -*- coding: utf-8 -*-
"""Сервисный слой GUI: то, что веб-морда вызывает вместо CLI.

Зачем отдельный модуль: логика «найти → сгруппировать → подписать источник»
уже написана в `cli.py`, `tui.py` и `bot.py`. Веб-сервер не должен повторять её
четвёртый раз — он вызывает готовые `search.hybrid`, `ask.ask`, `store`, `links`.

Здесь только:
  * приведение выдачи к плоскому JSON для браузера;
  * кэш повторных запросов (одни и те же вопросы идут пачками);
  * один аккуратный вход для каждого экрана: дерево, карточка фрагмента, поиск, синтез.

Соединения SQLite открываются на вызов и закрываются: многопоточный сервер не может
делить одно соединение между потоками (`SQLite objects created in a thread…`).
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from collections import OrderedDict

from . import ask as ask_mod
from . import config, doc_titles, embed, links, projects, ref_links, store
from . import research as research_mod
from . import search

SNIPPET_CHARS = 320
SECTION_NONE = "__none__"   # спецзначение: фрагменты Confluence без раздела
CACHE_TTL = 600.0          # секунд: повторный вопрос из той же сессии
# Списки дерева меняются только сборкой корпуса, поэтому TTL_long, а устаревание
# отслеживается по mtime базы (см. _db_changed): при TTL=120 с раскрытие ветки после
# двух минут простоя снова считало документы по всей базе — это и читалось как «тупит».
TREE_TTL = 21600.0
CACHE_MAX = 128

_db_stamp: float = -1.0


def _db_changed() -> bool:
    """Изменился ли файл базы (или её WAL) с прошлой проверки — один stat, без открытия.

    В режиме WAL записи идут в `kb.sqlite-wal`, а mtime основного файла может не меняться:
    поэтому в отпечаток входят и mtime, и размер WAL. Открытие базы на чтение отпечаток
    не меняет (проверено), так что ложных сбросов кэша нет.
    """
    global _db_stamp
    base = str(config.DB_PATH)
    stamp = 0.0
    try:
        st = os.stat(base)
        stamp = st.st_mtime
    except OSError:
        return False
    try:
        st = os.stat(base + "-wal")
        stamp = max(stamp, st.st_mtime) + st.st_size * 1e-12
    except OSError:
        pass
    if _db_stamp < 0:
        _db_stamp = stamp
        return False
    if stamp != _db_stamp:
        _db_stamp = stamp
        return True
    return False

_search_cache: "OrderedDict[str, tuple[float, dict]]" = OrderedDict()
_tree_cache: "OrderedDict[str, tuple[float, list[dict]]]" = OrderedDict()
_cache_lock = threading.Lock()


# --------------------------------------------------------------------------- утилиты

def _meta(hit: dict) -> dict:
    try:
        return json.loads(hit.get("meta_json") or "{}")
    except (TypeError, ValueError):
        return {}


def _links_payload(meta: dict) -> list[dict]:
    """Ссылки фрагмента одним списком: `meta.links` + табличные `meta.urls`.

    `urls` — словарь «колонка → адрес» у построчных фрагментов реестров Confluence
    (его формирует `make_episodes._row_line`): одна ячейка со ссылкой — один адрес.
    `links` — произвольные гиперссылки документа (docx/pdf/html/xlsx), у них есть
    подпись. В карточке фрагмента это единый список кликабельных ссылок.
    """
    out: list[dict] = []
    seen: dict[str, dict] = {}
    for link in meta.get("links") or []:
        if not isinstance(link, dict):
            continue
        url = str(link.get("url") or "").strip()
        if not url:
            continue
        item = {"url": url, "text": str(link.get("text") or "")[:200]}
        if url not in seen:
            seen[url] = item
            out.append(item)
        elif item["text"] and not seen[url]["text"]:
            seen[url]["text"] = item["text"]
    urls = meta.get("urls")
    if isinstance(urls, dict):
        for name, url in urls.items():
            url = str(url or "").strip()
            if not url:
                continue
            if url in seen:
                if not seen[url]["text"]:
                    seen[url]["text"] = str(name)[:200]
                continue
            seen[url] = {"url": url, "text": str(name)[:200]}
            out.append(seen[url])
    return out[:30]


def _section(meta: dict) -> str:
    # полный путь важнее верхнего уровня: «Видео Встреч / Управляющий комитет» говорит,
    # откуда фрагмент, а «Видео Встреч» — только корень
    return str(meta.get("sections") or meta.get("section") or "").strip()


def _snippet(text: str, limit: int = SNIPPET_CHARS, query: str | None = None) -> str:
    """Начало текста без служебного заголовка в квадратных скобках.

    Фрагменты ЧТЗ начинаются с «[ЧТЗ ШЛГ08 · Раздел: … · часть 2 из 3]»; в выдаче
    раздел показан отдельной строкой, поэтому в сниппете он дублируется зря.

    С `query` окно сдвигается к первому совпадению: подсветка искомых слов в веб-выдаче
    и в ленте видна только там, где слово реально попало в сниппет (в TUI показывается
    весь чанк, поэтому там проблемы не было).
    """
    t = re.sub(r"^\[[^\]]{0,300}\]\s*", "", (text or "").strip())
    t = re.sub(r"\s+", " ", t)
    if query:
        low = t.lower()
        first = [p for p in (low.find(w) for w in _snippet_words(query)) if p >= 0]
        pos = min(first) if first else -1
        # совпадение близко к началу — обычный сниппет его и так содержит
        if pos > limit // 3:
            start = max(0, pos - limit // 4)
            space = t.find(" ", start)
            if 0 <= space < pos:
                start = space + 1
            cut = t[start:start + limit]
            space = cut.rfind(" ")
            if space > limit * 0.6:
                cut = cut[:space]
            return "…" + cut.strip() + "…"
    if len(t) <= limit:
        return t
    cut = t[:limit]
    space = cut.rfind(" ")
    return (cut[:space] if space > limit * 0.6 else cut) + "…"


_STOP_WORDS = {
    "как", "что", "для", "или", "при", "это", "все", "всё", "чем", "без", "под", "над",
    "про", "где", "так", "уже", "ещё", "его", "её", "они", "она", "оно", "тот", "эта",
    "эти", "этот", "ли", "бы", "же", "если", "когда", "нужно", "надо",
}


_TOKEN_RE = re.compile(r"[0-9A-Za-zА-Яа-яЁё]+(?:[.\-][0-9A-Za-zА-Яа-яЁё]+)*")


def _snippet_words(query: str | None) -> list[str]:
    """Значимые слова запроса — по ним сниппет центрируется вокруг совпадения.

    Служебные слова не берём: иначе окно сдвигалось бы к первому «как» в тексте,
    а не к искомому термину. Токен — буквы/цифры с точкой и дефисом внутри, поэтому
    код «КАЗ.07» остаётся одним словом. Длинные слова усекаем до основы: русская
    морфология иначе не даёт совпадения («спецификация» ≠ «спецификации»).
    """
    stems = []
    for w in _TOKEN_RE.findall(query or ""):
        w = w.lower()
        if len(w) < 3 or w in _STOP_WORDS:
            continue
        if any(ch.isdigit() for ch in w) or "." in w:
            stems.append(w)          # код вида КАЗ.07 / ПРД173 — ищем как есть
        elif len(w) <= 4:
            stems.append(w)
        else:
            stems.append(w[:-1] if len(w) <= 6 else w[:-2])
    return list(dict.fromkeys(stems))


def _iso_date(meta: dict) -> str:
    raw = str(meta.get("date_from") or "").strip()
    return raw[:10] if raw else ""


_SPEAKER_RE = re.compile(r"^\[(\d{2}\.\d{2} \d{2}:\d{2})\s+(.+?)\]\s?(.*)$")


def speakers(text: str) -> list[dict]:
    """Кто и сколько сообщений написал внутри фрагмента чата.

    Эпизод чата склеивает несколько сообщений подряд, и колонка `author` — это
    список через запятую. Чтобы можно было искать «сообщения участника» и видеть
    его вклад, разбираем разметку строк: «[25.11 14:45 Имя] текст».
    """
    counts: dict[str, int] = {}
    sample: dict[str, str] = {}
    for raw in (text or "").splitlines():
        m = _SPEAKER_RE.match(raw.strip())
        if not m:
            continue
        name = m.group(2).strip()
        if not name or name == "—":
            continue
        counts[name] = counts.get(name, 0) + 1
        sample.setdefault(name, m.group(3).strip()[:180])
    out = [{"name": n, "msgs": c, "sample": sample.get(n, "")} for n, c in counts.items()]
    out.sort(key=lambda x: -x["msgs"])
    return out


# --------------------------------------------------------------------------- кэш

def _cache_get(cache: "OrderedDict[str, tuple[float, object]]", key: str):
    with _cache_lock:
        item = cache.get(key)
        if not item:
            return None
        ts, value = item
        ttl = CACHE_TTL if cache is _search_cache else TREE_TTL
        if cache is _tree_cache and _db_changed():
            # база пересобрана/изменена (ночной ингст, исключения, метки проектов):
            # списки дерева устарели мгновенно, а не через TTL. Проверка — один stat.
            cache.clear()
            return None
        if time.time() - ts > ttl:
            cache.pop(key, None)
            return None
        cache.move_to_end(key)
        return value


def _cache_put(cache: "OrderedDict[str, tuple[float, object]]", key: str, value) -> None:
    with _cache_lock:
        cache[key] = (time.time(), value)
        cache.move_to_end(key)
        while len(cache) > CACHE_MAX:
            cache.popitem(last=False)


def cache_stats() -> dict:
    with _cache_lock:
        return {"search": len(_search_cache), "tree": len(_tree_cache)}


def reset_cache() -> None:
    """Сбросить кэши выдачи.

    Исключение источника или файла меняет состав ответов, но не саму базу: сверка
    поколения по mtime файла этого не заметит, а закэшированный список источников
    покажет исключённый корпус как активный.
    """
    with _cache_lock:
        _search_cache.clear()
        _tree_cache.clear()
        _DOC_TITLES.update(at=0.0, map={})


# ------------------------------------------------------- ручные названия документов

_DOC_TITLES: dict = {"at": 0.0, "map": {}}


def doc_title_map() -> dict[tuple[str, str], str]:
    """(источник, ключ документа) → ручное название. Таблица крошечная, кэш на 5 с.

    Читается на каждый показ дерева: в списке документов почты 4 591 строка, и
    подставлять названия надо ДО поиска по дереву — иначе документ, переименованный
    из «RE: RE: счёт», по новому имени в дереве не находится.
    """
    import time as _t
    now = _t.time()
    if _DOC_TITLES["map"] and now - float(_DOC_TITLES["at"] or 0) < 5:
        return _DOC_TITLES["map"]
    con = store.connect()
    try:
        mapping = doc_titles.titles_map(con)
    finally:
        con.close()
    _DOC_TITLES.update(at=now, map=mapping)
    return mapping


def _with_doc_titles(docs: list[dict], source: str) -> list[dict]:
    """Подставить ручные названия документов и пометить их (`renamed`)."""
    mapping = doc_title_map()
    if not mapping or not docs:
        return docs
    out = []
    changed = False
    for d in docs:
        src = str(d.get("source") or source)
        title = mapping.get((src, str(d.get("doc_id"))))
        if title is None:
            out.append(d)
            continue
        if d.get("renamed") and d.get("title") == title:
            out.append(d)              # уже помечен: второй раз копию не делаем
            continue
        out.append({**d, "title": title, "renamed": True})
        changed = True
    return out if changed else docs


def rename_doc(source: str, doc_id: str, title: str, restore: str | None = None) -> dict:
    """Переименовать документ (пустое `title` — вернуть автоматическое имя)."""
    con = store.connect()
    try:
        if str(title or "").strip():
            out = doc_titles.set_title(con, source, doc_id, title)
        else:
            out = doc_titles.reset_title(con, source, doc_id, restore=restore)
    finally:
        con.close()
    reset_cache()
    return out


# После пересборки индекса старые ответы (и особенно закэшированные ПУСТЫЕ ответы
# времени сборки) не должны отдаваться: сверяем mtime/размер базы и чистим кэш.
_gen: dict = {"key": None}


def _generation() -> str:
    try:
        st = config.DB_PATH.stat()
        return f"{st.st_mtime_ns}:{st.st_size}"
    except OSError:
        return "?"


def check_generation() -> None:
    key = _generation()
    if _gen["key"] == key:
        return
    _gen["key"] = key
    with _cache_lock:
        _search_cache.clear()
        _tree_cache.clear()


# --------------------------------------------------------------------------- данные

def stats() -> dict:
    """Покрытие корпусов и метаданные сборки — то же, что `kb.cli stats --json`.

    Кэшируется: агрегаты меняются только ночной сборкой, а запрос сканирует
    всю таблицу (на холодном кэше ОС это секунды).
    """
    cached = _cache_get(_tree_cache, "stats")
    if cached is not None:
        return cached
    con = store.connect()
    try:
        out = {"coverage": store.stats(con), "build": store.get_meta(con)}
    finally:
        con.close()
    _cache_put(_tree_cache, "stats", out)
    return out


def project_list() -> dict:
    from . import project_config
    # Запрос ниже делает json_extract по всем фрагментам базы (~1,2 с) и вызывается
    # панелью при каждой перерисовке — кэшируем вместе с деревом.
    cached = _cache_get(_tree_cache, "projects:list")
    if cached is not None:
        return cached
    reg = projects.registry()
    default = (reg.get("default") if reg.get("default") not in (None, "", "не определено") else None) \
        or project_config.get("project.key") or config.DEFAULT_PROJECT
    pretty = project_config.get("project.name") or ""
    items = [{"key": "*", "name": "весь корпус — все проекты"}]
    known = set()
    for p in reg.get("projects") or []:
        key = p.get("key")
        if not key:
            continue
        known.add(key)
        name = p.get("name") or (pretty if key == default and pretty else key)
        items.append({"key": key, "name": name})
    # Метки, которые есть в базе, но не в реестре («другое», «Хёрманн», старые ключи):
    # без них ручную правку не на что навести — в списке была бы только одна строка.
    con = store.connect()
    try:
        for key, n in con.execute(
                "SELECT json_extract(meta_json,'$.project') p, COUNT(*) n FROM chunks "
                "WHERE p IS NOT NULL AND p <> '' GROUP BY 1 ORDER BY 2 DESC"):
            if not key or key in known or key == "*":
                continue
            known.add(key)
            items.append({"key": key, "name": key, "chunks": n})
    except Exception:                      # noqa: BLE001 — список не критичнее поиска
        pass
    finally:
        con.close()
    out = {"default": default, "items": items}
    _cache_put(_tree_cache, "projects:list", out)
    return out


def sources(project: str | None = None) -> list[dict]:
    """Список корпусов с покрытием: для чипов источников и вкладки «Источники».

    `project` обязателен для дерева: счётчик узла и список документов под ним должны
    считаться ОДНИМ ключом и ОДНИМ фильтром. Раньше здесь всегда шёл весь корпус,
    а дерево резалось по выбранному проекту — узел «Телеграм 27 · 11 441» раскрывался
    в 23 чата и 4 456 фрагментов, и это читалось как ошибка счётчика.
    """
    proj = None if not project or project == "*" else project
    key = "sources:" + (proj or "*")
    cached = _cache_get(_tree_cache, key)
    if cached is not None:
        return cached
    con = store.connect()
    space_names: dict[str, str] = {}
    excluded: dict[str, str] = {}
    try:
        # исключённые источники остаются в списке, но помечены: иначе корпус
        # «исчезает» из интерфейса без объяснения, и непонятно, куда делись его фрагменты
        for r in con.execute("SELECT key, reason FROM exclusion WHERE kind = 'source'"):
            excluded[r["key"]] = r["reason"] or ""
        # json_extract по 42 тыс. строк стоит секунды (парсинг JSON в каждой строке),
        # а для чипов источников нужны только объёмы и покрытие кодами.
        # Ключ документа — ТО ЖЕ выражение, что строит список дерева (см. tree()):
        # у книг ПМИ/Excel документ — файл, у почты — цепочка разговора. Иначе
        # «документов» в узле не совпадает с числом узлов под ним.
        proj_cond = " AND json_extract(meta_json,'$.project')=?" if proj else ""
        rows = con.execute(
            f"""SELECT source,
                      COUNT(DISTINCT CASE
                        WHEN source IN ('pmi','xlsx','master')
                          THEN IFNULL(json_extract(meta_json,'$.file'), doc_id)
                        WHEN source IN ('email','email_thread')
                          THEN IFNULL(NULLIF(json_extract(meta_json,'$.conversation_id'),''), doc_id)
                        ELSE doc_id END) docs,
                      COUNT(*) chunks,
                      SUM(CASE WHEN IFNULL(fr_codes,'') <> '' THEN 1 ELSE 0 END) with_fr,
                      MAX(origin) origin
                 FROM chunks WHERE 1=1{proj_cond}
                GROUP BY source ORDER BY chunks DESC""",
            (proj,) if proj else ()).fetchall()
        # Confluence: источник = пространство, поэтому чипу нужна подпись пространства
        # (ключ PROJ сам по себе ничего не говорит).
        # `WHERE source LIKE 'confluence%'` планировщик превращает в SCAN по всему корпусу
        # (1,5–9 с); список источников из подзапроса даёт SEARCH по индексу (86 мс).
        if any(str(r["source"]).startswith("confluence") for r in rows):
            for r in con.execute(
                    """SELECT source, MAX(json_extract(meta_json,'$.space_name')) nm
                         FROM chunks
                        WHERE source IN (SELECT DISTINCT source FROM chunks
                                          WHERE source LIKE 'confluence%')
                        GROUP BY source"""):
                space_names[r["source"]] = r["nm"] or ""
        # почта = разговоры: письма и резюме их цепочек схлопываются в один узел,
        # поэтому «документов» у почты — число цепочек, а не число писем
        chains = 0
        if any(str(r["source"]) in ("email", "email_thread") for r in rows):
            chains = con.execute(
                "SELECT COUNT(DISTINCT IFNULL(NULLIF(json_extract(meta_json,'$.conversation_id'),''),"
                " doc_id)) FROM chunks WHERE source IN ('email', 'email_thread')"
                + proj_cond, (proj,) if proj else ()).fetchone()[0]
    finally:
        con.close()
    out = [{"source": r["source"], "docs": r["docs"], "chunks": r["chunks"],
            "with_fr": r["with_fr"] or 0,
            "space_name": space_names.get(r["source"]) or "",
            # подпись источника для дерева и чипов: у страницы-реестра «Confluence · <пространство>
            # · <страница> (таблица)» — ключа `confluence:SPACE:PAGEID` для человека мало
            "label": (r["origin"] or "") if str(r["source"]).startswith("confluence") else "",
            # исключён из поиска (устарел/с ошибками): фрагменты в базе есть, но в выдачу
            # не попадают — в интерфейсе такой источник помечается и его можно вернуть
            "excluded": str(r["source"]) in excluded,
            "exclude_reason": excluded.get(str(r["source"]), ""),
            # под-источник (страница-реестр) не отдельный корень: в дереве он живёт
            # ВНУТРИ пространства, поэтому фронт строит корни только для parent=''
            "parent": (":".join(str(r["source"]).split(":")[:2])
                       if str(r["source"]).count(":") >= 2 else "")}
           for r in rows]
    for item in out:
        if item["source"] == "email_thread":
            # Цепочка — не отдельный корпус, а уровень внутри почты: письма связаны
            # `meta.conversation_id`, у цепочки тот же ключ в `doc_id`. В дереве и в чипах
            # цепочка живёт под «Почтой» (см. _mail_docs / _mail_doc_chunks), иначе один
            # и тот же разговор выглядел двумя несвязанными источниками.
            item["parent"] = "email"
            item["label"] = "Почта · резюме цепочек"
    by_src = {i["source"]: i for i in out}
    # Под-источники (страницы-реестры Confluence) в дереве живут ВНУТРИ своего
    # пространства, отдельными корнями не рисуются. Значит и счётчик пространства
    # должен включать их фрагменты: иначе узел показывал 306 · 3 571, а под ним
    # лежало 322 страницы и 6 321 фрагмент — реестры считались «нигде».
    # doc_id под-страниц не пересекаются с doc_id пространства (проверено: 0 из 16),
    # поэтому сведение — простое сложение, без риска двойного учёта.
    for item in out:
        parent = item.get("parent") or ""
        if parent.startswith("confluence:") and parent.count(":") == 1:
            host = by_src.get(parent)
            if host:
                host["chunks"] += item["chunks"]
                host["docs"] += item["docs"]
                host["with_fr"] += item["with_fr"]
    mail = by_src.get("email")
    threads = by_src.get("email_thread")
    if mail and threads:
        # счётчики почты — про разговоры целиком: письма + резюме их цепочек,
        # документы — цепочки (столько узлов дерево и показывает)
        mail["chunks"] += threads["chunks"]
        mail["with_fr"] += threads["with_fr"]
        if chains:
            mail["docs"] = int(chains)
        mail["threads"] = threads["chunks"]
    _cache_put(_tree_cache, key, out)
    return out


def chats() -> list[dict]:
    """Чаты Telegram: фильтр «только этот чат» (по умолчанию — все)."""
    cached = _cache_get(_tree_cache, "chats")
    if cached is not None:
        return cached
    con = store.connect()
    try:
        rows = con.execute(
            """SELECT doc_id, doc_title, COUNT(*) n FROM chunks
                WHERE source='chat' GROUP BY doc_id, doc_title ORDER BY n DESC""").fetchall()
    finally:
        con.close()
    out = [{"doc_id": r["doc_id"], "title": r["doc_title"] or r["doc_id"],
            "chunks": r["n"]} for r in rows]
    _cache_put(_tree_cache, "chats", out)
    return out


def sections(source=None) -> list[dict]:
    """Подразделы Confluence — отбор как «только этот чат» у Telegram.

    Путь берётся из `meta.sections` («Видео Встреч / Управляющий комитет»): фильтр
    по разделу включает и все вложенные подразделы, иначе пришлось бы выбирать
    каждый лист отдельно.
    """
    srcs = ([source] if isinstance(source, str) and source else
            [s for s in source] if isinstance(source, (list, tuple, set)) else [])
    key = "sections:" + ",".join(srcs) if srcs else "sections:all"
    cached = _cache_get(_tree_cache, key)
    if cached is not None:
        return cached
    con = store.connect()
    try:
        if srcs:
            cond = "source IN (" + ",".join("?" * len(srcs)) + ")"
            params = list(srcs)
        else:
            cond = "source LIKE 'confluence%'"
            params = []
        rows = con.execute(
            f"""SELECT json_extract(meta_json,'$.sections') p,
                       COUNT(DISTINCT doc_id) pages, COUNT(*) n
                  FROM chunks WHERE {cond} AND IFNULL(p,'')<>''
                 GROUP BY p ORDER BY p""", params).fetchall()
        orphan = con.execute(
            f"""SELECT COUNT(DISTINCT doc_id) pages, COUNT(*) n FROM chunks
                 WHERE {cond} AND IFNULL(json_extract(meta_json,'$.sections'),'')=''""",
            params).fetchone()
    finally:
        con.close()
    out = [{"path": r["p"], "label": (r["p"] or "").split(" / ")[-1],
            "depth": (r["p"] or "").count(" / ") + 1,
            "pages": r["pages"], "chunks": r["n"]} for r in rows]
    if orphan and orphan["n"]:
        # страницы верхнего уровня без родителей: в отбор по разделу они не попадают
        # ни при каком выборе, поэтому нужен явный пункт «без раздела»
        out.append({"path": SECTION_NONE, "label": "без раздела", "depth": 1,
                    "pages": orphan["pages"], "chunks": orphan["n"]})
    _cache_put(_tree_cache, key, out)
    return out


def _subfilters_on(conf) -> bool:
    """Флаг «фильтр по подразделам» у источника: True — подчинённые видны в фильтре."""
    val = (conf or {}).get("show_subfilters") if isinstance(conf, dict) else None
    return True if val is None else bool(val)


def subitems(sources=None) -> list[dict]:
    """Подчинённые сущности для ЕДИНОГО фильтра: чаты ТГ, разделы и страницы Confluence, файлы.

    Один список вместо прежних «все чаты» и «все разделы»: элемент несёт готовый ключ
    (`chat:<doc_id>`, `section:<путь>`, `doc:<page_id>`, `file:<doc_id>`), который поиск
    и лента принимают в параметре `under` и объединяют по ИЛИ — тогда можно выбрать
    сразу «чат Архитекторы + раздел Видео Встреч + реестр ЧТЗ».

    Источники с `show_subfilters: false` своих подчинённых сюда не отдают: фильтр
    показывает только источник целиком (флаг — в профиле проекта для системных
    источников и в реестре источников для пользовательских).
    """
    cached = _cache_get(_tree_cache, "subitems")
    if cached is not None:
        return cached
    from . import project_config, source_registry

    conf = project_config.source("confluence") or {}
    tg = project_config.source("telegram") or {}
    out: list[dict] = []
    con = store.connect()
    try:
        if _subfilters_on(tg):
            for r in con.execute(
                    """SELECT doc_id, MIN(doc_title) title, COUNT(*) n
                         FROM chunks WHERE source='chat'
                        GROUP BY doc_id ORDER BY n DESC"""):
                out.append({"key": f"chat:{r['doc_id']}", "kind": "chat", "source": "chat",
                            "label": r["title"] or r["doc_id"], "chunks": r["n"], "docs": 1})
        if _subfilters_on(conf):
            for r in con.execute(
                    """SELECT json_extract(meta_json,'$.space') sp,
                              json_extract(meta_json,'$.sections') path,
                              COUNT(DISTINCT doc_id) pages, COUNT(*) n
                         FROM chunks WHERE source LIKE 'confluence%'
                          AND IFNULL(json_extract(meta_json,'$.sections'),'')<>''
                        GROUP BY sp, path ORDER BY sp, path"""):
                path = r["path"] or ""
                out.append({"key": f"section:{path}", "kind": "section",
                            "source": f"confluence:{r['sp']}", "label": path,
                            "depth": path.count(" / ") + 1,
                            "chunks": r["n"], "docs": r["pages"]})
            # страницы-реестры: у каждой свой под-источник, в фильтре — отдельным пунктом
            for r in con.execute(
                    """SELECT source, MAX(json_extract(meta_json,'$.page_title')) t,
                              COUNT(*) n
                         FROM chunks WHERE source LIKE 'confluence:%:%'
                        GROUP BY source"""):
                page_id = str(r["source"]).rsplit(":", 1)[-1]
                out.append({"key": f"doc:{page_id}", "kind": "page",
                            "source": r["source"],
                            # пометка «реестр»: у страницы-реестра имя совпадает с разделом,
                            # и без неё в фильтре две одинаковые строки
                            "label": ((r["t"] or page_id) + " · реестр"),
                            "chunks": r["n"], "docs": 1})
        # файлы пользовательских источников (реестр): у каждого свой doc_id
        try:
            reg = {i["slug"]: i for i in source_registry.items()}
        except Exception:
            reg = {}
        for slug, item in reg.items():
            if not _subfilters_on(item):
                continue
            for r in con.execute(
                    """SELECT doc_id, MIN(doc_title) t, COUNT(*) n
                         FROM chunks WHERE source=? GROUP BY doc_id""", (slug,)):
                out.append({"key": f"file:{r['doc_id']}", "kind": "file", "source": slug,
                            "label": r["t"] or r["doc_id"], "chunks": r["n"], "docs": 1})
    finally:
        con.close()
    _cache_put(_tree_cache, "subitems", out)
    return out


def authors() -> list[dict]:
    """Отправители для подсказки в фильтре: имена писем и участники чатов.

    У чат-фрагмента `author` — это СКЛЕЙКА участников эпизода («Владислав Рожевский,
    Мария Михайлова»), поэтому в подсказку попадали составные строки, и найти в списке
    себя отдельно было нельзя. Здесь склейка разбирается на людей: каждый участник
    получает фрагменты, где он есть, и это же имя подставляется в фильтр.
    """
    cached = _cache_get(_tree_cache, "authors")
    if cached is not None:
        return cached
    con = store.connect()
    try:
        # Люди, а не написания: таблица person сводит «Малов В.», «Малов В.А.» и
        # «Василий Малов» в одну запись, и счётчик считается по фрагментам, где
        # человек действительно есть — в чате, почте и ЧТЗ одновременно.
        people_rows = con.execute(
            """SELECT p.key, p.name, p.aliases, p.sources,
                      COUNT(DISTINCT cc.chunk_id) AS n
                 FROM person p
                 JOIN chunk_codes cc ON cc.kind = 'person' AND cc.code = p.key
                GROUP BY p.key
                ORDER BY n DESC""").fetchall()
        rows = con.execute(
            """SELECT 'email' src,
                      IFNULL(json_extract(meta_json, '$.sender_name'), IFNULL(author,'')) nm,
                      COUNT(*) n
                 FROM chunks
                WHERE source IN ('email', 'email_thread')
                  AND IFNULL(json_extract(meta_json, '$.sender_name'), IFNULL(author,'')) <> ''
                GROUP BY nm
                UNION ALL
               SELECT 'chat', author, COUNT(*) FROM chunks
                WHERE source='chat' AND IFNULL(author,'') <> ''
                GROUP BY author
                UNION ALL
               SELECT 'chtz', author, COUNT(*) FROM chunks
                WHERE source='chtz' AND IFNULL(author,'') <> ''
                GROUP BY author""").fetchall()
    finally:
        con.close()

    if people_rows:
        out = []
        for r in people_rows[:400]:
            try:
                aliases = json.loads(r["aliases"] or "[]")
            except (TypeError, ValueError):
                aliases = []
            out.append({
                "key": r["key"],
                "name": r["name"] or r["key"],
                "aliases": aliases,
                "source": ",".join(sorted((r["sources"] or "").split(","))).replace(",", "+"),
                "chunks": int(r["n"] or 0),
            })
        _cache_put(_tree_cache, "authors", out)
        return out

    agg: dict[str, int] = {}
    srcs: dict[str, set] = {}
    for r in rows:
        nm = (r["nm"] or "").strip()
        if not nm:
            continue
        parts = ([p.strip() for p in nm.replace(";", ",").split(",") if p.strip()]
                 if r["src"] in ("chat", "chtz") else [nm])
        for one in parts:
            agg[one] = agg.get(one, 0) + int(r["n"])
            srcs.setdefault(one, set()).add(r["src"])
    out = [{"name": name, "source": "+".join(sorted(srcs[name])), "chunks": n}
           for name, n in sorted(agg.items(), key=lambda kv: -kv[1])[:300]]
    _cache_put(_tree_cache, "authors", out)
    return out


def _page_docs(docs: list[dict], source: str, query: str, limit: int, offset: int,
               doc_id: str | None) -> dict:
    """Страница документов из готового списка (кэш) — общая для всех источников."""
    # ручные названия — ДО поиска по дереву и до среза страницы: переименованный
    # документ должен находиться по новому имени, а не только показываться с ним
    docs = _with_doc_titles(docs, source)
    q = (query or "").strip().lower()
    if q:
        docs = [d for d in docs
                if q in (d["title"] or "").lower() or q in str(d["doc_id"]).lower()
                or q in (d.get("chtz") or "").lower() or q in (d.get("fr") or "").lower()]
    limit = max(1, min(limit, 500))
    focus = None
    if doc_id:
        idx = next((i for i, d in enumerate(docs) if str(d["doc_id"]) == str(doc_id)), None)
        if idx is None:
            return {"source": source, "total": len(docs), "offset": 0, "limit": limit,
                    "items": [], "has_more": False, "focus_doc": doc_id, "found": False}
        offset = max(0, min(idx, max(0, len(docs) - limit)))
        focus = doc_id
    page = docs[offset: offset + limit]
    return {"source": source, "total": len(docs), "offset": offset, "limit": limit,
            "items": page, "has_more": offset + limit < len(docs),
            "focus_doc": focus, "found": True}


def _confluence_tree(source: str, query: str, doc_id: str | None,
                     project: str | None = None) -> dict:
    """Дерево Confluence: пространство → разделы → страницы (путь раздела в `path`).

    Список отдаётся целиком (сотни страниц, не тысячи) и БЕЗ пагинации: иерархия
    собирается на фронте по `path`, и разрез «первые 100 строк» рвал бы дерево
    посередине раздела. Для остальных корпусов документов тысячи — там пагинация нужна.

    Страницы-реестры живут в под-источниках (`confluence:SPACE:PAGEID`), но в дереве
    остаются ВНУТРИ своего пространства: запрос подхватывает все чанки с тем же
    `meta.space`, а каждая страница несёт свой `source`, по которому фронт грузит чанки.
    """
    key = "docs:" + source
    docs = _cache_get(_tree_cache, key)
    if docs is None:
        parts = source.split(":")
        space = parts[1] if len(parts) == 2 else None
        where, params = "source = ?", [source]
        if space:
            where = "(source = ? OR json_extract(meta_json,'$.space') = ?)"
            params = [source, space]
        con = store.connect()
        try:
            # section_path нельзя брать через MAX(): JSON-строки сравниваются
            # лексикографически, и '[]' (0x5D) больше '["3 этап…"]' (0x22) — путь
            # у всех страниц схлопывался в пустой, дерево становилось плоским.
            # Группируем по (doc_id, section_path): внутри страницы путь одинаков,
            # строк на страницу выходит 1–2, и коррелированный подзапрос не нужен
            # (он давал 158 с на 41 тыс. фрагментов).
            rows = con.execute(
                f"""SELECT c.doc_id, MIN(c.doc_title) title, COUNT(*) n, MAX(c.fr_codes) fr,
                          MIN(NULLIF(json_extract(c.meta_json,'$.date_from'),'')) date_from,
                          MAX(json_extract(c.meta_json,'$.section')) section,
                          MAX(json_extract(c.meta_json,'$.sections')) sections,
                          MAX(json_extract(c.meta_json,'$.page_title')) page_title,
                          json_extract(c.meta_json,'$.section_path') section_path,
                          MAX(json_extract(c.meta_json,'$.mode')) mode,
                          MIN(c.source) src
                     FROM chunks c WHERE {where}
                    GROUP BY c.doc_id, section_path""", params).fetchall()
        finally:
            con.close()
        # сведение подгрупп: у страницы берём самый длинный путь и суммируем фрагменты
        merged: dict[str, dict] = {}
        for r in rows:
            try:
                path = json.loads(r["section_path"]) if r["section_path"] else []
            except (TypeError, ValueError):
                path = []
            path = [str(p) for p in path if str(p).strip()]
            doc_id = r["doc_id"]
            prev = merged.get(doc_id)
            if prev is None:
                merged[doc_id] = {
                    "doc_id": doc_id,
                    "title": r["page_title"] or r["title"] or doc_id,
                    "page_title": r["page_title"] or "",
                    "section": r["section"] or "",
                    "sections": r["sections"] or "",
                    "path": path,
                    "chunks": r["n"], "fr": r["fr"] or "",
                    "date": (r["date_from"] or "")[:10],
                    # свой источник страницы: у реестра он другой, и чанки грузятся по нему
                    "source": r["src"] or source,
                    "table": (r["mode"] == "table"),
                }
                continue
            prev["chunks"] += r["n"]
            prev["table"] = prev["table"] or (r["mode"] == "table")
            prev["fr"] = prev["fr"] or (r["fr"] or "")
            if len(path) > len(prev["path"]):
                prev["path"] = path
                prev["section"] = r["section"] or prev["section"]
                prev["sections"] = r["sections"] or prev["sections"]
        docs = list(merged.values())
        # порядок — как в Confluence: по разделам, внутри раздела по странице
        docs.sort(key=lambda d: ([p.lower() for p in d["path"]],
                                 (d["page_title"] or d["title"]).lower()))
        # «Заглавная» страница раздела: её название служит последним сегментом пути
        # для других страниц (в Confluence такие страницы — обложки подразделов).
        # Отдельным узлом в дереве её не показываем: текст живёт внутри узла раздела,
        # иначе один и тот же раздел виден дважды — группой и страницей с тем же именем.
        section_titles = {d["path"][-1].strip().lower() for d in docs if d["path"]}
        for d in docs:
            t = (d["title"] or "").strip()
            d["cover"] = bool(t) and t.lower() in section_titles and \
                t.lower() not in [p.strip().lower() for p in d["path"]]
        _cache_put(_tree_cache, key, docs)
    # при выбранном проекте в дереве остаются только его страницы
    docs = _apply_project(docs, _project_doc_counts(source, project))
    return _page_docs(docs, source, query, limit=500, offset=0, doc_id=doc_id)


def _mail_docs() -> list[dict]:
    """Почта как иерархия: узел дерева — цепочка писем, а не отдельное письмо.

    Письмо (`source='email'`) и резюме цепочки (`source='email_thread'`) лежат в разных
    корпусах, но описывают один разговор: у писем `meta.conversation_id`, у цепочки тот же
    ключ в `doc_id`. Раньше они шли двумя несвязанными источниками — в дереве «Почта»
    показывала 4 591 письмо подряд, а «Цепочки писем» отдельный список резюме.
    Здесь одна запись = разговор: счётчики писем и резюме, дата — последнее письмо.
    """
    cached = _cache_get(_tree_cache, "docs:email:chains")
    if cached is not None:
        return cached
    con = store.connect()
    try:
        letters = con.execute(
            """SELECT IFNULL(NULLIF(json_extract(meta_json,'$.conversation_id'),''), doc_id) chain,
                      COUNT(*) n, COUNT(DISTINCT doc_id) letters,
                      MIN(NULLIF(json_extract(meta_json,'$.date_from'),'')) d_from,
                      MAX(NULLIF(json_extract(meta_json,'$.date_from'),'')) d_to,
                      MIN(doc_title) title
                 FROM chunks WHERE source='email' GROUP BY chain""").fetchall()
        threads = con.execute(
            """SELECT doc_id chain, COUNT(*) n,
                      MIN(NULLIF(json_extract(meta_json,'$.date_from'),'')) d_from,
                      MAX(NULLIF(json_extract(meta_json,'$.date_to'),'')) d_to,
                      MIN(doc_title) title
                 FROM chunks WHERE source='email_thread' GROUP BY doc_id""").fetchall()
    finally:
        con.close()
    merged: dict[str, dict] = {}
    for r in letters:
        merged[r["chain"]] = {
            "doc_id": r["chain"], "title": r["title"] or r["chain"],
            "chunks": r["n"], "letters": r["letters"], "resume": 0,
            "date": (r["d_to"] or r["d_from"] or "")[:10],
            "date_from": (r["d_from"] or "")[:10], "kind": "chain"}
    for r in threads:
        chain = r["chain"]
        cur = merged.setdefault(chain, {
            "doc_id": chain, "title": r["title"] or chain, "chunks": 0, "letters": 0,
            "resume": 0, "date": (r["d_to"] or r["d_from"] or "")[:10],
            "date_from": (r["d_from"] or "")[:10], "kind": "chain"})
        cur["chunks"] += r["n"]
        cur["resume"] = r["n"]
        if not cur["title"] or cur["title"] == chain:
            cur["title"] = r["title"] or cur["title"]
        cur["date"] = max(cur["date"] or "", (r["d_to"] or r["d_from"] or "")[:10])
    docs = sorted(merged.values(), key=lambda d: (d["date"] or "", d["chunks"]), reverse=True)
    _cache_put(_tree_cache, "docs:email:chains", docs)
    return docs


def _mail_doc_chunks(chain: str, project: str | None = None) -> dict:
    """Листья узла цепочки: резюме цепочки сверху, ниже письма (по одному узлу на письмо).

    `doc_id` может прийти как message_id — при клике «показать в дереве» из поиска
    известен только он, поэтому цепочка восстанавливается по `meta.conversation_id`.
    """
    con = store.connect()
    try:
        row = con.execute(
            """SELECT IFNULL(NULLIF(json_extract(meta_json,'$.conversation_id'),''), doc_id) c
                 FROM chunks WHERE source='email' AND doc_id=? LIMIT 1""", (chain,)).fetchone()
        cid = (row["c"] if row and row["c"] else chain)
        rows = con.execute(
            """SELECT id, chunk_no, chars, doc_id, source, text, doc_title,
                      json_extract(meta_json,'$.section') section,
                      json_extract(meta_json,'$.sender_name') sender_name,
                      json_extract(meta_json,'$.sender') sender,
                      json_extract(meta_json,'$.date_from') date_from,
                      json_extract(meta_json,'$.subject') subject,
                      json_extract(meta_json,'$.part_no') part_no,
                      json_extract(meta_json,'$.part_total') part_total
                 FROM chunks
                WHERE source IN ('email', 'email_thread')
                  AND IFNULL(NULLIF(json_extract(meta_json,'$.conversation_id'),''), doc_id)=?
                  AND (? IS NULL OR json_extract(meta_json,'$.project') = ?)
                ORDER BY CASE source WHEN 'email_thread' THEN 0 ELSE 1 END,
                         IFNULL(json_extract(meta_json,'$.date_from'),''), chunk_no, id""",
            (cid, None if not project or project == "*" else project,
             None if not project or project == "*" else project)).fetchall()
    finally:
        con.close()
    items = []
    for r in rows:
        if r["source"] == "email_thread":
            sheet = "Резюме цепочки"
            label = (r["section"] or "").strip() or "резюме"
        else:
            when = _fmt_stamp(r["date_from"] or "")
            who = (r["sender_name"] or r["sender"] or "").strip()
            sheet = " · ".join([b for b in (when, who) if b]) or "письмо"
            total = r["part_total"] or 0
            label = f"часть {r['part_no']} из {total}" if total and total > 1 else "письмо"
        items.append({"id": r["id"], "chunk_no": r["chunk_no"], "chars": r["chars"],
                      "chtz": None, "fr": "", "ft": "",
                      "section": (r["section"] or "").strip(),
                      "sheet": sheet, "caption": "", "mode": "", "row": None,
                      "label": label, "snippet": _snippet(r["text"]),
                      "doc_id": r["doc_id"], "subject": r["subject"] or ""})
    return {"source": "email", "doc_id": cid, "count": len(items), "items": items}


def _project_doc_counts(source: str, project: str | None) -> dict[str, int] | None:
    """doc_id → сколько фрагментов выбранного проекта. None — фильтр не нужен.

    Дерево строится из полного списка документов корпуса (кэш), но при выбранном
    проекте показывать в нём чужие документы незачем: у почты в одном разговоре
    могут быть письма разных проектов, и без фильтра дерево противоречило выдаче.

    Счётчики кэшируются вместе с деревом (`_tree_cache`): запрос делает
    `json_extract` по всем 44 тыс. фрагментов, и без кэша каждое раскрытие ветки
    стоило 0,3–2,4 с — именно это читалось как «дерево жутко тупит».
    """
    if not project or project == "*":
        return None
    key = f"proj:{source}:{project}"
    cached = _cache_get(_tree_cache, key)
    if cached is not None:
        return cached
    con = store.connect()
    try:
        if source == "email":
            rows = con.execute(
                "SELECT json_extract(meta_json,'$.conversation_id') c, COUNT(*) n "
                "FROM chunks WHERE source IN ('email','email_thread') "
                "AND json_extract(meta_json,'$.project') = ? GROUP BY c", (project,)).fetchall()
        elif source in BOOK_SOURCES:
            # У ПМИ и Excel «документ» в дереве — книга, и ключ там имя файла
            # (`meta_json.file`), а doc_id — хэш содержимого. Считать по doc_id значит
            # получить ключи, которых в дереве нет: фильтр по проекту срезал ВСЁ,
            # и раскрытый узел показывал «документов нет» при 449 документах в счётчике.
            rows = con.execute(
                "SELECT IFNULL(json_extract(meta_json,'$.file'), doc_id) f, COUNT(*) n "
                "FROM chunks WHERE json_extract(meta_json,'$.project') = ? "
                "  AND (source = ? OR source LIKE ?) GROUP BY f",
                (project, source, source + ":%")).fetchall()
        else:
            rows = con.execute(
                "SELECT doc_id, COUNT(*) n FROM chunks "
                "WHERE json_extract(meta_json,'$.project') = ? "
                "  AND (source = ? OR source LIKE ?) GROUP BY doc_id",
                (project, source, source + ":%")).fetchall()
    finally:
        con.close()
    out = {str(r[0]): int(r[1]) for r in rows if r[0] is not None}
    _cache_put(_tree_cache, key, out)
    return out


def _apply_project(docs: list[dict], allowed: dict[str, int] | None) -> list[dict]:
    """Оставить только документы проекта; счётчик — по этому проекту."""
    if allowed is None:
        return docs
    out = []
    for d in docs:
        n = allowed.get(str(d.get("doc_id")))
        if n is None:
            continue
        item = dict(d)
        item["chunks"] = n
        out.append(item)
    return out


# Корпуса, у которых документ дерева — ФАЙЛ-книга, а не doc_id фрагмента: у ПМИ,
# Excel и «Мастер-файла» doc_id — ключ листа («xlsx:<хэш>»), лист лежит в meta.
# Один список на три места (дерево, счётчики проекта, переход к фрагменту): разъедутся —
# дерево покажет «документов нет» либо поиск отдаст «документ не найден в дереве».
# Сам список живёт в `doc_titles`: по нему же применяются ручные названия документов.
BOOK_SOURCES = doc_titles.BOOK_SOURCES


def locate(chunk_id: int) -> dict | None:
    """Где фрагмент лежит в дереве: корпус-узел, документ и лист/раздел.

    Ключ дерева у корпусов разный, и клиенту эти правила знать незачем:
      • почта (`email`, `email_thread`) — узел = цепочка писем (`meta.conversation_id`);
      • книги (`BOOK_SOURCES`) — узел = файл (`meta.file`), а не `xlsx:<хэш>` из doc_id;
      • страница-под-источник Confluence (`confluence:SPACE:PAGEID`) живёт в дереве
        пространства, поэтому корпус — первые два сегмента ключа;
      • остальные корпуса — узел по `doc_id`.
    """
    con = store.connect()
    try:
        row = con.execute(
            """SELECT id, source, doc_id, doc_title, chunk_no, page,
                      json_extract(meta_json,'$.file') file,
                      json_extract(meta_json,'$.sheet') sheet,
                      json_extract(meta_json,'$.section') section,
                      json_extract(meta_json,'$.conversation_id') conv,
                      json_extract(meta_json,'$.date_from') date
                 FROM chunks WHERE id=?""", (int(chunk_id),)).fetchone()
    finally:
        con.close()
    if row is None:
        return None
    src = row["source"] or ""
    if src in ("email", "email_thread"):
        tree_source, doc_key = "email", row["conv"] or row["doc_id"]
    elif src in BOOK_SOURCES:
        tree_source, doc_key = src, row["file"] or row["doc_id"]
    elif src.startswith("confluence"):
        tree_source, doc_key = ":".join(src.split(":")[:2]), row["doc_id"]
    else:
        tree_source, doc_key = src, row["doc_id"]
    # ручное название документа: ключ — как у узла дерева (почта живёт в двух корпусах,
    # но цепочка у письма и у резюме одна)
    notes = doc_title_map()
    title = (notes.get(("email" if src in ("email", "email_thread") else src, str(doc_key)))
             or row["doc_title"])
    return {
        "id": row["id"], "source": src, "tree_source": tree_source,
        "doc_id": doc_key, "chunk_no": row["chunk_no"], "page": row["page"],
        "title": title, "file": row["file"], "sheet": row["sheet"],
        "section": (row["section"] or "").strip(),
        "date": (row["date"] or "")[:10],
    }


def tree(source: str, query: str = "", limit: int = 100, offset: int = 0,
         doc_id: str | None = None, project: str | None = None) -> dict:
    """Документы корпуса. Полный список кэшируется, страница режется из кэша.

    Почему так: у почты 4 591 документ и 612 КБ JSON — отдавать это целиком на
    каждый раскрытый узел нельзя, а SQL-агрегат по корпусу стоит ~0,7 с.
    `project` — показать только документы этого проекта (узел дерева не должен
    противоречить фильтру выдачи).
    """
    if source.startswith("confluence"):
        # Confluence отдаётся целиком и без пагинации — проверка ДО кэша: иначе второй
        # запрос попадал в общую ветку, резал список до 100 и рвал дерево разделов
        return _confluence_tree(source, query, doc_id, project)
    if source == "email":
        # почта — тоже иерархия: узел = цепочка писем, а не отдельное письмо
        docs = _mail_docs()
    else:
        key = "docs:" + source
        docs = _cache_get(_tree_cache, key)
        if docs is None:
            con = store.connect()
            try:
                if source in BOOK_SOURCES:
                    # у ПМИ и Excel документ — это КНИГА, а лист/раздел лежат в метаданных:
                    # иначе дерево показывало 574 «документа» по одной строке листа
                    rows = con.execute(
                        """SELECT IFNULL(json_extract(meta_json,'$.file'), doc_id) f,
                                  MIN(doc_title) title, COUNT(*) n,
                                  MAX(page) page, MAX(chtz) chtz, MAX(fr_codes) fr,
                                  MIN(NULLIF(json_extract(meta_json,'$.date_from'),'')) date_from,
                                  COUNT(DISTINCT IFNULL(json_extract(meta_json,'$.sheet'),'')) sheets
                             FROM chunks WHERE source=?
                            GROUP BY f ORDER BY n DESC""", (source,)).fetchall()
                    docs = [{"doc_id": r["f"], "title": (r["f"] or "").rsplit("/", 1)[-1] or r["title"],
                             "chunks": r["n"], "page": r["page"], "chtz": r["chtz"],
                             "fr": r["fr"] or "", "date": (r["date_from"] or "")[:10],
                             "kind": "file", "sheets": r["sheets"]} for r in rows]
                else:
                    rows = con.execute(
                        """SELECT doc_id, title, COUNT(*) n,
                                  MAX(page) page, MAX(chtz) chtz, MAX(fr_codes) fr,
                                  MIN(NULLIF(json_extract(meta_json,'$.date_from'),'')) date_from
                             FROM (SELECT *,
                                          MIN(doc_title) OVER (PARTITION BY doc_id) title
                                     FROM chunks WHERE source=?)
                             GROUP BY doc_id ORDER BY n DESC""", (source,)).fetchall()
                    docs = [{"doc_id": r["doc_id"], "title": r["title"] or r["doc_id"],
                             "chunks": r["n"], "page": r["page"], "chtz": r["chtz"],
                             "fr": r["fr"] or "", "date": (r["date_from"] or "")[:10]} for r in rows]
            finally:
                con.close()
            _cache_put(_tree_cache, key, docs)

    # проект фильтруем до текстового запроса: счётчики и состав узлов должны совпадать
    # с тем, что человек увидит в выдаче при том же проекте. Отфильтрованный список
    # кэшируется отдельно: без этого каждое раскрытие ветки пересчитывало счётчики
    # проекта по всей базе (json_extract по 44 тыс. фрагментов) — 0,3–2,4 с на клик
    fkey = f"docs2:{source}:{project or '*'}"
    filtered = _cache_get(_tree_cache, fkey)
    if filtered is None:
        filtered = _apply_project(docs, _project_doc_counts(source, project))
        _cache_put(_tree_cache, fkey, filtered)
    return _page_docs(filtered, source, query, limit, offset, doc_id)


def _fmt_stamp(iso: str) -> str:
    """ISO «2025-10-14T21:22:24» → «14.10.2025 21:22» (для подписи в дереве)."""
    iso = (iso or "").strip()
    if len(iso) >= 16 and iso[4] == "-":
        return f"{iso[8:10]}.{iso[5:7]}.{iso[:4]} {iso[11:16]}"
    return iso[:10]


_CHAT_MARK_RE = re.compile(r"(?m)^\[(\d{2}\.\d{2}\s+\d{2}:\d{2})\s+([^\]]+)\]")


def _chat_label(row) -> str:
    """Подпись фрагмента чата: сначала время «с–по», затем участники.

    Номера сообщений в шапке бесполезны при чтении подряд, а участники сразу говорят,
    о чём кусок. Берём тех, чьи реплики реально попали в эту часть (метки в тексте),
    а не весь список участников эпизода: иначе у части с чужими репликами подпись врала.
    """
    text = row["text"] or ""
    names: list[str] = []
    for m in _CHAT_MARK_RE.finditer(text):
        name = m.group(2).strip()
        if name and name not in names:
            names.append(name)
    if not names and row["participants"]:
        try:
            names = [str(x) for x in (json.loads(row["participants"]) or [])]
        except (TypeError, ValueError):
            names = []
    start = _fmt_stamp(row["date"])
    end = ""
    stop = _fmt_stamp(row["date_to"]) if row.get("date_to") else ""
    if stop and stop != start:
        end = "–" + (stop[11:] if stop[:10] == start[:10] else stop)
    who = ", ".join(names[:3]) + (f" +{len(names) - 3}" if len(names) > 3 else "")
    total = row["part_total"] or 0
    bits = [f"{start}{end}", who]
    if total > 1:
        bits.append(f"ч. {row['part_no']}/{total}")
    return " · ".join([b for b in bits if b])


def _text_head(text: str, limit: int = 60) -> str:
    """Первая содержательная строка фрагмента — для подписи в дереве.

    Первая строка фрагмента — техническая шапка (««Документ» · источник · стр. N»),
    её пропускаем. Дальше берём первую строку, которая что-то говорит: номера, тире
    и оглавленческие точки подписью не считаются.
    """
    lines = [ln.strip() for ln in (text or "").split("\n") if ln.strip()]
    if lines and lines[0].startswith("«") and "·" in lines[0]:
        lines = lines[1:]
    for ln in lines:
        s = re.sub(r"\s+", " ", ln)
        if len(s) < 8:
            continue
        if set(s) <= set(".·—-…_ "):       # строка из точек оглавления
            continue
        if len(s) <= limit:
            return s.rstrip(" .,:;—")
        cut = s[:limit]
        space = cut.rfind(" ")
        if space > limit // 2:
            cut = cut[:space]
        core = cut.rstrip(" .,:;—…")
        if len(core) < 6:                  # остались только точки оглавления
            continue
        return core + "…"
    return ""


def _chunk_label(source: str, row) -> str:
    """Человеческая подпись фрагмента в дереве.

    chunk_no у источников разный по смыслу: у ЧТЗ/моделирования это номер с нуля,
    у ПМИ — номер строки листа, у чата — id сообщения (номер части лежит отдельно).
    Прибавлять «+1» ко всем подряд нельзя: у ПМИ получался сдвиг, у чата — «фрагм. 387018».

    Для документов подпись — страница + раздел, а если раздел не определился, то
    начало текста: список «фрагм. 2, фрагм. 3…» не даёт понять, где что.
    """
    section = (row["section"] or "").strip()
    page = row.get("page") if isinstance(row, dict) else None
    if source == "chat":
        base = _chat_label(row)
    elif source == "pmi":
        base = f"строка {row['chunk_no'] or 0} листа"
    else:
        base = section or _text_head(row.get("text") if isinstance(row, dict) else "")
        if not base:
            base = f"фрагм. {(row['chunk_no'] or 0) + 1}"
    if page:
        return f"стр. {page} · {base}"[:110]
    return base[:110]


def _sheet_caption(title: str, sheet: str) -> tuple[str, str]:
    """Лист и название пункта из doc_title.

    «Мастер файл (2) / Реестр ФР (новый) / <Краткое наименование ФТ>» →
    лист «Реестр ФР (новый)», пункт «<Краткое наименование ФТ>». Для ПМИ лист берётся
    из метаданных, а остаток заголовка («шаг №5 — Заполнение номенклатуры…») — пункт.
    """
    title = (title or "").strip()
    sh = (sheet or "").strip()
    if not sh:
        parts = [p.strip() for p in title.split(" / ") if p.strip()]
        sh = parts[1] if len(parts) > 1 else ""
        return sh, (" / ".join(parts[2:]) if len(parts) > 2 else "")
    if sh in title:
        return sh, title.split(sh, 1)[1].lstrip(" ,—/").strip()
    return sh, ""


def doc_chunks(source: str, doc_id: str, file: str | None = None,
               project: str | None = None) -> dict:
    """Фрагменты одного документа — листья дерева.

    Для книг ПМИ и Excel `file` — книга: её листы и разделы раньше схлопывались в один
    плоский список «строка N листа», и названия пунктов не были видны.
    `project` — показать только фрагменты выбранного проекта.
    """
    con = store.connect()
    if source == "email":
        # узел дерева — цепочка: листья собираются из писем и резюме разом
        con.close()
        return _mail_doc_chunks(doc_id, project)
    where, params = "source=? AND doc_id=?", [source, doc_id]
    if file:
        where = "source=? AND IFNULL(json_extract(meta_json,'$.file'),'')=?"
        params = [source, file]
    if project and project != "*":
        where += " AND json_extract(meta_json,'$.project')=?"
        params.append(project)
    try:
        rows = con.execute(
            f"""SELECT id, chunk_no, page, chars, chtz, fr_codes, ft_codes, doc_title,
                      json_extract(meta_json,'$.section') section,
                      json_extract(meta_json,'$.sheet') sheet,
                      json_extract(meta_json,'$.part_no') part_no,
                      json_extract(meta_json,'$.part_total') part_total,
                      json_extract(meta_json,'$.mode') mode,
                      json_extract(meta_json,'$.row') row,
                      json_extract(meta_json,'$.from') m_from,
                      json_extract(meta_json,'$.to_msg') m_to,
                      json_extract(meta_json,'$.date_from') date,
                      json_extract(meta_json,'$.date_to') date_to,
                      json_extract(meta_json,'$.participants') participants,
                      text
                 FROM chunks WHERE {where}
                 ORDER BY (CASE WHEN ?='chat'
                                THEN IFNULL(json_extract(meta_json,'$.date_from'),'') END),
                          IFNULL(json_extract(meta_json,'$.sheet'),''),
                          chunk_no, id""",
            (*params, source)).fetchall()
    finally:
        con.close()
    items = []
    for r in rows:
        sheet, caption = _sheet_caption(r["doc_title"], r["sheet"])
        item = {"id": r["id"], "chunk_no": r["chunk_no"], "page": r["page"],
                "chars": r["chars"], "chtz": r["chtz"], "fr": r["fr_codes"] or "",
                "ft": r["ft_codes"] or "", "section": (r["section"] or "").strip(),
                "sheet": sheet, "caption": caption,
                "mode": r["mode"] or "", "row": r["row"],
                "label": _chunk_label(source, dict(r)),
                "snippet": _snippet(r["text"])}
        # для книг подпись листа — название пункта, а не «строка N листа»
        if caption:
            item["label"] = caption
        items.append(item)
    if str(source).startswith("confluence") and len(items) > 1:
        # у страницы Confluence все фрагменты лежат в одном разделе, и подпись «Видео Встреч»
        # у сорока строк подряд ничего не различает: номер части — единственный ориентир.
        # У реестра (mode=table) ориентир другой — номер строки таблицы.
        table_mode = any(item["mode"] == "table" for item in items)
        total = len(items)
        for item in items:
            if table_mode:
                # строка реестра — номер записи; вводный текст страницы (вне таблиц)
                # помечаем явно, иначе он выглядит как «фрагм. 1»
                item["label"] = (f"строка {item['row']}" if item.get("row")
                                 else "вводный текст")
            else:
                base = item["section"] or "страница"
                item["label"] = f"{base} · часть {(item['chunk_no'] or 0) + 1} из {total}"
    return {"source": source, "doc_id": doc_id, "count": len(items), "items": items}


_BROWSE_SORT = {"date": "d", "chars": "chars", "source": "source", "title": "doc_title"}
_BROWSE_DATE = "IFNULL(json_extract(meta_json,'$.date_from'),'')"


def _ensure_browse_index(con) -> None:
    """Индекс по дате фрагмента.

    Сортировка ленты по дате иначе разбирает meta_json у всех 37 тыс. строк и
    делает temp-b-tree — на прогретой базе это 1–2 с на каждую страницу. Индекс по
    выражению создаётся однократно и переживает пересборку (SQLite переиндексирует
    при вставке). На read-only базе молча пропускаем: без индекса всё работает.
    """
    try:
        con.execute("CREATE INDEX IF NOT EXISTS idx_chunks_date "
                    "ON chunks(IFNULL(json_extract(meta_json,'$.date_from'),''))")
        con.commit()
    except Exception:      # noqa: BLE001 — база только для чтения / старый SQLite
        pass


def browse(source=None, query=None, date_from=None, date_to=None, author=None,
           chat=None, section=None, has_att=None, sort="date", order="asc",
           limit=50, offset=0, under=None, docs=None) -> dict:
    """Плоский список фрагментов: «показать всё подряд по отбору», без ранжирования.

    Поиск отвечает «где встречается», а лента показывает «что лежит в базе»:
    отбор по источнику, периоду и автору, сортировка по дате/размеру/источнику,
    постранично. Нужна, чтобы просматривать корпус целиком и проверять полноту
    (например, все эпизоды чата за октябрь по порядку).
    """
    con = store.connect()
    try:
        _ensure_browse_index(con)
        where, params = ["1=1"], []
        srcs = [s for s in (source if isinstance(source, (list, tuple, set)) else [source]) if s]
        if srcs:
            where.append("source IN (" + ",".join("?" * len(srcs)) + ")")
            params += srcs
            if any(str(s) == "email" for s in srcs):
                # «почта» в ленте — письма И резюме их цепочек (та же логика, что в поиске)
                where[-1] = "(" + where[-1] + " OR source='email_thread')"
        if date_from:
            where.append(f"{_BROWSE_DATE} >= ?")
            params.append(str(date_from))
        if date_to:
            where.append(f"{_BROWSE_DATE} <= ?")
            params.append(f"{date_to}T23:59:59")
        names = [a for a in (author if isinstance(author, (list, tuple, set)) else [author])
                 if a and str(a).strip()]
        if names:
            # участник независимо от источника — тот же предикат, что в search._filter_ids:
            # имя ищется в колонке автора, в отправителе письма, в списке участников
            # эпизода, в адресатах (to/cc) и в метке реплики чата «[дд.мм чч:мм Имя]»
            parts, ps = [], []
            for a in names:
                n = str(a).strip()
                parts.append("(IFNULL(author,'') LIKE ?"
                             " OR IFNULL(json_extract(meta_json,'$.sender_name'),'') LIKE ?"
                             " OR IFNULL(json_extract(meta_json,'$.participants'),'') LIKE ?"
                             " OR IFNULL(json_extract(meta_json,'$.to'),'') LIKE ?"
                             " OR IFNULL(json_extract(meta_json,'$.cc'),'') LIKE ?"
                             " OR text LIKE ?)")
                ps += [f"%{n}%"] * 5 + [f"%{n}]%"]
            where.append("(" + " OR ".join(f"({p})" for p in parts) + ")")
            params += ps
        chats = [c for c in (chat if isinstance(chat, (list, tuple, set)) else [chat]) if c]
        if chats:
            # конкретные чаты Telegram: doc_id и есть название чата
            where.append("doc_id IN (" + ",".join("?" * len(chats)) + ")")
            params += chats
        secs = [s for s in (section if isinstance(section, (list, tuple, set)) else [section])
                if s and str(s).strip()]
        if secs:
            # подраздел Confluence: путь вида «3 этап. Проектирование и разработка / Реестр…».
            # Берём и сам раздел, и всё, что лежит глубже него.
            ors, ps = [], []
            for s in secs:
                p = str(s).strip()
                if p == SECTION_NONE:
                    # «без раздела» — только про Confluence: пустой sections есть у всех
                    # прочих корпусов, и без этого условия фильтр отдавал почти всю базу
                    ors.append("(source LIKE 'confluence%' AND "
                               "IFNULL(json_extract(meta_json,'$.sections'),'')='')")
                    continue
                ors.append("(json_extract(meta_json,'$.sections') = ? OR "
                           "json_extract(meta_json,'$.sections') LIKE ?)")
                ps += [p, p + " / %"]
            where.append("(" + " OR ".join(ors) + ")")
            params += ps
        under_items = [u for u in (under if isinstance(under, (list, tuple, set))
                                   else [under]) if u]
        if under_items:
            # единый фильтр «подчинённые» (чаты Telegram, разделы/страницы Confluence):
            # тот же предикат, что в поиске — чтобы лента и выдача показывали одно и то же
            pred, ups = search._under_clause(under_items)
            if pred:
                where.append(pred)
                params += ups
        doc_items = [d for d in (docs if isinstance(docs, (list, tuple, set))
                                 else [docs]) if d]
        if doc_items:
            # отбор по конкретным документам дерева: тот же предикат, что в поиске
            pred, dps = search._docs_clause(doc_items)
            if pred:
                where.append(pred)
                params += dps
        if has_att is not None:
            if isinstance(has_att, str):
                has_att = has_att.lower() in ("1", "true", "on", "yes")
            sub = "SELECT chunk_id FROM chunk_codes WHERE kind='attach'"
            where.append(f"id {'IN' if has_att else 'NOT IN'} ({sub})")
        if query:
            where.append("(text LIKE ? OR text_lemma LIKE ? OR doc_title LIKE ?)")
            params += [f"%{query.strip()}%"] * 3
        clause = " AND ".join(where)
        col = _BROWSE_SORT.get(sort, "d")
        arrow = "DESC" if str(order).lower() == "desc" else "ASC"
        total = con.execute(f"SELECT COUNT(*) FROM chunks WHERE {clause}", params).fetchone()[0]
        # с отбором по тексту берём чанк целиком: сниппет надо центрировать вокруг
        # совпадения, иначе подсветки в ленте не видно (слово лежит глубже 320 знаков)
        text_col = "text" if query else "substr(text, 1, 320)"
        rows = con.execute(
            f"""SELECT id, source, doc_title, chunk_no, chars, author,
                       {_BROWSE_DATE} d, {text_col} snip
                  FROM chunks WHERE {clause}
                 ORDER BY {col} {arrow}, id {arrow}
                 LIMIT ? OFFSET ?""",
            params + [max(1, min(int(limit), 500)), max(0, int(offset))]).fetchall()
    finally:
        con.close()
    items = [{"id": r["id"], "source": r["source"], "title": r["doc_title"],
              "chunk_no": r["chunk_no"], "chars": r["chars"], "author": r["author"] or "",
              "date": (r["d"] or "")[:19], "snippet": _snippet(r["snip"], query=query)}
             for r in rows]
    return {"total": total, "offset": offset, "limit": limit,
            "items": items, "has_more": offset + len(items) < total}


def neighbors(chunk_id: int) -> dict:
    """Соседи фрагмента внутри его документа: «‹ 3 / 81 ›», как /c N в TUI.

    Листание нужно там, где читаешь подряд: открыл фрагмент ПМИ и идёшь по строкам
    листа, не возвращаясь в дерево. Границы документа важнее глобального id —
    иначе после последнего фрагмента документа открывался бы чужой документ.
    """
    con = store.connect()
    try:
        row = con.execute("SELECT id, source, doc_id FROM chunks WHERE id=?",
                          (chunk_id,)).fetchone()
        if not row:
            return {"prev": None, "next": None, "pos": 0, "total": 0}
        ids = [r[0] for r in con.execute(
            "SELECT id FROM chunks WHERE source=? AND doc_id=? "
            "ORDER BY (CASE WHEN ?='chat' THEN IFNULL(json_extract(meta_json,'$.date_from'),'') END),"
            " chunk_no, id",
            (row["source"], row["doc_id"], row["source"]))]
    finally:
        con.close()
    if chunk_id not in ids:
        return {"prev": None, "next": None, "pos": 0, "total": len(ids)}
    i = ids.index(chunk_id)
    return {"prev": ids[i - 1] if i > 0 else None,
            "next": ids[i + 1] if i + 1 < len(ids) else None,
            "pos": i + 1, "total": len(ids)}


def chunk(chunk_id: int) -> dict | None:
    """Полный фрагмент для карточки: текст, раздел, метаданные, ссылка."""
    con = store.connect()
    try:
        row = con.execute(
            """SELECT id, source, origin, doc_id, doc_title, page, chunk_no, chars,
                      text, chtz, bp_code, bp_codes, bp_name, codes, ft_codes, fr_codes,
                      fr_title, author, meta_json
                 FROM chunks WHERE id=?""", (chunk_id,)).fetchone()
        if not row:
            return None
        hit = dict(row)
        hit["attachments"] = _meta(hit).get("attachments") or []
        # скрыт ли фрагмент исключением (и почему) — карточка обязана это показывать:
        # иначе открытый по прямой ссылке фрагмент выглядит обычным, хотя в поиске его нет
        try:
            hit["excluded"] = exclusions.is_hidden(con, chunk_id)
            hit["exclude_reason"] = exclusions.reason_for(con, chunk_id) if hit["excluded"] else ""
        except Exception:                     # noqa: BLE001 — метка не критична
            hit["excluded"] = False
            hit["exclude_reason"] = ""
        url = None
        try:
            url = links.url_for(con, hit)
        except Exception:                     # noqa: BLE001 — ссылка не критична
            url = None
    finally:
        con.close()

    meta = _meta(hit)
    return {
        "id": hit["id"],
        "source": hit["source"],
        "origin": hit["origin"],
        "doc_id": hit["doc_id"],
        "title": hit["doc_title"] or hit["doc_id"],
        "page": hit["page"],
        "chunk_no": hit["chunk_no"],
        "label": _chunk_label(hit["source"], {
            "section": _section(meta),
            "part_no": meta.get("part_no"),
            "part_total": meta.get("part_total"),
            "m_from": meta.get("from"),
            "m_to": meta.get("to_msg"),
            "date": meta.get("date_from"),
            "date_to": meta.get("date_to"),
            "participants": meta.get("participants"),
            "text": hit["text"],
            "chunk_no": hit["chunk_no"],
        }),
        "chars": hit["chars"],
        "section": _section(meta),
        "chtz": hit["chtz"],
        "bp": hit["bp_codes"] or hit["bp_code"] or "",
        "bp_name": hit["bp_name"] or "",
        "fr": hit["fr_codes"] or "",
        "ft": hit["ft_codes"] or "",
        "codes": hit["codes"] or "",
        "fr_title": hit["fr_title"] or "",
        "author": hit["author"] or "",
        "date": _iso_date(meta),
        "file": meta.get("file") or "",
        "attachments": hit["attachments"],
        "links": _links_payload(meta),
        # фрагмент может быть скрыт из поиска целиком или вместе с источником/файлом
        "excluded": bool(hit.get("excluded")),
        "exclude_reason": hit.get("exclude_reason") or "",
        "url": url,
        "text": hit["text"] or "",
        "speakers": speakers(hit["text"] or "") if hit["source"] == "chat" else [],
        "participants": meta.get("participants") or [],
        "meta": {k: v for k, v in meta.items()
                 if k in ("folder", "subject", "sender_name", "to", "folder_name",
                          "participants", "url", "file", "topic", "kind", "project",
                          "conversation_id", "sections", "section")},
    }


# --------------------------------------------------------------------------- поиск

def hit_payload(con, hit: dict, query: str | None = None) -> dict:
    """Один фрагмент в том виде, в котором его рисует лента."""
    meta = _meta(hit)
    try:
        url = links.url_for(con, hit)
    except Exception:                          # noqa: BLE001
        url = None
    return {
        "id": hit.get("id"),
        "source": hit.get("source"),
        "origin": hit.get("origin"),
        "title": hit.get("doc_title") or hit.get("doc_id") or "",
        "doc_id": hit.get("doc_id"),
        "section": _section(meta),
        "page": hit.get("page"),
        "chunk_no": hit.get("chunk_no"),
        "chars": hit.get("chars"),
        "chtz": hit.get("chtz"),
        "fr": hit.get("fr_codes") or "",
        "ft": hit.get("ft_codes") or "",
        "bp": hit.get("bp_codes") or "",
        "fr_title": hit.get("fr_title") or "",
        "author": hit.get("author") or "",
        "date": _iso_date(meta),
        "attachments": hit.get("attachments") or [],
        "cos": hit.get("cos"),
        "score": hit.get("score"),
        "url": url,
        "snippet": _snippet(hit.get("text") or "", query=query),
        "label": search.describe(hit),
        "speakers": speakers(hit.get("text") or "") if hit.get("source") == "chat" else [],
        # лента: повтор документа со страницы выше и прикреплённые соседи («шире»)
        "same_doc": bool(hit.get("same_doc")),
        "neighbour": bool(hit.get("neighbour")),
        "neighbours": hit.get("neighbours") or [],
    }


def _search_key(params: dict) -> str:
    return json.dumps(params, sort_keys=True, ensure_ascii=False, default=str)


def hits_payload(hits: list[dict], query: str | None = None) -> list[dict]:
    """Сырые фрагменты `search.hybrid` → JSON для ленты."""
    con = store.connect()
    try:
        return [hit_payload(con, h, query) for h in hits]
    finally:
        con.close()


def find_raw(query: str, *, k: int = 6, sources=None, chtz=None, fr=None,
             date_from=None, date_to=None, project=None, author=None,
             has_att=None, doc_id=None, section=None, under=None,
             author_role: str | None = None, docs=None) -> list[dict]:
    """Сырые фрагменты `search.hybrid` — нужны и для выдачи, и для синтеза."""
    return search.hybrid(query, k=k, source=sources, chtz=chtz, fr=fr,
                         date_from=date_from or None, date_to=date_to or None,
                         project=project, author=author or None,
                         has_attachments=has_att, doc_id=doc_id or None,
                         section=section or None, under=under,
                         author_role=author_role, docs=docs)


def find(query: str, *, k: int = 6, sources=None, chtz=None, fr=None,
         date_from=None, date_to=None, project=None, author=None,
         has_att=None, doc_id=None, section=None, under=None, raw: bool = False,
         author_role: str | None = None, limit: int | None = None, offset: int = 0,
         wider: bool = False, docs=None) -> dict:
    """Гибридный поиск без модели. Кэш — по полному набору параметров.

    `limit`/`offset` — страница ленты («искать далее»): список ранжируется один раз с
    фиксированной глубиной, страница — его срез, поэтому страницы стыкуются. `wider` —
    режим «шире»: порог ниже планки + соседние фрагменты, прикреплённые к карточкам.
    """
    page_limit = int(limit or k)
    params = {"q": query.strip(), "k": k, "sources": sorted(sources or []),
              "chtz": chtz, "fr": fr, "from": date_from, "to": date_to,
              "project": project, "author": author, "att": has_att, "doc": doc_id,
              "sec": section, "under": sorted(under or []), "role": author_role,
              "docs": sorted(docs or []),
              "limit": page_limit, "offset": int(offset or 0), "wider": bool(wider)}
    key = "find:" + _search_key(params)
    cached = _cache_get(_search_cache, key)
    if cached is not None:
        out = dict(cached)
        out["cached"] = True
        return out

    t0 = time.perf_counter()
    info = search.hybrid_paged(query, limit=page_limit, offset=int(offset or 0),
                               wider=wider, source=sources, chtz=chtz, fr=fr,
                               date_from=date_from or None, date_to=date_to or None,
                               project=project, author=author or None,
                               has_attachments=has_att, doc_id=doc_id or None,
                               section=section or None, under=under,
                               author_role=author_role, docs=docs)
    hits = info.pop("hits")
    con = store.connect()
    try:
        payload = [hit_payload(con, h, query) for h in hits]
    finally:
        con.close()
    out = {"hits": payload, "ms": round((time.perf_counter() - t0) * 1000),
           "cached": False,
           "degraded": bool(hits and hits[0].get("degraded")),
           "search_ms": search.LAST_TIMINGS.get("search_ms"),
           "embed_ms": search.LAST_TIMINGS.get("embed_ms"),
           # лента: сколько всего прошло порог и куда идти дальше
           "total": info.get("total"), "offset": info.get("offset"),
           "limit": info.get("limit"), "next_offset": info.get("next_offset"),
           "exhausted": info.get("exhausted"),
           "wider": bool(wider),
           "plan": dict(search.LAST_PLAN),
           "raw": hits if raw else None}
    _cache_put(_search_cache, key, {k2: v for k2, v in out.items() if k2 != "raw"})
    return out


def _groups_payload(groups: list[dict] | None) -> list[dict]:
    """Группы фрагментов (документ = один источник) → JSON для ленты."""
    out = []
    for i, g in enumerate(groups or [], 1):
        first = g.get("first") or {}
        out.append({"n": i, "label": g.get("label") or search.describe(first),
                    "ids": g.get("ids") or [], "url": g.get("url"),
                    "source": first.get("source"), "chtz": first.get("chtz"),
                    "fr": first.get("fr_codes") or "", "page": first.get("page"),
                    "title": first.get("doc_title") or first.get("doc_id"),
                    "texts": (g.get("texts") or [])[:2]})
    return out


def synthesize(raw_hits: list[dict], question: str, *, model: str | None = None,
               lang: str | None = None, translate_quotes: bool | None = None) -> dict:
    """Синтез ответа по уже найденной выдаче: номера S1…S соответствуют ленте.

    `lang`/`translate_quotes` — настройки языка синтеза и перевода цитат: панель
    передаёт их с каждым вопросом, поэтому менять их можно без перезапуска сервера.
    """
    res = ask_mod.answer_from_hits(raw_hits, question, model=model,
                                   lang=lang, translate_quotes=translate_quotes)
    con = store.connect()
    try:
        payload_hits = [hit_payload(con, h, question) for h in res.get("hits") or []]
    finally:
        con.close()
    groups = _groups_payload(res.get("groups"))
    usage = res.get("usage") or {}
    # имя документа в ответе — ссылка на первоисточник из книги-реестра
    answer = ref_links.linkify_answer(res.get("answer") or "", res.get("groups"))
    return {"answer": answer, "found": bool(res.get("found")),
            "sources": groups, "hits": payload_hits,
            "usage": usage, "elapsed": res.get("elapsed"),
            "model": res.get("model"), "document": res.get("document"),
            "related": res.get("related") or [],
            "lang": res.get("lang"), "translate_citations": res.get("translate_citations"),
            "code_links": res.get("code_links") or []}


def ask(question: str, *, k: int = 6, sources=None, chtz=None, fr=None,
        date_from=None, date_to=None, project=None, model: str | None = None,
        author=None, has_att=None, doc_id=None,
        section=None, under=None, author_role=None,
        limit: int | None = None, offset: int = 0, wider: bool = False,
        lang: str | None = None, translate_quotes: bool | None = None,
        docs=None) -> dict:
    """Синтез ответа по найденным фрагментам.

    `limit`/`offset`/`wider`/`section`/`under`/`author_role` принимаются потому, что
    панель передаёт сюда общий набор параметров поиска (`/api/ask?…`): без них падало
    `TypeError: ask() got an unexpected keyword argument 'limit'`. Синтез всегда идёт
    по `k` фрагментам, поэтому постраничность здесь не применяется.

    `lang`/`translate_quotes` — язык синтеза и перевод цитат: входят в ключ кэша,
    иначе ответ на русском вернулся бы из кэша на английский запрос.
    """
    params = {"q": question.strip(), "k": k, "sources": sorted(sources or []),
              "chtz": chtz, "fr": fr, "from": date_from, "to": date_to,
              "project": project, "author": author, "att": has_att,
              "doc": doc_id, "section": section, "under": sorted(under or []),
              "role": author_role, "kind": "ask",
              "docs": sorted(docs or []),
              "lang": lang or "", "tq": translate_quotes}
    key = "ask:" + _search_key(params)
    cached = _cache_get(_search_cache, key)
    if cached is not None:
        out = dict(cached)
        out["cached"] = True
        return out
    t0 = time.perf_counter()
    raw = find_raw(question, k=k, sources=sources, chtz=chtz, fr=fr,
                   date_from=date_from, date_to=date_to, project=project,
                   author=author, has_att=has_att, doc_id=doc_id,
                   section=section, under=under, author_role=author_role, docs=docs)
    out = synthesize(raw, question, model=model, lang=lang,
                     translate_quotes=translate_quotes)
    out["ms"] = round((time.perf_counter() - t0) * 1000)
    out["cached"] = False
    out["search_ms"] = search.LAST_TIMINGS.get("search_ms")
    _cache_put(_search_cache, key, out)
    return out


def research(question: str, *, k: int | None = None, sources=None, chtz=None, fr=None,
             date_from=None, date_to=None, project=None, author=None, has_att=None,
             doc_id=None, section=None, under=None, author_role=None,
             model: str | None = None, max_subqueries: int | None = None,
             plan_only: bool = False, lang: str | None = None,
             translate_quotes: bool | None = None, emit=None, docs=None,
             ai_search: bool = False) -> dict:
    """Режим «исследование»: план → поиски по аспектам → синтез по разделам.

    `ai_search` — флаг «ИИ-поиск»: аспекты определяет модель по смыслу вопроса,
    а не список `research.facets` из профиля.
    `emit(name, payload)` получает события для SSE-потока. Фрагменты в кадре
    `hits` — уже карточки ленты (`hit_payload`), поэтому браузер рисует их тем же
    `fragsBlock`, что и обычный поиск.
    """
    params = {"q": question.strip(), "k": k, "sources": sorted(sources or []),
              "chtz": chtz, "fr": fr, "from": date_from, "to": date_to,
              "project": project, "author": author, "att": has_att,
              "doc": doc_id, "section": section, "under": sorted(under or []),
              "role": author_role, "kind": "research", "plan_only": bool(plan_only),
              "docs": sorted(docs or []), "ai": bool(ai_search),
              "mq": max_subqueries, "lang": lang or "", "tq": translate_quotes,
              "model": model or ""}
    key = "research:" + _search_key(params)
    cached = _cache_get(_search_cache, key)
    if cached is not None:
        out = dict(cached)
        out["cached"] = True
        if emit is not None:
            emit("plan", out.get("plan") or {})
            emit("hits", {"hits": out.get("hits") or [],
                          "coverage": out.get("coverage") or [],
                          "plan": out.get("plan") or {}})
        return out

    def relay(name: str, payload: dict) -> None:
        """События ядра → события панели: фрагменты превращаются в карточки."""
        if emit is None:
            return
        if name != "merged":
            emit(name, payload)
            return
        con = store.connect()
        try:
            hits = [hit_payload(con, h, question)
                    for h in payload.get("hits") or []]
        finally:
            con.close()
        emit("hits", {"hits": hits, "coverage": payload.get("coverage") or [],
                      "plan": payload.get("plan") or {},
                      "ms": round((time.perf_counter() - t0) * 1000)})

    t0 = time.perf_counter()
    raw = research_mod.run(question, k=k, source=sources, chtz=chtz, fr=fr,
                           date_from=date_from or None, date_to=date_to or None,
                           project=project, author=author or None,
                           has_attachments=has_att, doc_id=doc_id or None,
                           section=section or None, under=under,
                           author_role=author_role, lang=lang,
                           translate_quotes=translate_quotes, model=model,
                           max_subqueries=max_subqueries, plan_only=plan_only,
                           ai=ai_search, emit=relay, docs=docs)
    con = store.connect()
    try:
        payload_hits = [hit_payload(con, h, question) for h in raw.get("hits") or []]
    finally:
        con.close()
    out = {"answer": raw.get("answer") or "", "found": bool(raw.get("found")),
           "sources": _groups_payload(raw.get("groups")), "hits": payload_hits,
           "plan": raw.get("plan") or {}, "coverage": raw.get("coverage") or [],
           "aspects_ok": raw.get("aspects_ok"), "aspects_total": raw.get("aspects_total"),
           "partial": bool(raw.get("partial")), "searches": raw.get("searches") or [],
           "plan_only": bool(plan_only),
           "ai": bool(ai_search),
           "usage": raw.get("usage") or {}, "elapsed": raw.get("elapsed"),
           "model": raw.get("model"), "lang": raw.get("lang"),
           "translate_citations": raw.get("translate_citations"), "cached": False}
    out["ms"] = round((time.perf_counter() - t0) * 1000)
    _cache_put(_search_cache, key, out)
    return out


# ------------------------------------------------------------------- карточка ФР

def fr(code: str) -> dict:
    """Карточка требования (`/fr <код>`) для веб-панели: ФТ/ФР, ЧТЗ, обсуждения.

    Данные те же, что у `kb.cli fr` и `/fr` в боте, только структурой: панель рисует
    ссылки и кнопку «открыть фрагмент» сама. До этого карточки в вебе не было вовсе —
    подсказка `/fr` в композере стояла, а ввод уходил синтезом модели.
    """
    from . import fr_card
    card = fr_card.build(code)
    norm = card.get("code") or ""
    if not norm:
        return {"found": False, "code": (code or "").strip().upper(),
                "error": "не распознан код требования, напр.: /fr СЕБ07"}
    verdict_text, url = fr_card.verdict(card)
    chtz = card.get("chtz") or {}
    mentions = [m for m in (chtz.get("mentioned") or []) if m.get("code")]
    return {
        "found": bool(card.get("master") or chtz.get("code") or mentions),
        "code": norm,
        "master": card.get("master"),
        "master_file": fr_card.MASTER_FILE,
        "verdict": verdict_text,
        "url": url,
        "chtz": {"code": chtz.get("code") or "", "title": chtz.get("title") or "",
                 "url": chtz.get("url") or ""},
        "mentions": [{"code": m.get("code") or "", "title": m.get("title") or "",
                      "url": m.get("url") or ""} for m in mentions],
        "card_id": card.get("chtz_card_id"),
        # переходы внутрь базы: запись реестра ФР из мастер-файла и первый фрагмент текста ЧТЗ
        "master_id": (card.get("master") or {}).get("id"),
        "chtz_chunk_id": chtz.get("chunk_id"),
        "discussions": [{"origin": d.get("origin") or "", "date": d.get("date") or "",
                         "author": d.get("author") or "", "doc_title": d.get("doc_title") or "",
                         "snippet": d.get("snippet") or "", "url": d.get("url") or ""}
                        for d in (card.get("discussions") or [])],
    }


# --------------------------------------------------------------------------- прогрев

def warm() -> dict:
    """Прогрев: модель эмбеддингов + горячий путь поиска.

    Без него первый поиск пользователя стоит ~9 с (загрузка ONNX bge-m3 и кэшей ОС).
    """
    t0 = time.perf_counter()
    emb_ms = None
    try:
        t1 = time.perf_counter()
        embed.embed_texts_cached(["прогрев базы знаний"])
        emb_ms = round((time.perf_counter() - t1) * 1000)
    except Exception as exc:                     # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    t2 = time.perf_counter()
    try:
        find_raw("прогрев базы знаний", k=1)
    except Exception:                            # noqa: BLE001
        pass
    return {"ok": True, "embed_ms": emb_ms,
            "search_ms": round((time.perf_counter() - t2) * 1000),
            "total_ms": round((time.perf_counter() - t0) * 1000),
            "backend": embed.status_light().get("backend")}


def health() -> dict:
    """Быстрая диагностика для индикатора в шапке (без полного `health.check`)."""
    from . import lockfile
    db = config.DB_PATH
    out = {"db": str(db), "db_exists": db.exists(),
           "db_mb": round(db.stat().st_size / 1048576, 1) if db.exists() else 0,
           "vectors_mb": round(config.VEC_PATH.stat().st_size / 1048576, 1)
           if config.VEC_PATH.exists() else 0,
           "embed_backend": embed.status_light().get("backend"),
           "chat_model": config.CHAT_MODEL,
           "project": config.DEFAULT_PROJECT}
    try:
        out["busy"] = lockfile.busy()
        out["busy_detail"] = lockfile.describe() if out["busy"] else ""
    except Exception:                            # noqa: BLE001
        out["busy"] = False
    if db.exists():
        con = store.connect()
        try:
            out["build"] = store.get_meta(con)
            out["chunks"] = con.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
        finally:
            con.close()
    out["cache"] = cache_stats()
    out["pid"] = os.getpid()
    return out
