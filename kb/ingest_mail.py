"""Ингест почты Exchange (EWS через exchangelib).

Настройка — профиль проекта (`project.yaml`, секция `sources.mail`):
домены заказчика/внутренние, папки, дата начала, маркеры проекта, путь к creds.

Запускать ИНТЕРПРЕТАТОРОМ, где установлен exchangelib (см. `runtime.mail_python`
в профиле либо свой venv):
  PYTHONPATH= <python> <KB_HOME>/kb/ingest_mail.py --limit 20

Пишет JSONL в <data>/raw/mail/<folder>.jsonl. Цитаты предыдущих писем вырезаются,
вложения сохраняются только метаданными (имя, размер).
Учётные данные — DPAPI-файл creds.dat (Windows) либо переменные EXCHANGE_USER /
EXCHANGE_PASSWORD / EXCHANGE_SERVER / EXCHANGE_EMAIL.
"""
from __future__ import annotations

import argparse
import html as html_lib
import json
import os
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

_HOME = Path(__file__).resolve().parents[1]
if str(_HOME) not in sys.path:
    sys.path.insert(0, str(_HOME))

from kb import config, project_config  # noqa: E402

_MAIL_CONF = project_config.source("mail")

KB = Path(_MAIL_CONF.get("raw_dir") or (config.RAW_DIR / "mail"))


def _expand(value: str) -> Path:
    return Path(str(value or "").replace("%LOCALAPPDATA%", os.environ.get("LOCALAPPDATA", ""))
                .replace("%USERPROFILE%", os.environ.get("USERPROFILE", ""))).expanduser()


CREDS = _expand(_MAIL_CONF.get("creds_file") or "~/.kb/exchange_creds.dat")
QUOTE_MARKERS = [
    r"-----Original Message-----", r"От:\s", r"From:\s", r"_{10,}",
    r"Письмо от\s", r">>\s",
]
SERVICE_SENDERS = tuple(_MAIL_CONF.get("service_senders") or
                        ("noreply", "no-reply", "do-not-reply", "notification", "mailer-daemon"))
SERVICE_SUBJECTS = tuple(_MAIL_CONF.get("service_subjects") or
                         ("undelivered", "delivery status"))
PROJECT_MARKERS = tuple(_MAIL_CONF.get("project_markers") or ())
CUSTOMER_DOMAINS = tuple(_MAIL_CONF.get("customer_domains") or ())
FOLDERS = list(_MAIL_CONF.get("folders") or ["INBOX", "SENT"])


def is_service(sender: str, subject: str, text: str) -> bool:
    """Служебные рассылки не проект: пропускаем, если нет проектных маркеров."""
    s = (sender or "").lower()
    subj = (subject or "").lower()
    by_sender = any(p in s for p in SERVICE_SENDERS)
    by_subject = any(p in subj for p in SERVICE_SUBJECTS)
    if not (by_sender or by_subject):
        return False
    body = (text or "").lower()
    return not any(m in body or m in subj for m in PROJECT_MARKERS)


def unpack_creds() -> dict:
    """Учётные данные Exchange: окружение → DPAPI-файл creds.dat → .env проекта."""
    env_keys = ("EXCHANGE_USER", "EXCHANGE_PASSWORD", "EXCHANGE_SERVER", "EXCHANGE_EMAIL")
    out = {key: project_config.secret(key) for key in env_keys}
    out = {k: v for k, v in out.items() if v}
    if len(out) == len(env_keys):
        return out
    if CREDS.exists():
        raw = json.loads(CREDS.read_text(encoding="utf-8-sig"))
        try:
            import win32crypt
        except ImportError:
            win32crypt = None
        for k, v in raw.items():
            if win32crypt and isinstance(v, str) and v.startswith("01000000d08c9ddf"):
                _, pt = win32crypt.CryptUnprotectData(bytes.fromhex(v))
                out[k] = pt.decode("utf-16-le", "replace").rstrip("\x00")
            else:
                out.setdefault(k, v)
    missing = [k for k in env_keys if k not in out]
    if missing:
        raise SystemExit(f"нет учётных данных Exchange: {', '.join(missing)} "
                         f"(задайте в окружении/.env либо в {CREDS})")
    return out


def _folder_of(acct, name: str):
    """Папка по имени: INBOX/SENT — стандартные, остальные ищутся по дереву ящика."""
    key = name.strip().upper()
    if key == "INBOX":
        return acct.inbox
    if key == "SENT":
        return acct.sent
    if key in ("DRAFT", "DRAFTS"):
        return acct.drafts
    if key in ("TRASH", "DELETED"):
        return acct.trash
    for folder in acct.root.walk():
        if (folder.name or "").strip().lower() == name.strip().lower():
            return folder
    raise SystemExit(f"папка Exchange не найдена: {name}")


def strip_html(s: str) -> str:
    s = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", s or "", flags=re.S | re.I)
    s = re.sub(r"<br\s*/?>|</p>|</div>", "\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    s = (s.replace("&nbsp;", " ").replace("&amp;", "&")
         .replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"'))
    s = html_lib.unescape(s)          # &mdash;, &laquo;, числовые сущности и т. п.
    return re.sub(r"[ \t]{2,}", " ", s).strip()


FORWARD_MARKERS = (r"-{2,}\s*Пересылаемое сообщение", r"-{2,}\s*Forwarded message",
                   r"-{2,}\s*Original Message", r"Начало пересылаемого сообщения")


def is_forward(subject: str, text: str) -> bool:
    """Пересылка: внутри чужое содержательное письмо — его резать нельзя."""
    subj = (subject or "").strip().lower()
    if subj.startswith(("fwd", "fw", "перес", "пересыл")):
        return True
    return any(re.search(m, text or "", flags=re.I) for m in FORWARD_MARKERS)


def cut_quotes(text: str, subject: str = "", own: tuple[str, ...] = ()) -> str:
    # пересылка: пересылаемая переписка — содержание, если нас не было в копии исходного
    if is_forward(subject, text):
        if own and any(a.lower() in (text or "")[:2500].lower() for a in own if a):
            m = re.search(r"-{2,}\s*(?:Пересылаемое сообщение|Forwarded message|Original Message)",
                          text or "", flags=re.I)
            if m:
                return (text or "")[:m.start()].strip()
        return (text or "").strip()
    cut = len(text)
    for marker in QUOTE_MARKERS:
        m = re.search(marker, text, flags=re.I)
        if m and m.start() > 200:
            cut = min(cut, m.start())
    return text[:cut].strip()


def _record_key(rec: dict) -> str:
    """Стабильный ключ письма: message_id, иначе папка+дата+тема."""
    mid = rec.get("message_id")
    if mid:
        return str(mid)
    return "|".join(str(rec.get(k) or "") for k in ("folder", "date", "subject"))


def load_jsonl(path: Path) -> dict[str, dict]:
    """Ранее загруженные письма: нужны, чтобы --since ДОКАЧИВАЛ, а не затирал историю."""
    out: dict[str, dict] = {}
    if not path.exists():
        return out
    with path.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            out[_record_key(rec)] = rec
    return out


def write_jsonl(path: Path, records: dict[str, dict]) -> None:
    """Атомарная запись: сначала .tmp, затем замена — обрыв не оставит полуфайл.

    Файл не перезаписывается, если содержимое не изменилось: mtime выгрузки — признак
    свежести для `kb.health` и сигнал пересборки эпизодов, и лишнее касание ночью
    запускает пересборку по изменению, которого не было.
    """
    text = "".join(json.dumps(rec, ensure_ascii=False) + "\n" for rec in records.values())
    config.write_if_changed(path, text)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="ingest_mail")
    ap.add_argument("--limit", type=int, default=0, help="писем на папку, 0 — все")
    ap.add_argument("--since", default=str(_MAIL_CONF.get("since") or ""),
                    help="начало периода YYYY-MM-DD (по умолчанию из профиля)")
    ap.add_argument("--out-dir", default=str(KB))
    ap.add_argument("--folders", default="", help="переопределить папки через запятую")
    args = ap.parse_args(argv)

    from exchangelib import (Account, Configuration, Credentials, DELEGATE, EWSTimeZone,
                             FaultTolerance, NTLM)

    c = unpack_creds()
    creds = Credentials(username=c["EXCHANGE_USER"], password=c["EXCHANGE_PASSWORD"])
    cfg = Configuration(server=c["EXCHANGE_SERVER"], credentials=creds, auth_type=NTLM,
                        retry_policy=FaultTolerance(max_wait=10))
    acct = Account(primary_smtp_address=c["EXCHANGE_EMAIL"], config=cfg,
                   autodiscover=False, access_type=DELEGATE)

    from zoneinfo import ZoneInfo

    tz = ZoneInfo(str(_MAIL_CONF.get("timezone") or "Europe/Moscow"))
    since = datetime.fromisoformat(args.since).replace(tzinfo=tz) if args.since else None
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    names = [f.strip() for f in (args.folders.split(",") if args.folders else FOLDERS)
             if f.strip()]
    folders = {name: _folder_of(acct, name) for name in names}
    total = 0
    for name, folder in folders.items():
        date_field = "datetime_sent" if name.upper() == "SENT" else "datetime_received"
        kw = {f"{date_field}__gte": since} if since else {}
        qs = folder.filter(**kw).order_by(date_field)
        if args.limit:
            qs = qs[: args.limit]
        path = out_dir / f"{name.lower()}.jsonl"
        existing = load_jsonl(path)          # ← история за прошлые периоды сохраняется
        before = len(existing)
        n = 0
        if True:
            for m in qs:
                body = cut_quotes(strip_html(m.body or m.text_body or ""), m.subject or "",
                                  own=(c.get("EXCHANGE_EMAIL") or "",))
                sender = m.sender.email_address if m.sender else None
                if is_service(sender or "", m.subject or "", body):
                    continue
                atts = []
                for a in (m.attachments or []):
                    atts.append({"name": getattr(a, "name", None),
                                 "size": getattr(a, "size", None),
                                 "content_type": getattr(a, "content_type", None)})
                rec = {
                    "folder": name,
                    "message_id": m.message_id,
                    "entry_id": (m.id or None),          # EWS ItemId — для прямой ссылки в OWA
                    "subject": m.subject,
                    "sender": (m.sender.email_address if m.sender else None),
                    "sender_name": (m.sender.name if m.sender else None),
                    "to": [r.email_address for r in (m.to_recipients or [])],
                    "cc": [r.email_address for r in (m.cc_recipients or [])],
                    "date": (m.datetime_received or m.datetime_sent).isoformat()
                    if (m.datetime_received or m.datetime_sent) else None,
                    "text": body,
                    "attachments": atts,
                    "conversation_id": (str(m.conversation_id) if getattr(m, "conversation_id", None)
                                        else None),
                }
                existing[_record_key(rec)] = rec
                n += 1
                if n % 50 == 0:
                    write_jsonl(path, existing)      # прогресс не теряется при обрыве
                    print(f"  {name}: {n}...", flush=True)
        write_jsonl(path, existing)
        added = len(existing) - before
        print(f"{name}: получено {n}, добавлено {added}, всего в файле {len(existing)} -> {path}")
        total += n
    print(f"итого писем: {total}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
