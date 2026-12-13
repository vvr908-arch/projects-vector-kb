# -*- coding: utf-8 -*-
"""Именованные срезы базы знаний: «искать только в почте / чатах / Confluence».

Один реестр для CLI, TUI и бота: одинаковые названия, одинаковый смысл фильтра.
Срез — набор параметров `search.hybrid`: source (тип корпуса), origin (подтип,
ищется подстрокой), project (метка проекта, `*` — все, `!X` — кроме X) или
lemma_like (подстрока по леммам текста).

Два источника срезов:
  1. встроенные универсальные (почта, чаты, Confluence, встречи, весь корпус) —
     работают на любом проекте;
  2. `scopes:` в профиле проекта — предметные срезы (документы, ПМИ, доработки …).
     Срез из профиля с тем же `key` замещает встроенный.

Почему срезов не бывает «много»: срез с пустым результатом хуже, чем его отсутствие,
поэтому в профиль стоит добавлять только те, где данные действительно есть.
"""
from __future__ import annotations

from . import project_config

UNIVERSAL: list[dict] = [
    {"key": "почта", "label": "Почта проекта (входящие и отправленные)",
     "params": {"source": ["email", "email_thread"]},
     "names": ("почта", "письма", "мейл", "mail", "email")},
    {"key": "почта-отправленные", "label": "Почта: отправленные (SENT) — наши письма и ответы",
     "params": {"source": "email", "folder": "SENT"},
     "names": ("почта-отправленные", "отправленные", "исходящие", "sent",
               "мои письма", "наши письма")},
    {"key": "почта-входящие", "label": "Почта: входящие (INBOX)",
     "params": {"source": "email", "folder": "INBOX"},
     "names": ("почта-входящие", "входящие", "inbox", "полученные")},
    {"key": "чат", "label": "Чаты проекта (Telegram)",
     "params": {"source": "chat"},
     "names": ("чат", "чаты", "телеграм", "тг", "telegram")},
    {"key": "переписка", "label": "Переписка: почта + чаты (договорённости, история обсуждений)",
     "params": {"source": ["email", "email_thread", "chat"]},
     "names": ("переписка", "переписки", "переписку", "корреспонденция",
               "почта и чат", "письма и чат", "договорённости", "договоренности")},
    {"key": "confluence", "label": "Confluence (все пространства проекта)",
     # источник = пространство (`confluence:<SPACE>`), поэтому срез — по префиксу:
     # одно пространство сегодня, несколько завтра, срез от этого не меняется
     "params": {"source": "confluence*"},
     "names": ("confluence", "конфлюенс", "вики", "wiki")},
    {"key": "конфлю-видео", "label": "Confluence: раздел «Видео Встреч» (записи встреч)",
     "params": {"source": "confluence*", "section": "Видео Встреч"},
     "names": ("конфлю-видео", "видео конфлюенс", "конфлюенс видео", "записи встреч конфлюенс")},
    {"key": "встречи", "label": "Встречи и демонстрации (транскрипты, Q&A)",
     "params": {"source": "meeting"},
     "names": ("встречи", "встреча", "видео", "демонстрации", "демо", "записи")},
    {"key": "весь-корпус", "label": "ВСЯ база без фильтра по проекту (все источники)",
     "params": {"project": "*"},
     "names": ("весь-корпус", "вся база", "без-фильтра", "все-проекты")},
]

RESET_WORDS = ("всё", "все", "сброс", "снять", "любой", "везде", "вся база", "off", "0",
               "all", "any", "clear", "reset", "everywhere")


def _merged() -> list[dict]:
    """Встроенные срезы + срезы профиля (профиль замещает по `key`)."""
    extra = project_config.get("scopes") or []
    by_key: dict[str, dict] = {}
    order: list[str] = []
    for scope in UNIVERSAL:
        by_key[scope["key"]] = dict(scope)
        order.append(scope["key"])
    for scope in extra if isinstance(extra, list) else []:
        if not isinstance(scope, dict) or not scope.get("key"):
            continue
        item = dict(scope)
        item["names"] = tuple(item.get("names") or ())
        item.setdefault("label", item["key"])
        if item["key"] not in by_key:
            order.append(item["key"])
        by_key[item["key"]] = item
    return [by_key[k] for k in order]


def all_scopes() -> list[dict]:
    return _merged()


def norm(value: str) -> str:
    """«Мастер-файл» и «мастер файл» — одно и то же."""
    s = (value or "").strip().lower().replace("ё", "е")
    return " ".join(s.replace("-", " ").replace("_", " ").split())


def find(name: str) -> dict | None:
    """Срез по названию (в т.ч. русскому синониму) или None."""
    want = norm(name)
    if not want:
        return None
    for scope in all_scopes():
        if want == norm(scope["key"]):
            return scope
        if any(want == norm(n) for n in scope.get("names") or ()):
            return scope
    return None


def resolve(arg: str) -> tuple[dict | None, str | None]:
    """Разбор аргумента команды: (срез, ошибка). Пустой аргумент — «всё»."""
    text = norm(arg)
    if text in RESET_WORDS:
        return None, None
    scope = find(text)
    if scope:
        return scope, None
    return None, f"неизвестный срез «{arg.strip()}»"


def params(scope: dict | None) -> dict:
    """Параметры для search.hybrid / ask.ask; None — вся база."""
    return dict((scope or {}).get("params") or {})


def label(scope: dict | None) -> str:
    return scope["label"] if scope else "вся база"


def keys() -> list[str]:
    return [s["key"] for s in all_scopes()]


def listing() -> str:
    """Список срезов одной строкой на срез: ключ — подпись."""
    scopes = all_scopes()
    width = max(len(s["key"]) for s in scopes)
    return "\n".join(f"  {s['key'].ljust(width)}  {s['label']}" for s in scopes)


# совместимость с прежним API: SCOPES как список встроенных срезов
SCOPES = UNIVERSAL
