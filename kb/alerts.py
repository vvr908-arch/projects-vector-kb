"""Оповещения о проблемах ночного прогона — в Telegram, через бота базы знаний.

Зачем отдельный модуль: 03–06.12 прогон падал на шаге 1.6, и об этом узнали через
четыре дня. Диагностика при этом писалась (лог прогона, `health_report.json`,
`night_state.json`) — не хватало не проверки, а доставки: лог читает тот, кто уже
подозревает проблему.

Кому: `alerts.chat_ids` в `project.yaml`; если список пуст — `users` из
`kb/bot_allow.json` (тот же список, что даёт права на бота). Как: `kb.bot.api`
(свой токен из `kb/bot.env`, маршрут «BOT_PROXY → напрямую → Tor»).

Правило: оповещение НИКОГДА не валит прогон и не задерживает его надолго — любая
ошибка отправки уходит в `kb/data/alerts.log`, а сам шаг продолжается.
"""
from __future__ import annotations

import json
from datetime import datetime

from . import bot, config, project_config

MAX_LEN = 3500          # лимит Telegram — 4096; режем по строкам с запасом


def _log(text: str) -> None:
    try:
        path = config.KB_DIR / "alerts.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {text}\n")
    except OSError:
        pass


def enabled() -> bool:
    """Оповещения включены? `alerts.telegram: false` в профиле гасит их целиком."""
    import os
    if (os.environ.get("KB_ALERTS") or "").strip().lower() in ("0", "off", "false"):
        return False
    conf = project_config.get("alerts") or {}
    return bool(conf.get("telegram", True))


def recipients() -> list[int]:
    """Кому слать: профиль → список пользователей бота."""
    conf = project_config.get("alerts") or {}
    ids = [int(x) for x in (conf.get("chat_ids") or []) if str(x).strip().lstrip("-").isdigit()]
    if ids:
        return ids
    try:
        return [int(x) for x in (bot.allowlist().get("users") or [])]
    except (ValueError, TypeError, OSError):
        return []


def _split(text: str) -> list[str]:
    parts, buf = [], ""
    for line in text.splitlines():
        while len(line) > MAX_LEN:
            parts.append(line[:MAX_LEN])
            line = line[MAX_LEN:]
        if len(buf) + len(line) + 1 > MAX_LEN:
            parts.append(buf)
            buf = ""
        buf = f"{buf}\n{line}" if buf else line
    if buf:
        parts.append(buf)
    return parts or [""]


def send(text: str, kind: str = "alert") -> bool:
    """Отправить оповещение. True — хотя бы одному получателю ушло."""
    if not enabled():
        _log(f"выключены ({kind}): {text.splitlines()[0][:200]}")
        return False
    chats = recipients()
    if not chats:
        _log(f"нет получателей ({kind}): {text.splitlines()[0][:200]}")
        return False
    try:
        tok = bot.token()
    except SystemExit as e:                      # нет bot.env — оповещать нечем
        _log(f"нет токена бота ({kind}): {e}")
        return False
    ok = False
    for chat in chats:
        for part in _split(text):
            try:
                bot.send(tok, chat, part)
                ok = True
            except Exception as e:               # noqa: BLE001 — канал не должен валить прогон
                _log(f"{type(e).__name__}: {e} (chat {chat}, {kind})")
    # полный текст в журнал: потом видно, что именно ушло человеку (а не только «отправлено»)
    body = " | ".join(text.strip().splitlines())[:1500]
    _log(("отправлено" if ok else "не отправлено") + f" [{kind}] chat={chats}: {body}")
    return ok


def note(text: str) -> None:
    """Строка в журнал оповещений без отправки — для утреннего сторожа."""
    _log("заметка: " + text)


def health_fails(limit: int = 6) -> list[str]:
    """Строки FAIL из последнего отчёта `kb.health` — для текста оповещения."""
    path = config.KB_DIR / "health_report.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    out = []
    for row in data.get("results") or []:
        if str(row.get("level")) == "FAIL":
            name = str(row.get("check") or "")
            detail = str(row.get("detail") or "")
            out.append((f"{name}: {detail}" if name else detail)[:220])
    return out[:limit]
