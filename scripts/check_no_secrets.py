# -*- coding: utf-8 -*-
"""Проверка каталога перед публикацией в git: нет ли секретов и личных данных.

    python scripts/check_no_secrets.py
    python scripts/check_no_secrets.py --extra "наш-сервер.ru" --extra "ИмяЗаказчика"

Смысл: база знаний работает с реальной перепиской и внутренними системами. В
репозиторий должны попадать только код, шаблоны и документация — без ключей,
без личного профиля (`project.yaml`), без выгрузок (`kb/data/`) и без названий
реальных проектов/хостов в примерах.

Код выхода 1 — что-то найдено, публиковать нельзя.
"""
from __future__ import annotations

import argparse
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
SKIP_DIRS = {".git", "__pycache__", ".venv", "venv", "data", "models", "node_modules"}
SKIP_FILES = {".env.example"}          # шаблон секретов: пустые значения — норма

PATTERNS = [
    (r"sk-[A-Za-z0-9]{16,}", "ключ API"),
    (r"\b\d{8,10}:[A-Za-z0-9_-]{30,}\b", "токен Telegram-бота"),
    (r"(?i)api_hash\s*[=:]\s*[0-9a-f]{20,}", "api_hash Telegram"),
    # значение пароля — литерал в кавычках или голое слово; `proxy["password"] = parsed.password`
    # и `password: str = ""` — это код, а не секрет, поэтому такие формы исключены
    # значение — литерал в той же строке: без скобок/точек/кавычек (это отсекает код вида
    # `proxy["password"] = parsed.password` и `password=c["EXCHANGE_PASSWORD"]`),
    # без переноса строки (иначе `password:` подхватывает следующую строку кода)
    (r"(?i)\b(?:password|passwd|pwd)\b[ \t]*[=:][ \t]*['\"]?(?!<|\$|_|credentials)[^\s'\"\[\](){}.]{6,}",
     "пароль в открытом виде"),
    (r"(?i)(?:token|secret|api_key)\s*[=:]\s*['\"]?[A-Za-z0-9_\-]{20,}", "токен в открытом виде"),
    (r"BEGIN [A-Z ]*PRIVATE KEY", "приватный ключ"),
    (r"(?i)ghp_[A-Za-z0-9]{20,}|glpat-[A-Za-z0-9_-]{20,}", "токен git-хостинга"),
]

FORBIDDEN_FILES = {"project.yaml", ".env", "bot.env", "bot_allow.json"}
FORBIDDEN_SUFFIXES = {".pyc", ".sqlite", ".sqlite3", ".npy", ".zip", ".log", ".session"}

# очевидные заглушки: не считать их секретами
PLACEHOLDER_RE = re.compile(
    r"(?i)^(0+|1+|1234567890*|[0-9a-f]{32}|change[-_ ]?me|<.*>|xxx+|your[-_ ].*|example.*)$")


def is_placeholder(value: str) -> bool:
    v = value.strip().strip("\"'")
    if "=" in v:                     # «API_HASH=0123…» — проверяем только значение
        v = v.rsplit("=", 1)[1].strip().strip("\"'")
    elif ":" in v:
        v = v.rsplit(":", 1)[1].strip().strip("\"'")
    if PLACEHOLDER_RE.fullmatch(v):
        return True
    # монотонные последовательности вида 0123456789abcdef...
    return bool(re.fullmatch(r"(0123456789abcdef|abcdef0123456789)+", v))


def iter_files(root: pathlib.Path):
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(root)
        if any(part in SKIP_DIRS for part in rel.parts) or path.name in SKIP_FILES:
            continue
        yield path, rel


def main() -> int:
    ap = argparse.ArgumentParser(description="Проверка каталога перед публикацией в git")
    ap.add_argument("--extra", action="append", default=[],
                    help="дополнительная подстрока, которой не должно быть (хост, название проекта)")
    args = ap.parse_args()

    patterns = list(PATTERNS)
    for extra in args.extra:
        patterns.append((re.escape(extra), f"запрещённая подстрока «{extra}»"))

    problems: list[str] = []
    counted = 0
    for path, rel in iter_files(ROOT):
        counted += 1
        if path.name in FORBIDDEN_FILES:
            problems.append(f"{rel}: файл с секретами/личным профилем не должен попадать в git")
            continue
        if path.suffix in FORBIDDEN_SUFFIXES:
            problems.append(f"{rel}: рабочий/бинарный файл")
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for pattern, what in patterns:
            for match in re.finditer(pattern, text):
                if is_placeholder(match.group(0)):
                    continue
                line_no = text[: match.start()].count("\n") + 1
                problems.append(f"{rel}:{line_no}: {what} → {match.group(0)[:60]!r}")

    print(f"проверено файлов: {counted}")
    if problems:
        print(f"\nнайдено проблем: {len(problems)}")
        for item in problems[:50]:
            print("  ! " + item)
        print("\nуберите это из файлов или добавьте в .gitignore перед публикацией")
        return 1
    print("секретов и личных данных не найдено — можно коммитить")
    return 0


if __name__ == "__main__":
    sys.exit(main())
