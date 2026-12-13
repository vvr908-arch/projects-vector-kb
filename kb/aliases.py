# -*- coding: utf-8 -*-
"""Русские двойники команд бота и TUI (Telegram регистрирует в меню только латиницу).

Один источник для kb.bot и kb.tui: иначе /ФР в верхнем регистре распознаётся в одном
клиенте и не распознаётся в другом, и запрос молча уходит в модель как обычный текст.
"""
from __future__ import annotations

import re

ALIASES = {
    "фр": "/fr", "фт": "/fr", "чз": "/fr", "чтз": "/fr", "требование": "/fr", "карточка": "/fr",
    "найти": "/find", "поиск": "/find", "найди": "/find",
    "чанк": "/c", "chunk": "/c", "текст": "/c", "фрагмент": "/c",
    "срез": "/scope", "фильтр": "/scope", "scope": "/scope", "только": "/scope",
    "анализ": "/analyze", "analyze": "/analyze", "разбор": "/analyze", "разбери": "/analyze",
    "исследование": "/research", "исследуй": "/research", "ресерч": "/research",
    "спросить": "/ask", "вопрос": "/ask", "ответ": "/ask",
    "задачи": "/tasks", "поручения": "/tasks",
    "проект": "/project", "проекты": "/project",
    "язык": "/language", "языки": "/language", "lang": "/language",
    "сводка": "/digest", "дайджест": "/digest",
    "статистика": "/stats", "база": "/stats",
    "расход": "/usage",
    "кто": "/id",
    "помощь": "/help", "справка": "/help", "начать": "/start", "старт": "/start",
    "выход": "/q", "quit": "/q", "exit": "/q", "очистить": "/cls", "clear": "/cls",
    "офлайн": "/offline", "offline": "/offline", "онлайн": "/online", "online": "/online",
}


def apply_alias(text: str) -> str:
    """«/ФР ЗКП37» -> «/fr ЗКП37»."""
    m = re.match(r"^/([A-Za-zА-Яа-яЁё_]+)(.*)$", (text or "").strip(), re.S)
    if not m:
        return text
    alias = ALIASES.get(m.group(1).lower().replace("ё", "е"))
    return (alias + m.group(2)) if alias else text
