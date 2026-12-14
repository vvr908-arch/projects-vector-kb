"""Нормализация текста, коды ФР/ЧТЗ, лемматизация для полнотекстового индекса."""
from __future__ import annotations

import atexit
import functools
import hashlib
import pathlib
import re
import threading
import unicodedata

CODE_RE = re.compile(r"\b[А-ЯЁ]{2,4}\d{2,3}\b")
WORD_RE = re.compile(r"[0-9A-Za-zА-Яа-яЁё]+")

_STOP = {
    "и", "в", "во", "не", "что", "он", "на", "я", "с", "со", "как", "а", "то", "все",
    "она", "так", "его", "но", "да", "ты", "к", "у", "же", "вы", "за", "бы", "по",
    "только", "ее", "мне", "было", "вот", "от", "меня", "еще", "нет", "о", "из",
    "ему", "теперь", "когда", "даже", "ну", "вдруг", "ли", "если", "уже", "или",
    "ни", "быть", "был", "него", "до", "вас", "нибудь", "опять", "уж", "вам", "ведь",
    "там", "потом", "себя", "ничего", "ей", "может", "они", "тут", "где", "есть",
    "надо", "ней", "для", "мы", "тебя", "их", "чем", "была", "сам", "чтоб", "без",
    "будто", "чего", "раз", "тоже", "себе", "под", "будет", "ж", "тогда", "кто",
    "этот", "того", "потому", "этого", "какой", "совсем", "ним", "здесь", "этом",
    "один", "почти", "мой", "тем", "чтобы", "нее", "сейчас", "были", "куда", "зачем",
    "всех", "никогда", "можно", "при", "наконец", "два", "об", "другой", "хоть",
    "после", "над", "больше", "тот", "через", "эти", "нас", "про", "всего", "них",
    "какая", "много", "разве", "три", "эту", "моя", "впрочем", "хорошо", "свою",
    "этой", "перед", "иногда", "лучше", "чуть", "том", "нельзя", "такой", "им",
    "более", "всегда", "конечно", "всю", "между", "это",
}


def normalize(text: str) -> str:
    t = unicodedata.normalize("NFC", text or "")
    t = t.replace("\r\n", "\n").replace("\xa0", " ")
    t = re.sub(r"[ \t]{2,}", " ", t)
    t = re.sub(r"\n{3,}", "\n\n", t)
    return t.strip()


def extract_codes(text: str) -> list[str]:
    return sorted({m.group(0) for m in CODE_RE.finditer((text or "").upper())})


@functools.lru_cache(maxsize=200_000)
def _lemma(word: str) -> str:
    w = word.lower()
    if not re.search(r"[а-яё]", w):
        return w
    try:
        import pymorphy3
        return _analyzer().parse(w)[0].normal_form
    except Exception:
        return _fallback_stem(w)


@functools.lru_cache(maxsize=1)
def _analyzer():
    import pymorphy3
    return pymorphy3.MorphAnalyzer()


_SUFFIXES = ("иями", "ями", "ами", "ов", "ев", "ий", "ый", "ая", "ое", "ые", "ых",
             "ам", "ям", "ах", "ях", "ом", "ем", "ой", "ей", "ую", "юю", "ия", "ии",
             "а", "я", "ы", "и", "у", "ю", "е", "о", "ь")


def _fallback_stem(w: str) -> str:
    for suf in _SUFFIXES:
        if len(w) - len(suf) >= 3 and w.endswith(suf):
            return w[: -len(suf)]
    return w


def lemmatize(text: str) -> str:
    """Нормализованная строка для FTS: леммы без стоп-слов, коды сохраняются.

    Результат кэшируется на диск (`kb/data/lemma_cache.sqlite`): лемматизация стоит
    ~0,3 с на чанк, и полная пересборка 37 тыс. фрагментов упиралась в 3,5–4 часа —
    из-за этого сборка попадала в таймаут ночного прогона и обрывалась на середине.
    Тексты между ночами почти не меняются, поэтому кэш снимает почти всю работу.
    """
    body = text or ""
    if len(body) < 40:                     # короткие строки считаются мгновенно
        return _lemmatize_raw(body)
    key = _text_key(body)
    hit = _MEM.get(key)
    if hit is None:
        hit = _disk_get(key)
        if hit is not None and len(_MEM) < _MEM_CAP:
            _MEM[key] = hit
    if hit is not None:
        return hit
    val = _lemmatize_raw(body)
    if len(_MEM) < _MEM_CAP:
        _MEM[key] = val
    _disk_put(key, val)
    return val


def _lemmatize_raw(text: str) -> str:
    out: list[str] = []
    for tok in WORD_RE.findall((text or "").lower()):
        if tok in _STOP:
            continue
        if CODE_RE.fullmatch(tok.upper()) or tok.isdigit():
            out.append(tok)
            continue
        out.append(_lemma(tok))
    return " ".join(out)


# --------------------------------------------------------------- кэш лемм на диске
_MEM: dict[str, str] = {}
_MEM_CAP = 20000
_CACHE_CON = None            # устарело: соединение теперь своё на поток (см. _cache_con)
_CACHE_LOCAL = threading.local()
_CACHE_PATH = pathlib.Path(__file__).resolve().parent / "data" / "lemma_cache.sqlite"
_PENDING: dict[str, str] = {}


def _text_key(text: str) -> str:
    return hashlib.md5(text.strip().lower().encode("utf-8")).hexdigest()


def _cache_con():
    """Соединение с кэшем лемм: отдельный файл, чтобы не мешать сборке и вебу.

    Соединение своё НА ПОТОК (threading.local): скрининг «Анализа» ищет по источникам
    параллельно, а sqlite3-соединение нельзя использовать из чужого потока.
    """
    con = getattr(_CACHE_LOCAL, "con", None)
    if con is not None:
        return con or None
    try:
        import sqlite3
        _CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(_CACHE_PATH, timeout=5)
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
        con.execute("CREATE TABLE IF NOT EXISTS lemma(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        con.commit()
        _CACHE_LOCAL.con = con
    except Exception:                      # noqa: BLE001 — кэш не критичен для работы
        _CACHE_LOCAL.con = False
    return getattr(_CACHE_LOCAL, "con", None) or None


def _disk_get(key: str) -> str | None:
    con = _cache_con()
    if con is None:
        return None
    try:
        row = con.execute("SELECT value FROM lemma WHERE key=?", (key,)).fetchone()
        return row[0] if row else None
    except Exception:                      # noqa: BLE001
        return None


def _disk_put(key: str, value: str) -> None:
    _PENDING[key] = value
    if len(_PENDING) >= 500:
        flush_cache()


def flush_cache() -> int:
    """Записать накопленные леммы одним пакетом (вызывается по ходу и на выходе)."""
    global _PENDING
    con = _cache_con()
    if con is None or not _PENDING:
        _PENDING = {}
        return 0
    batch, _PENDING = _PENDING, {}
    try:
        con.executemany("INSERT OR REPLACE INTO lemma(key, value) VALUES (?, ?)",
                        list(batch.items()))
        con.commit()
        return len(batch)
    except Exception:                      # noqa: BLE001
        return 0


def cache_stats() -> dict:
    con = _cache_con()
    if con is None:
        return {"ok": False}
    try:
        n = con.execute("SELECT COUNT(*) FROM lemma").fetchone()[0]
        size = _CACHE_PATH.stat().st_size // 1024 if _CACHE_PATH.exists() else 0
        return {"ok": True, "rows": n, "kb": size, "path": str(_CACHE_PATH)}
    except Exception:                      # noqa: BLE001
        return {"ok": False}


atexit.register(flush_cache)


def sha1(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()
