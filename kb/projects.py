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

import json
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


# ---------------------------------------------------------------- границы по дате

_CHAT_START_CACHE: dict[str, str] = {}


def _slug(value: str) -> str:
    """Название чата → сравнимый вид: «Проект-Альфа. Проект ERP» ≡ «Проект-Альфа_Проект_ERP»."""
    return re.sub(r"[^0-9a-zа-яё]+", "_", str(value or "").lower()).strip("_")


def chat_policy() -> dict:
    """Правило «личные чаты до старта проекта — прочее».

    Основной чат задан в профиле (`sources.telegram.chats[].role: main`), метка для
    ранней истории — `project.chat_history.other`. Явно проектные чаты (любой role)
    правилу не подчиняются: их история — это история проекта.
    """
    tg = project_config.source("telegram") or {}
    chats = tg.get("chats") or []
    main = next((str(c.get("title") or "") for c in chats
                 if str(c.get("role") or "").strip().lower() == "main"), "")
    project_chats = {_slug(c.get("title")) for c in chats if c.get("role")}
    conf = (project_config.get("project") or {}).get("chat_history") or {}
    return {
        "enabled": bool(conf.get("enabled", True)),
        "main": main,
        "other": str(conf.get("other") or "прочее"),
        "project_chats": project_chats,
        "start": chat_start_date(main) if main else "",
    }


def chat_start_date(title: str) -> str:
    """Дата первого сообщения основного чата — ISO-строка «YYYY-MM-DD» или пусто."""
    if not title:
        return ""
    key = _slug(title)
    if key in _CHAT_START_CACHE:
        return _CHAT_START_CACHE[key]
    raw = project_config.data_dir() / "raw" / "telegram"
    best = ""
    try:
        files = list(raw.glob("*.jsonl")) + list(raw.glob("dm/*.jsonl"))
    except OSError:
        files = []
    for path in files:
        if _slug(path.stem) != key:
            continue
        with path.open(encoding="utf-8") as fh:
            for line in fh:
                try:
                    row = json.loads(line)
                except (ValueError, TypeError):
                    continue
                date = str(row.get("date") or "")[:10]
                if date and (not best or date < best):
                    best = date
        break
    _CHAT_START_CACHE[key] = best
    return best


def chat_other_before_start(rec: dict) -> str:
    """Метка «прочее», если фрагмент личного чата старше начала проекта; иначе ''."""
    pol = chat_policy()
    if not (pol["enabled"] and pol["start"] and pol["main"]):
        return ""
    doc = _slug(rec.get("doc_id") or rec.get("doc_title") or "")
    if not doc or doc == _slug(pol["main"]) or doc in pol["project_chats"]:
        return ""
    date = str(rec.get("date_from") or rec.get("date") or "")[:10]
    if date and date < pol["start"]:
        return pol["other"]
    return ""


# ------------------------------------------------------- письма вне проекта

_ROSTER_CACHE: dict = {}


def mail_scope_conf() -> dict:
    """Настройки правила «письмо не по проекту — в прочее».

    `me` — адрес пользователя: если его нет ни в `to`, ни в `cc`, письмо считается
    чужим, если только отправитель не из команды проекта и не с домена заказчика.
    """
    conf = (project_config.get("project") or {}).get("mail_scope") or {}
    return {
        "enabled": bool(conf.get("enabled", True)),
        "other": str(conf.get("other") or "прочее"),
        "me": str(conf.get("me") or "").lower(),
    }


def customer_domains() -> set[str]:
    """Домены заказчиков из профиля (projects[].domains)."""
    out: set[str] = set()
    for p in projects():
        for d in p.get("domains") or []:
            if d:
                out.add(str(d).lower())
    return out


def roster_keys() -> set[str]:
    """Люди команды: авторы основного проектного чата (ключи `фамилия|и`)."""
    if "keys" in _ROSTER_CACHE:
        return _ROSTER_CACHE["keys"]
    from . import people as _people
    pol = chat_policy()
    keys: set[str] = set()
    if pol["main"]:
        raw = project_config.data_dir() / "raw" / "telegram"
        try:
            files = list(raw.glob("*.jsonl")) + list(raw.glob("dm/*.jsonl"))
        except OSError:
            files = []
        for path in files:
            if _slug(path.stem) != _slug(pol["main"]):
                continue
            with path.open(encoding="utf-8") as fh:
                for line in fh:
                    try:
                        row = json.loads(line)
                    except (ValueError, TypeError):
                        continue
                    key = _people.person_key(row.get("author") or "")
                    if key:
                        keys.add(key)
            break
    _ROSTER_CACHE["keys"] = keys
    return keys


def _domain(address: str) -> str:
    s = str(address or "").strip().lower()
    return s.split("@")[-1] if "@" in s else ""


def _people_ok(names, addresses) -> bool:
    """Есть ли среди участников человек команды или адрес с домена заказчика."""
    from . import people as _people
    domains = customer_domains()
    roster = roster_keys()
    for a in addresses:
        if _domain(a) in domains:
            return True
    for n in names:
        key = _people.person_key(n)
        if key and key in roster:
            return True
    return False


def mail_out_of_project(rec: dict, thread: bool = False) -> str:
    """Метка «прочее», если переписка не про этот проект; иначе ''.

    Правило простое и не спорит с автоматикой по содержанию: если отправитель не из
    команды и не с домена заказчика И адреса пользователя нет среди получателей —
    письмо (или цепочка) чужие, даже если в тексте мелькнуло «метка проекта».
    """
    conf = mail_scope_conf()
    if not conf["enabled"]:
        return ""
    me = conf["me"]
    if thread:
        parts = [str(x) for x in (rec.get("participants") or [])]
        if me and any(me in p.lower() for p in parts):
            return ""
        if _people_ok([p for p in parts if "@" not in p], [p for p in parts if "@" in p]):
            return ""
        return conf["other"]
    sender = str(rec.get("sender") or rec.get("from") or "")
    if _domain(sender) in customer_domains():
        return ""
    if _people_ok([str(rec.get("sender_name") or "")], [sender]):
        return ""
    rcpt = " ".join(str(x) for x in (rec.get("to") or []) + (rec.get("cc") or [])).lower()
    if me and me in rcpt:
        return ""
    return conf["other"]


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
    # Личная переписка тянется годами: до старта проекта те же люди обсуждали другие
    # проекты. Граница — первое сообщение основного проектного чата; всё, что раньше
    # в личных чатах, помечается «прочее» и по умолчанию (основной проект) в выдачу не идёт.
    if src == "chat":
        other = chat_other_before_start(rec)
        if other:
            return other
    # Чужая переписка: не от команды, не с домена заказчика и без пользователя
    # в получателях — это не проект, даже если в тексте есть метка проекта.
    if src in ("email", "email_thread"):
        other = mail_out_of_project(rec, thread=(src == "email_thread"))
        if other:
            return other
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
