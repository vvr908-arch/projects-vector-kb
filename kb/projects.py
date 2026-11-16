# -*- coding: utf-8 -*-
"""Метка проекта для любого материала базы знаний: «Проект А», «Проект Б», «другое»…

Зачем: база может расти не одним проектом. Индексировать всё — правильно, но выдача
по умолчанию должна быть про основной проект, а чужие материалы — по явному срезу.
Метка ставится КАЖДОМУ фрагменту (письмо, чат, встреча, документ, Confluence, Excel).

Правило по приоритету (первое совпадение):
  1. явные маркеры в атрибутивных метаданных — домены участников, пути/имена файлов,
     пространство Confluence, название чата, ключевые слова темы/названия;
  2. коды из справочника проекта (для документов, доработок, писем без домена заказчика);
  3. `source_defaults` из профиля — принадлежность источника целиком (встречи и т. п.);
  4. для писем — `email_fallback` («другое»), для остальных — `default`.

Реестр проектов берётся из профиля (`project.yaml`, секция `project`) — новый проект
добавляется строкой в YAML, без правки кода. Если профиля нет, все материалы получают
метку `default` («не определено») и фильтрация по проекту просто не срабатывает.
"""
from __future__ import annotations

import re

from . import metadata, project_config

_EMPTY_REGISTRY = {
    "default": "не определено",
    "email_fallback": "другое",
    "source_defaults": {},
    "projects": [],
}


def registry() -> dict:
    """Реестр проектов из профиля (с подстановкой умолчаний)."""
    conf = project_config.get("project") or {}
    reg = dict(_EMPTY_REGISTRY)
    reg.update({k: conf.get(k, reg[k]) for k in ("default", "email_fallback", "source_defaults")})
    if conf.get("projects"):
        reg["projects"] = conf["projects"]
    return reg


def pathlib_registry():
    """Путь к профилю проекта (совместимость с прежним API)."""
    return project_config.config_path()


def projects() -> list[dict]:
    return registry().get("projects") or []


def keys() -> list[str]:
    return [p["key"] for p in projects()]


def _attr_text(rec: dict) -> str:
    """Атрибутивные метаданные (БЕЗ тела текста): домены, названия, пути, участники."""
    parts: list[str] = []
    for key in ("file", "doc_id", "doc_title", "subject", "origin", "space", "chat",
                "source_file", "sheet", "topic", "doc", "chtz", "record_url", "url"):
        val = rec.get(key)
        if val:
            parts.append(str(val))
    for key in ("to", "cc", "participants", "sender", "author"):
        val = rec.get(key)
        if isinstance(val, (list, tuple)):
            parts += [str(x) for x in val if x]
        elif val:
            parts.append(str(val))
    return " ".join(parts)


def _matches(profile: dict, attr: str, attr_low: str, text: str) -> bool:
    for domain in profile.get("domains") or []:
        if domain.lower() in attr_low:
            return True
    for path in profile.get("paths") or []:
        if path.lower() in attr_low:
            return True
    for space in profile.get("spaces") or []:
        if space.lower() in attr_low:
            return True
    for chat in profile.get("chats") or []:
        if chat.lower() in attr_low:
            return True
    for kw in profile.get("keywords") or []:
        try:
            if re.search(kw, attr or "", re.I):
                return True
        except re.error:
            if str(kw).lower() in attr_low:
                return True
    if profile.get("use_fr_refs") and text:
        known = metadata.refs().get("fr") or {}
        if any(c in known for c in metadata.codes_in_text(text)):
            return True
    return False


def project_for(rec: dict, source: str | None = None) -> str:
    """Метка проекта для фрагмента/эпизода/письма."""
    reg = registry()
    src = (source or rec.get("source") or "").lower()
    attr = _attr_text(rec)
    attr_low = attr.lower()
    text = (rec.get("subject") or "") + "\n" + (rec.get("text") or "")

    for profile in projects():
        if _matches(profile, attr, attr_low, text):
            return profile["key"]

    defaults = reg.get("source_defaults") or {}
    if src in defaults:
        return defaults[src]

    if src == "email":
        return reg.get("email_fallback") or "другое"
    return reg.get("default") or "не определено"
