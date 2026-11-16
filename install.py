# -*- coding: utf-8 -*-
"""Установка базы знаний: проверка окружения, зависимости, профиль, первый запуск.

    python install.py                 # поставить ядро (в текущий интерпретатор)
    python install.py --venv          # создать .venv и поставить туда
    python install.py --extras mail telegram local-embed
    python install.py --check         # ничего не менять, только отчёт и диагностика

Скрипт идемпотентен: повторный запуск ничего не ломает и не перезаписывает
существующий project.yaml / .env.
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
EXTRAS = {
    "mail": ROOT / "requirements-mail.txt",
    "telegram": ROOT / "requirements-telegram.txt",
    "local-embed": ROOT / "requirements-local-embed.txt",
}
MIN_PY = (3, 10)


def say(msg: str) -> None:
    print(msg, flush=True)


def check_python() -> bool:
    ok = sys.version_info[:2] >= MIN_PY
    say(f"  python {sys.version.split()[0]} ({sys.executable})"
        + ("" if ok else f"  ← нужен >= {MIN_PY[0]}.{MIN_PY[1]}"))
    return ok


def check_packages() -> list[str]:
    import importlib
    need = {"numpy": "numpy", "requests": "requests", "yaml": "pyyaml", "openpyxl": "openpyxl",
            "docx": "python-docx", "pymupdf": "pymupdf", "bs4": "beautifulsoup4",
            "pymorphy3": "pymorphy3"}
    missing = []
    for module, package in need.items():
        try:
            importlib.import_module(module)
        except Exception:
            missing.append(package)
    say(f"  пакеты ядра: {'все на месте' if not missing else 'нет: ' + ', '.join(missing)}")
    return missing


def make_venv(target: Path) -> Path:
    if not target.exists():
        say(f"  создаю venv: {target}")
        subprocess.run([sys.executable, "-m", "venv", str(target)], check=True)
    python = target / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    say(f"  интерпретатор venv: {python}")
    return python


def pip_install(python: str, files: list[Path]) -> bool:
    ok = True
    for req in files:
        if not req.exists():
            say(f"  файл зависимостей не найден: {req}")
            ok = False
            continue
        say(f"  ставлю {req.name} …")
        rc = subprocess.run([python, "-m", "pip", "install", "--quiet", "--upgrade",
                             "-r", str(req)]).returncode
        if rc != 0:
            say(f"  не удалось поставить {req.name} (код {rc})")
            ok = False
    return ok


def ensure_project_config() -> tuple[bool, Path]:
    """Создать project.yaml из шаблона, если его нет."""
    target = ROOT / "project.yaml"
    if target.exists():
        say(f"  профиль уже есть: {target}")
        return True, target
    example = ROOT / "project.example.yaml"
    if not example.exists():
        say("  НЕТ project.example.yaml — нечего копировать")
        return False, target
    shutil.copy2(example, target)
    say(f"  создан {target} из шаблона — ОТРЕДАКТИРУЙТЕ его под свой проект")
    return True, target


def ensure_env() -> None:
    env = ROOT / ".env"
    if env.exists():
        say(f"  файл секретов уже есть: {env}")
        return
    example = ROOT / ".env.example"
    if example.exists():
        shutil.copy2(example, env)
        say(f"  создан {env} из шаблона — впишите ключи (KB_API_KEY и другие)")


def make_dirs() -> None:
    for rel in ("kb/data/raw", "docs"):
        path = ROOT / rel
        path.mkdir(parents=True, exist_ok=True)
    say(f"  каталог данных: {ROOT / 'kb' / 'data'}")


def run_doctor(python: str) -> int:
    say("\nДиагностика установки:\n")
    return subprocess.run([python, "-m", "kb.cli", "doctor"], cwd=str(ROOT)).returncode


def main() -> int:
    ap = argparse.ArgumentParser(description="Установка базы знаний проекта")
    ap.add_argument("--venv", action="store_true", help="создать .venv и ставить зависимости туда")
    ap.add_argument("--system", action="store_true", help="ставить в текущий интерпретатор (по умолчанию)")
    ap.add_argument("--extras", nargs="*", default=[],
                    help="дополнительные наборы: mail, telegram, local-embed")
    ap.add_argument("--check", action="store_true", help="только проверить, ничего не менять")
    ap.add_argument("--no-doctor", action="store_true", help="не запускать диагностику в конце")
    args = ap.parse_args()

    say("Окружение:")
    if not check_python():
        say("\nНужен Python 3.10 или новее.")
        return 2

    python = sys.executable
    if args.venv and not args.check:
        say("Виртуальное окружение:")
        python = str(make_venv(ROOT / ".venv"))

    say("Зависимости:")
    missing = check_packages()
    if args.check:
        say("  (режим --check: установку пропускаю)")
    else:
        files = [ROOT / "requirements.txt"] + [EXTRAS[e] for e in args.extras if e in EXTRAS]
        if missing or args.extras:
            if not pip_install(python, files):
                say("  установка зависимостей завершилась с ошибкой — см. вывод выше")

    say("Профиль и секреты:")
    if args.check:
        say(f"  профиль: {'есть' if (ROOT / 'project.yaml').exists() else 'НЕТ project.yaml'}")
        say(f"  секреты: {'есть' if (ROOT / '.env').exists() else 'НЕТ .env'}")
    else:
        ensure_project_config()
        ensure_env()
        make_dirs()

    if args.check or args.no_doctor:
        say("\nГотово. Дальше: python -m kb.cli doctor --net")
        return 0
    return run_doctor(python)


if __name__ == "__main__":
    sys.exit(main())
