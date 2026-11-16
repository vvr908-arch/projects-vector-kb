"""Нормализация текста, коды ФР/ЧТЗ, лемматизация для полнотекстового индекса."""
from __future__ import annotations

import functools
import hashlib
import re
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
    """Нормализованная строка для FTS: леммы без стоп-слов, коды сохраняются."""
    out: list[str] = []
    for tok in WORD_RE.findall((text or "").lower()):
        if tok in _STOP:
            continue
        if CODE_RE.fullmatch(tok.upper()) or tok.isdigit():
            out.append(tok)
            continue
        out.append(_lemma(tok))
    return " ".join(out)


def sha1(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()
