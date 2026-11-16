"""Ингест Telegram через MTProto (Pyrogram): проектные чаты, состав команды, личные переписки.

Список чатов — в профиле проекта (`project.yaml`, `sources.telegram.chats`):
`include: false` исключает чат, `roster_source: true` задаёт чат, по которому
определяется состав команды. Учётные данные — TG_API_ID/TG_API_HASH (или внешний
модуль `tg_api_auth`, см. kb/tg_client.py).

Пишет JSONL в <data>/raw/telegram/<slug>.jsonl (append, идемпотентно по message_id),
курсоры — <data>/tg_cursor.json, состав команды — <data>/roster.json.

Медиа не скачиваются: сохраняются тип, имя файла и ссылка на сообщение.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from pathlib import Path

from pyrogram.errors import FloodWait

from . import config, project_config
from .tg_client import make_client

KB = config.KB_DIR
RAW = KB / "raw" / "telegram"
CURSOR = KB / "tg_cursor.json"
ROSTER = KB / "roster.json"

MEDIA_ATTRS = ("photo", "video", "voice", "audio", "document", "sticker", "animation",
               "video_note", "poll", "contact", "location", "web_page")


def slug(name: str) -> str:
    s = re.sub(r"[^\w\-]+", "_", name, flags=re.UNICODE).strip("_")
    return s[:80] or "chat"


def load_cursor() -> dict:
    return json.loads(CURSOR.read_text(encoding="utf-8")) if CURSOR.exists() else {}


def save_cursor(c: dict) -> None:
    KB.mkdir(parents=True, exist_ok=True)
    CURSOR.write_text(json.dumps(c, ensure_ascii=False, indent=1), encoding="utf-8")


def media_of(msg) -> tuple[str | None, str | None]:
    for attr in MEDIA_ATTRS:
        val = getattr(msg, attr, None)
        if not val:
            continue
        if isinstance(val, str):
            return attr, val
        name = getattr(val, "file_name", None)
        return attr, str(name) if name else None
    return None, None


def permalink(chat, msg) -> str | None:
    """Ссылка на сообщение. t.me/c работает только для супергрупп и каналов."""
    if str(getattr(chat, "type", "")).endswith("SUPERGROUP"):
        cid = str(chat.id).removeprefix("-100")
        return f"https://t.me/c/{cid}/{msg.id}"
    username = getattr(chat, "username", None)
    if username:
        return f"https://t.me/{username}/{msg.id}"
    return None


async def collect_chat(app, chat, limit: int, min_id: int, out_path: Path) -> int:
    """Собирает историю чата в JSONL. Возвращает число новых сообщений.

    Инкремент обеспечивает курсор min_id (ID последнего собранного сообщения в чате).
    """
    written = 0
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("a", encoding="utf-8") as f:
        try:
            async for msg in app.get_chat_history(chat.id, limit=limit or 0, offset_id=0):
                if msg.id <= min_id:
                    continue
                author = getattr(msg, "from_user", None)
                media, media_name = media_of(msg)
                rec = {
                    "chat_id": chat.id,
                    "chat_title": getattr(chat, "title", None) or getattr(chat, "first_name", ""),
                    "chat_type": str(getattr(chat, "type", "")),
                    "message_id": msg.id,
                    "date": msg.date.isoformat() if msg.date else None,
                    "author_id": getattr(author, "id", None),
                    "author": (" ".join(filter(None, [getattr(author, "first_name", None),
                                                      getattr(author, "last_name", None)]))
                               if author else None),
                    "username": getattr(author, "username", None),
                    "thread_id": getattr(msg, "message_thread_id", None),
                    "reply_to": getattr(getattr(msg, "reply_to_message", None), "id", None),
                    "forward_from": getattr(getattr(msg, "forward_from", None), "id", None),
                    "text": msg.text or msg.caption or "",
                    "media": media,
                    "media_name": media_name,
                    "link": permalink(chat, msg),
                }
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                written += 1
                if written % 200 == 0:
                    f.flush()
                    print(f"    {written} сообщений...", flush=True)
        except FloodWait as e:
            print(f"    FLOOD_WAIT {e.value}s — пауза", flush=True)
            await asyncio.sleep(e.value)
    return written


async def run(args) -> int:
    conf = project_config.source("telegram")
    wanted = [c for c in (conf.get("chats") or []) if c.get("include", True)]
    if not wanted:
        print("в профиле нет sources.telegram.chats (или все исключены) — нечего собирать",
              file=sys.stderr)
        return 2
    titles = {c["title"]: c for c in wanted}
    if args.chats:
        only = {t.strip().lower() for t in args.chats.split("|")}
        titles = {t: c for t, c in titles.items() if t.lower() in only}

    cursor = load_cursor()
    RAW.mkdir(parents=True, exist_ok=True)
    app = make_client()
    await app.start()
    me = await app.get_me()
    print(f"подключено как {me.first_name} (id={me.id})", flush=True)

    found: dict[str, object] = {}
    async for dialog in app.get_dialogs(limit=500):
        title = getattr(dialog.chat, "title", None) or getattr(dialog.chat, "first_name", "")
        for t in titles:
            if title and title.strip().lower() == t.strip().lower():
                found[t] = dialog.chat

    print(f"найдено чатов: {len(found)} из {len(titles)}")
    for t in titles:
        print(f"  {'OK ' if t in found else 'НЕТ'} {t}")

    main_title = next((c["title"] for c in wanted if c.get("roster_source")), None)
    roster: dict[str, dict] = {}
    if ROSTER.exists():
        roster = json.loads(ROSTER.read_text(encoding="utf-8"))

    for title, chat in found.items():
        out = RAW / f"{slug(title)}.jsonl"
        min_id = int(cursor.get(str(chat.id), 0))
        print(f"чат «{title}»: с message_id > {min_id}, limit={args.limit or 'все'}", flush=True)
        n = await collect_chat(app, chat, args.limit, min_id, out)
        cursor[str(chat.id)] = max(cursor.get(str(chat.id), 0), max_msg_id(out))
        print(f"  записано {n} новых сообщений -> {out.name}", flush=True)

        if title == main_title:
            roster = build_roster(out)
            ROSTER.write_text(json.dumps(roster, ensure_ascii=False, indent=1), encoding="utf-8")
            print(f"  команда по основному чату: {len(roster)} человек", flush=True)

    if args.dm and roster:
        ids = {int(k) for k in roster}
        dm_dir = RAW / "dm"
        dm_dir.mkdir(parents=True, exist_ok=True)
        print(f"личные переписки: ищу диалоги с {len(ids)} участниками команды", flush=True)
        async for dialog in app.get_dialogs(limit=1000):
            user = getattr(dialog, "chat", None)
            if str(getattr(dialog.chat, "type", "")).split(".")[-1] != "PRIVATE":
                continue
            if getattr(user, "id", None) not in ids:
                continue
            name = " ".join(filter(None, [user.first_name, user.last_name])) or str(user.id)
            out = dm_dir / f"{slug(name)}_{user.id}.jsonl"
            min_id = int(cursor.get(str(user.id), 0))
            n = await collect_chat(app, dialog.chat, args.limit, min_id, out)
            if n:
                cursor[str(user.id)] = max_msg_id(out)
                print(f"  личка «{name}»: +{n}", flush=True)

    save_cursor(cursor)
    await app.stop()
    print("готово")
    return 0


def max_msg_id(path: Path) -> int:
    if not path.exists():
        return 0
    last = 0
    with path.open(encoding="utf-8") as f:
        for line in f:
            try:
                last = max(last, int(json.loads(line).get("message_id") or 0))
            except json.JSONDecodeError:
                continue
    return last


def build_roster(path: Path) -> dict:
    """Все авторы основного чата за всю историю: id -> {name, username, messages}."""
    roster: dict[str, dict] = {}
    with path.open(encoding="utf-8") as f:
        for line in f:
            try:
                m = json.loads(line)
            except json.JSONDecodeError:
                continue
            uid, name = m.get("author_id"), m.get("author")
            if not uid or not name:
                continue
            rec = roster.setdefault(str(uid), {"name": name, "username": m.get("username"),
                                               "messages": 0})
            rec["messages"] += 1
    return roster


def main() -> int:
    dm_conf = project_config.source("telegram").get("dm") or {}
    ap = argparse.ArgumentParser(prog="ingest_telegram")
    ap.add_argument("--limit", type=int, default=0, help="0 — вся история")
    ap.add_argument("--chats", help="через | — только эти названия")
    default_dm = bool(dm_conf.get("enabled", True))
    ap.add_argument("--dm", action="store_true", default=default_dm,
                    help="личные переписки участников команды (по умолчанию из профиля)")
    ap.add_argument("--no-dm", dest="dm", action="store_false")
    args = ap.parse_args()
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
