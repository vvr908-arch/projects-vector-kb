# -*- coding: utf-8 -*-
"""Отбор релевантного контекста диалога.

Правило: предыдущий вопрос подмешивается в текущий, только если тема та же.
Иначе история игнорируется — иначе вопрос «/fr ЗКП37» получает ответ про ПРД181
из предыдущей реплики (наблюдалось в TUI и боте).
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from kb import textutil  # noqa: E402

STOP = set("""что кто как где когда почему зачем какой какая какие сколько это этот эта эти
есть был была были быть можно нужно надо еще ещё теперь сейчас тогда там тут вот все всё
про для или при чем чём его ее её их мы вы они оно мне тебе нам вам меня тебя нас вас
ли же бы да нет не ни а и но тоже также только уже вообще очень более менее самый
из от до по на в во с со к ко у о об за над под без через после перед между
документ документы работы работа сделать сделали делать известно расскажи покажи
подскажи вопрос ответ""")


def lemmas(text: str) -> set[str]:
    try:
        norm = textutil.lemmatize(text or "")
    except Exception:
        norm = (text or "").lower()
    return {w for w in re.findall(r"[а-яёa-z0-9]{4,}", norm) if w not in STOP}


def codes(text: str) -> set[str]:
    from kb import fr_card
    return set(fr_card.codes_in(text or ""))


def relevant(prev_question: str, question: str) -> bool:
    """Относится ли предыдущий вопрос к текущему."""
    if not prev_question or not question:
        return False
    cp, cc = codes(prev_question), codes(question)
    # кодовые вопросы: тема задаётся кодом, разные коды — разные темы
    if cp or cc:
        return bool(cp & cc)
    a, b = lemmas(prev_question), lemmas(question)
    if not a or not b:
        return False
    return len(a & b) / min(len(a), len(b)) >= 0.25


def filter_history(history: list[dict], question: str) -> list[dict]:
    """Оставить из истории только реплики по той же теме (не более двух)."""
    if not history:
        return []
    kept: list[dict] = []
    cur = question
    for item in reversed(history):              # от свежих к старым
        q = (item.get("question") or "").strip()
        if relevant(q, cur):
            kept.append(item)
            cur = q                           # цепочка: следующий проверяем с этим вопросом
        else:
            break
    return list(reversed(kept))[:2]
