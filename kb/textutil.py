"""Нормализация текста, коды ФР/ЧТЗ, лемматизация для полнотекстового индекса."""
from __future__ import annotations

import atexit
import functools
import hashlib
import pathlib
import re
import threading
import time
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
def _lemma_ru(word: str) -> str:
    try:
        import pymorphy3
        return _analyzer().parse(word)[0].normal_form
    except Exception:
        return _fallback_stem(word)


@functools.lru_cache(maxsize=200_000)
def _lemma_en_cached(word: str) -> str:
    return _lemma_en(word)


def _en_lemmas_on() -> bool:
    """Нужны ли английские основы: только мультиязычному поиску.

    У проекта без англоязычных источников (у этого проекта: кросс-язык выключен, английского в корпусе
    почти нет) разбор латиницы ничего не даёт, зато потребовал бы пересчёта `text_lemma` у
    всех фрагментов и обесценил бы кэш лемм. Поэтому разбор включается флагом профиля
    `search.cross_language.enabled`: выключен → латиница остаётся как есть (прежнее поведение).
    Флаг читается с задержкой 30 с, чтобы сборка не дёргала профиль на каждом фрагменте.
    """
    global _EN_ON, _EN_ON_TS
    now = time.time()
    if _EN_ON is None or now - _EN_ON_TS > 30:
        try:
            from . import config                     # ленивый импорт: убирает цикл
            _EN_ON = bool(config.cross_language_settings().get("enabled"))
        except Exception:                            # noqa: BLE001 — нет профиля: не разбираем
            _EN_ON = False
        _EN_ON_TS = now
    return _EN_ON


def _lemma(word: str) -> str:
    w = word.lower()
    if not re.search(r"[а-яё]", w):
        return _lemma_en_cached(w) if _en_lemmas_on() else w
    return _lemma_ru(w)


# --------------------------------------------------------------- английские основы
# Русский текст разбирает pymorphy3, английский до 15.12 не разбирался вовсе: слово
# возвращалось как есть, и в FTS лежали формы («requirements», «transferred»,
# «processors»). Из-за этого лексическая нога не находила английские словоформы, а
# кросс-языковой проход по русскому корпусу опирался только на вектор. Для FTS нужна не
# словарная лемма, а СОГЛАСОВАННОСТЬ индекса и запроса, поэтому английский идёт через
# Snowball (Porter2): и текст, и запрос усекаются одинаково.
_LEMMA_VERSION = "2"       # входит в ключ кэша, только когда включён разбор латиницы
_EN_STEM = None
_EN_ON = None              # кэш флага профиля (см. _en_lemmas_on)
_EN_ON_TS = 0.0


def _en_stemmer():
    global _EN_STEM
    if _EN_STEM is None:
        try:
            import snowballstemmer
            _EN_STEM = snowballstemmer.stemmer("english")
        except Exception:                       # нет пакета — работает фолбэк
            _EN_STEM = False
    return _EN_STEM


_EN_SUFFIXES = ("ational", "ization", "ations", "ingly", "edly", "ments", "ment", "ness",
                "ities", "ity", "ies", "ing", "ers", "er", "ed", "es", "s", "ly", "al")


def _fallback_stem_en(w: str) -> str:
    for suf in _EN_SUFFIXES:
        if len(w) - len(suf) >= 3 and w.endswith(suf):
            return w[: -len(suf)]
    return w


def _lemma_en(word: str) -> str:
    """Основа английского слова. Коды и числа не трогаем: «FRC01», «1c», «2026»."""
    w = word.lower()
    if len(w) <= 3 or any(ch.isdigit() for ch in w):
        return w
    stemmer = _en_stemmer()
    if stemmer:
        try:
            return stemmer.stemWord(w)
        except Exception:                       # noqa: BLE001 — падение стеммера не критично
            pass
    return _fallback_stem_en(w)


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
    # Режим разбора латиницы входит в ключ, только когда он включён: с выключенным флагом
    # ключ совпадает с прежним, и накопленный кэш (~99 тыс. текстов) остаётся годным.
    body = text.strip().lower()
    if _en_lemmas_on():
        body = f"v{_LEMMA_VERSION}|{body}"
    return hashlib.md5(body.encode("utf-8")).hexdigest()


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
