# -*- coding: utf-8 -*-
"""Ингест почты по IMAP: универсальный вариант, если сервер не отдаёт EWS.

Подходит для Gmail (с app password), Яндекс.Почты, Mail.ru, Dovecot, Zimbra,
Exchange с включённым IMAP. Настройка — профиль проекта:

    sources:
      mail:
        protocol: imap
        imap_host: imap.company.ru
        imap_port: 993
        imap_ssl: true
        folders: [INBOX, 'Sent Items']   # как папки называются на сервере
        since: '2026-01-01'
        customer_domains: ['customer.ru']

Учётные данные (в .env): IMAP_USER, IMAP_PASSWORD (или те же EXCHANGE_USER/
EXCHANGE_PASSWORD, если ящик один и тот же).

Пишет те же файлы, что и EWS-коннектор: <data>/raw/mail/<folder>.jsonl —
поэтому остальной конвейер (make_episodes → build) не меняется.

Запуск:
    python -m kb.ingest_mail_imap --limit 5          # проба
    python -m kb.ingest_mail_imap --folders INBOX    # конкретные папки
    python -m kb.ingest_mail_imap                    # период из профиля

Статус: разбор писем (заголовки, кодировки, HTML→текст, цитаты, вложения) покрыт
локальными тестами; сетевая часть проверяется на вашем сервере первый раз —
начните с `--limit 5` и одного `--folders INBOX`.
"""
from __future__ import annotations

import argparse
import email
import email.policy
import email.utils
import imaplib
import json
import re
import sys
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path

from . import config, project_config
from .ingest_mail import (KB, cut_quotes, is_service, load_jsonl, strip_html,
                          write_jsonl, _record_key)


def _conf() -> dict:
    return project_config.source("mail")


def _secret(*names: str) -> str:
    for name in names:
        value = project_config.secret(name)
        if value:
            return value
    return ""


def credentials() -> tuple[str, str]:
    user = _secret("IMAP_USER", "EXCHANGE_USER", "EXCHANGE_EMAIL")
    password = _secret("IMAP_PASSWORD", "EXCHANGE_PASSWORD")
    if not user or not password:
        raise SystemExit("нет учётных данных IMAP: задайте IMAP_USER/IMAP_PASSWORD "
                         "(или EXCHANGE_USER/EXCHANGE_PASSWORD) в окружении или .env")
    return user, password


def payload_text(msg) -> str:
    """Текст письма: text/plain, иначе HTML без разметки."""
    plain, html = [], []
    if msg.is_multipart():
        for part in msg.walk():
            ctype = (part.get_content_type() or "").lower()
            if (part.get("Content-Disposition") or "").lower().startswith("attachment"):
                continue
            try:
                body = part.get_content()
            except Exception:
                continue
            if not isinstance(body, str):
                continue
            (plain if ctype == "text/plain" else html if ctype == "text/html" else []).append(body)
    else:
        try:
            body = msg.get_content()
            (plain if (msg.get_content_type() or "").lower() == "text/plain"
             else html).append(body if isinstance(body, str) else "")
        except Exception:
            pass
    text = "\n".join(plain).strip()
    if not text:
        text = strip_html("\n".join(html))
    return text


def parse_message(raw: bytes, folder: str) -> dict:
    """Байты письма → запись для базы (тот же формат, что у EWS-коннектора)."""
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    sender = str(msg.get("From") or "")
    addr = ""
    if "<" in sender and ">" in sender:
        addr = sender.split("<", 1)[1].split(">", 1)[0].strip()
    else:
        addr = sender.strip()
    sender_name = sender.split("<", 1)[0].strip().strip('"') or None
    subject = str(msg.get("Subject") or "").strip()
    date_raw = str(msg.get("Date") or "")
    try:
        date = parsedate_to_datetime(date_raw).isoformat()
    except Exception:
        date = None
    body = cut_quotes(payload_text(msg), subject, own=(_secret("IMAP_USER", "EXCHANGE_EMAIL"),))
    atts = []
    for part in msg.walk():
        name = part.get_filename()
        if not name:
            continue
        payload = part.get_payload(decode=True) or b""
        atts.append({"name": name, "size": len(payload),
                     "content_type": part.get_content_type()})
    to = [a for _, a in email.utils.getaddresses([str(msg.get("To") or "")]) if a]
    cc = [a for _, a in email.utils.getaddresses([str(msg.get("Cc") or "")]) if a]
    return {
        "folder": folder,
        "message_id": (str(msg.get("Message-ID") or "").strip('<> ') or None),
        "subject": subject,
        "sender": addr or None,
        "sender_name": sender_name,
        "to": to,
        "cc": cc,
        "date": date,
        "text": body,
        "attachments": atts,
        "conversation_id": None,
    }


def since_date() -> str:
    raw = str(_conf().get("since") or "").strip()
    if not raw:
        return ""
    try:
        return datetime.fromisoformat(raw).strftime("%d-%b-%Y")   # формат IMAP
    except ValueError:
        return ""


def folder_name(folders: list[str], wanted: str) -> str:
    """Имя папки с учётом списка на сервере (\u0026-кодировка UTF-7 не разбирается)."""
    low = wanted.strip().lower()
    for name in folders:
        if name.strip().lower() == low:
            return name
    return wanted


def main(argv=None) -> int:
    conf = _conf()
    ap = argparse.ArgumentParser(prog="ingest_mail_imap",
                                 description="Почта по IMAP → raw/mail/<folder>.jsonl")
    ap.add_argument("--limit", type=int, default=0, help="писем на папку (0 — все)")
    ap.add_argument("--since", default="", help="ГГГГ-ММ-ДД (по умолчанию из профиля)")
    ap.add_argument("--folders", default="", help="переопределить папки через запятую")
    ap.add_argument("--out-dir", default=str(KB))
    ap.add_argument("--list", action="store_true", help="только показать папки на сервере")
    args = ap.parse_args(argv)

    host = str(conf.get("imap_host") or "")
    if not host:
        raise SystemExit("в профиле не задан sources.mail.imap_host")
    port = int(conf.get("imap_port") or 993)
    use_ssl = bool(conf.get("imap_ssl", True))
    user, password = credentials()

    client = (imaplib.IMAP4_SSL(host, port) if use_ssl else imaplib.IMAP4(host, port))
    try:
        client.login(user, password)
    except imaplib.IMAP4.error as e:
        raise SystemExit(f"IMAP вход не удался: {e}")

    typ, data = client.list()
    server_folders = []
    for item in data or []:
        line = item.decode("utf-8", "replace") if isinstance(item, bytes) else str(item)
        m = re.search(r'"([^"]*)"\s*$', line) or re.search(r'(\S+)\s*$', line)
        if m:
            server_folders.append(m.group(1))
    if args.list:
        print("папки на сервере:")
        for name in server_folders:
            print("  " + name)
        client.logout()
        return 0

    wanted = [f.strip() for f in (args.folders.split(",") if args.folders
                                  else (_conf().get("folders") or ["INBOX"])) if f.strip()]
    since = (datetime.fromisoformat(args.since).strftime("%d-%b-%Y") if args.since
             else since_date())
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    total = 0
    for name in wanted:
        real = folder_name(server_folders, name)
        typ, _ = client.select(f'"{real}"', readonly=True)
        if typ != "OK":
            print(f"  папка недоступна: {real}", file=sys.stderr)
            continue
        criteria = f'(SINCE {since})' if since else "ALL"
        typ, ids = client.search(None, criteria)
        uid_list = (ids[0].split() if ids and ids[0] else [])
        if args.limit:
            uid_list = uid_list[-args.limit:]        # последние — самые новые
        path = out_dir / f"{name.lower().replace(' ', '_')}.jsonl"
        existing = load_jsonl(path)
        before = len(existing)
        fetched = skipped = 0
        for uid in uid_list:
            typ, parts = client.fetch(uid, "(RFC822)")
            if typ != "OK" or not parts:
                continue
            raw = next((p[1] for p in parts if isinstance(p, tuple)), None)
            if not raw:
                continue
            rec = parse_message(raw, name)
            if is_service(rec.get("sender") or "", rec.get("subject") or "", rec.get("text") or ""):
                skipped += 1
                continue
            existing[_record_key(rec)] = rec
            fetched += 1
        write_jsonl(path, existing)
        print(f"{name} ({real}): получено {fetched}, служебных {skipped}, "
              f"добавлено {len(existing) - before}, всего {len(existing)} -> {path}")
        total += fetched
    client.logout()
    print(f"итого писем: {total}")
    return 0 if total or not wanted else 1


if __name__ == "__main__":
    raise SystemExit(main())
