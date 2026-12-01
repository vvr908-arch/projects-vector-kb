# -*- coding: utf-8 -*-
"""Ночной прогон: последовательность ингестов и сборка индекса.

Шаги задаются профилем проекта (`project.yaml`, секция `pipeline.steps`):

    pipeline:
      steps:
        - num: 1
          title: Confluence
          cmd: ['{python}', '-m', 'kb.ingest_confluence']
        - num: 2
          title: Почта
          cmd: ['{mail_python}', '{home}/kb/ingest_mail.py', '--since', '2026-01-01']
          env: {PYTHONPATH: ''}          # необязательно
          quick_args: ['--limit', '5']   # добавляется в режиме --quick

Подстановки: `{python}` — интерпретатор из `runtime.python` (или текущий),
`{mail_python}` — из `runtime.mail_python`, `{home}` — корень проекта.

Если `pipeline.steps` не заданы, используется встроенный минимум:
Confluence → Telegram → Почта → Эпизоды → Индекс → Поручения → Статистика.
Шаг, у которого нет источника в профиле (например почта без `sources.mail`),
пропускается с пометкой «пропущен».

Устойчивость к обрыву:
- после каждого успешного шага пишется <data>/night_state.json (last_ok);
- `--resume` продолжает с шага после последнего успешного;
- `--from N` / `--only N` — явный выбор шага;
- <data>/night.lock не даёт запустить второй прогон поверх идущего.

Запуск: python -m kb.night_run [--quick] [--resume] [--from N] [--only N] [--dry-run]
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

from . import config, project_config

BASE: Path = config.BASE
DATA: Path = config.KB_DIR
# массовая индексация: по умолчанию API (≈30 текстов/с против ≈0.25 у локальной
# ONNX на CPU); при недоступности провайдера kb.embed сам досчитывает локальной
# bge-m3. Движок обычной работы (backend: auto → local) этим не затрагивается.
if not (os.environ.get("KB_EMBED") or "").strip():
    os.environ["KB_EMBED"] = config.EMBED_BUILD_BACKEND or "api"

STATE = DATA / "night_state.json"
LOCK = DATA / "night.lock"


def runtime_python(key: str = "python") -> str:
    """Интерпретатор шага: профиль → текущий процесс."""
    val = str(project_config.get(f"runtime.{key}") or "")
    if not val:
        return sys.executable
    return str(Path(os.path.expandvars(val)).expanduser())


DEFAULT_STEPS: list[dict] = [
    {"num": 1, "title": "Confluence",
     "cmd": ["{python}", "-m", "kb.ingest_confluence"],
     "requires": "confluence", "quick_args": ["--limit", "10"]},
    {"num": 2, "title": "Telegram",
     "cmd": ["{python}", "-m", "kb.ingest_telegram"],
     "requires": "telegram", "quick_args": ["--limit", "100", "--no-dm"]},
    {"num": 3, "title": "Почта",
     "cmd": ["{python}", "-m", "kb.ingest_mail"],
     "requires": "mail", "env": {"PYTHONPATH": ""}, "quick_args": ["--limit", "5"],
     "python_key": "mail_python"},
    {"num": 4, "title": "Эпизоды",
     "cmd": ["{python}", "-m", "kb.make_episodes"], "quick_args": []},
    {"num": 5, "title": "Индекс",
     "cmd": ["{python}", "-m", "kb.cli", "build"], "quick_args": [], "retries": 2,
     # полная пересборка на этом CPU (лемматизация ~37 тыс. фрагментов) идёт больше
     # трёх часов: при таймауте 10800 с сборка убивалась на середине, и база оставалась
     # с чанками без векторов (замер: 37 562 чанка против матрицы на 44 751 строка)
     "timeout": 6 * 3600},
    {"num": 6, "title": "Поручения",
     "cmd": ["{python}", "-m", "kb.cli", "tasks", "--refresh"], "quick_args": []},
    {"num": 7, "title": "Статистика",
     "cmd": ["{python}", "-m", "kb.cli", "stats"], "quick_args": []},
]


def log(msg: str, fh) -> None:
    line = f"[{datetime.now():%H:%M:%S}] {msg}"
    print(line, flush=True)
    if fh is not None:
        fh.write(line + "\n")
        fh.flush()


def expand(cmd: list[str], step: dict) -> list[str]:
    """Подстановка {python}/{mail_python}/{home}/{today}/{since_14d} в команду шага."""
    py_key = str(step.get("python_key") or "python")
    today = datetime.now()
    mapping = {"{python}": runtime_python(py_key),
               "{mail_python}": runtime_python("mail_python"),
               "{home}": str(BASE),
               "{today}": today.strftime("%Y-%m-%d"),
               "{since_14d}": (today - timedelta(days=14)).strftime("%Y-%m-%d"),
               "{since_30d}": (today - timedelta(days=30)).strftime("%Y-%m-%d")}
    out = []
    for part in cmd:
        for token, value in mapping.items():
            part = str(part).replace(token, value)
        out.append(part)
    return out


def steps_from_profile() -> tuple[list[dict], bool]:
    """Шаги из профиля (иначе встроенный минимум). Второй элемент — «из профиля»."""
    raw = project_config.get("pipeline.steps")
    if not raw or not isinstance(raw, list):
        return [dict(s) for s in DEFAULT_STEPS], False
    steps = []
    for i, item in enumerate(raw, start=1):
        if not isinstance(item, dict) or not item.get("cmd"):
            continue
        step = dict(item)
        step.setdefault("num", i)
        step.setdefault("title", f"шаг {i}")
        steps.append(step)
    return steps, True


def has_source(name: str) -> bool:
    """Настроен ли источник в профиле (иначе шаг пропускается)."""
    conf = project_config.source(name)
    if not conf:
        return False
    if name == "confluence":
        return bool(conf.get("base_url") and (conf.get("space") or conf.get("spaces")))
    if name == "telegram":
        return bool([c for c in (conf.get("chats") or []) if c.get("include", True)])
    return True


def run(cmd: list[str], cwd: Path, env: dict | None = None, fh=None,
        timeout: int = 3 * 3600) -> int:
    t0 = time.time()
    log("$ " + " ".join(str(c) for c in cmd), fh)
    # Вывод шага — в UTF-8 независимо от кодовой страницы консоли: шаги печатают «↔», «→»
    # и другие не-cp1251 символы, и на cp1251 print падал с UnicodeEncodeError — из-за
    # этого шаги Telegram/встречи/почта завершались «код 1» за 0–17 с ещё до работы.
    child_env = dict(env or os.environ)
    child_env.setdefault("PYTHONIOENCODING", "utf-8")
    child_env.setdefault("PYTHONUTF8", "1")
    try:
        p = subprocess.run([str(c) for c in cmd], cwd=str(cwd), env=child_env,
                           capture_output=True, text=True, timeout=timeout,
                           encoding="utf-8", errors="replace")
    except FileNotFoundError as e:
        log(f"  ! интерпретатор не найден: {e}", fh)
        return 127
    except subprocess.TimeoutExpired as e:
        # при таймауте stdout терялся — печатаем хвост, иначе непонятно, на чём встало
        tail = (e.output or b"")
        if isinstance(tail, bytes):
            tail = tail.decode("utf-8", "replace")
        log(f"  ! таймаут шага ({timeout} с); последние строки:", fh)
        for line in (tail or "").strip().splitlines()[-10:]:
            log("  " + line, fh)
        return 124
    for line in (p.stdout or "").strip().splitlines()[-15:]:
        log("  " + line, fh)
    if p.returncode != 0:
        for line in (p.stderr or "").strip().splitlines()[-15:]:
            log("  ! " + line, fh)
    log(f"  код {p.returncode}, {time.time() - t0:.0f}s", fh)
    return p.returncode


def _pid_alive(pid: int) -> bool:
    try:
        if os.name == "nt":
            out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV"],
                                 capture_output=True, text=True, errors="replace").stdout
            return str(pid) in out
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def take_lock() -> bool:
    """False, если прогон уже идёт (лок живого процесса)."""
    if LOCK.exists():
        try:
            pid = int(LOCK.read_text().strip() or 0)
        except ValueError:
            pid = 0
        if pid and _pid_alive(pid):
            return False
        LOCK.unlink(missing_ok=True)
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    LOCK.write_text(str(os.getpid()), encoding="utf-8")
    return True


def read_state() -> dict:
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def write_state(**kw) -> None:
    data = read_state()
    data.update(kw)
    data["updated"] = datetime.now().isoformat(timespec="seconds")
    DATA.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def main() -> int:
    DATA.mkdir(parents=True, exist_ok=True)
    args = sys.argv[1:]
    quick = "--quick" in args
    resume = "--resume" in args
    dry = "--dry-run" in args
    from_step = float(args[args.index("--from") + 1]) if "--from" in args else None
    only_step = float(args[args.index("--only") + 1]) if "--only" in args else None

    steps, from_profile = steps_from_profile()
    if not steps:
        print("в профиле pipeline.steps пуст — нечего выполнять", file=sys.stderr)
        return 2

    if dry:
        print(f"шагов: {len(steps)} ({'профиль' if from_profile else 'встроенный набор'})")
        for step in steps:
            skip = (steps and step.get("requires") and not has_source(step["requires"]))
            print(f"  {step['num']:>4}  {step.get('title')}  {'ПРОПУСК' if skip else ''}")
            print("        " + " ".join(expand(list(step["cmd"]), step)))
        return 0

    if not take_lock():
        print("прогон уже идёт (night.lock живого процесса) — выходим")
        return 2

    logfile = DATA / f"night_run_{datetime.now():%Y%m%d_%H%M}.log"
    errors = 0
    skipped = 0
    try:
        with logfile.open("w", encoding="utf-8") as fh:
            start = 1
            if from_step:
                start = from_step
            elif resume:
                last = float(read_state().get("last_ok") or 0)
                later = [s["num"] for s in steps if float(s["num"]) > last]
                start = later[0] if later else steps[-1]["num"] + 1
            if only_step:
                start = only_step

            write_state(started=datetime.now().isoformat(timespec="seconds"),
                        last_ok=start - 1, quick=quick, start_step=start)
            log(f"старт прогона {datetime.now():%d.%m %H:%M}, режим="
                f"{'quick' if quick else 'full'}, с шага {start}, python={runtime_python()}",
                fh)

            for step in steps:
                num = float(step["num"])
                if num < start:
                    continue
                if only_step and num != only_step:
                    continue
                if step.get("requires") and not has_source(str(step["requires"])):
                    log(f"=== {num} {step.get('title')}: источник не настроен — пропуск", fh)
                    write_state(last_ok=num)
                    continue
                cmd = expand(list(step["cmd"]), step)
                if quick:
                    cmd += [str(a) for a in (step.get("quick_args") or [])]
                else:
                    cmd += [str(a) for a in (step.get("full_args") or [])]
                env = None
                if step.get("env"):
                    env = dict(os.environ, **{str(k): str(v) for k, v in step["env"].items()})
                log(f"=== {num}/{len(steps)} {step.get('title')}", fh)
                rc = run(cmd, cwd=BASE, env=env, fh=fh,
                         timeout=int(step.get("timeout") or 3 * 3600))
                # Аварийное завершение без traceback (код -1/0xFFFFFFFF) на этой
                # машине наблюдалось у сборки дважды: процесс умирает извне, а
                # сборка идемпотентна — повтор дешевле, чем ночь без индекса.
                for attempt in range(int(step.get("retries") or 0)):
                    if rc == 0:
                        break
                    log(f"  аварийное завершение (код {rc}) — повтор "
                        f"{attempt + 1}/{int(step.get('retries') or 0)} через 15 с", fh)
                    time.sleep(15)
                    rc = run(cmd, cwd=BASE, env=env, fh=fh,
                             timeout=int(step.get("timeout") or 3 * 3600))
                if rc == 0:
                    write_state(last_ok=num)
                else:
                    errors += 1

            write_state(finished=datetime.now().isoformat(timespec="seconds"))
            log(f"завершено, шагов с ошибкой: {errors}, пропущено: {len(steps) - errors}; "
                f"лог: {logfile}", fh)
    finally:
        LOCK.unlink(missing_ok=True)
    return 0 if errors == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
