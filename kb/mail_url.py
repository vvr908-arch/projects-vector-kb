# -*- coding: utf-8 -*-
"""Ссылки на письма Exchange (OWA).

Прямая ссылка возможна по EWS ItemId (`entry_id`, поле `m.id` в exchangelib):
    <owa_base>/?ItemID=<id>&exvsurl=1
База OWA задаётся профилем: `sources.mail.owa_base`. Если она не задана, ссылок
на письма не формируем (в базу попадает запись без url).
Если `entry_id` в записи нет (письма, загруженные до появления поля), даём ссылку
на поиск OWA по теме — она приводит к переписке, хотя и не к самому письму.
"""
from __future__ import annotations

from urllib.parse import quote

def _owa_base() -> str:
    """База OWA для ссылок на письма: sources.mail.owa_base профиля."""
    from . import project_config
    return str(project_config.source("mail").get("owa_base") or "").rstrip("/")


OWA_BASE = _owa_base()


def message_url(rec: dict) -> str | None:
    if not OWA_BASE:                 # web-доступ к почте не настроен — ссылок не даём
        return None
    entry_id = (rec.get("entry_id") or "").strip()
    if entry_id:
        return f"{OWA_BASE}/?ItemID={quote(entry_id, safe='')}&exvsurl=1"
    subject = (rec.get("subject") or "").strip()
    if not subject:
        return None
    query = subject.replace('"', " ").strip()
    if len(query) < 4:
        return None
    return f"{OWA_BASE}/?path=/mail/search&q={quote(chr(34) + query + chr(34))}"
