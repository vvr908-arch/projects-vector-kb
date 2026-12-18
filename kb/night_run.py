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

Экономия на пересборке (шаги «Эпизоды» и «Индекс»):
- перед шагом считается отпечаток его входов по СОДЕРЖИМОМУ файлов (sha256 с кэшем
  по размеру+mtime), а не по mtime: ингест, переписавший файл теми же байтами, — не изменение;
- отпечатки хранятся в state (`raw_sig`, `build_sig`); совпали — шаг пропускается с записью
  в лог «пропущено (нет изменений)» и в оповещение не попадает;
- `--force` отключает пропуск (нужно, когда пересборку требуют по другим причинам).

Корп-ресурсы за VPN: шаг с `requires` проверяется резолвом хоста источника, и при
отключённом туннеле помечается «пропущен: нет корп-DNS», а не падает трейсбеком `requests`.

Запуск: python -m kb.night_run [--quick] [--resume] [--from N] [--only N] [--dry-run] [--force]
"""
from __future__ import annotations

import hashlib
import json
import os
import socket
import subprocess
import sys
import time
import traceback
from urllib.parse import urlparse
from datetime import datetime, timedelta
from pathlib import Path

from . import alerts, chunk_delta, config, project_config

BASE: Path = config.BASE
DATA: Path = config.KB_DIR
# массовая индексация: по умолчанию API (≈30 текстов/с против ≈0.25 у локальной
# ONNX на CPU); при недоступности провайдера kb.embed сам досчитывает локальной
# bge-m3. Движок обычной работы (backend: auto → local) этим не затрагивается.
if not (os.environ.get("KB_EMBED") or "").strip():
    os.environ["KB_EMBED"] = config.EMBED_BUILD_BACKEND or "api"

STATE = DATA / "night_state.json"
# Шаговые прогоны (`--only` / `--from`) держат отдельное состояние: иначе ручная
# проверка одного шага перезаписывает `night_state.json`, и утренний сторож
# (`--check`) докладывает «ночной прогон с ошибкой: 9.5» о прогоне, к ночи не
# относящемся. Именно так 11.12 в 07:30 пришёл ложный алерт после ручного `--only 9.5`.
STATE_PARTIAL = DATA / "night_state_partial.json"
_state_path: Path = STATE


def use_state(partial: bool) -> Path:
    """Выбрать файл состояния: ночной прогон → основной, шаговый → отдельный."""
    global _state_path
    _state_path = STATE_PARTIAL if partial else STATE
    return _state_path
LOCK = DATA / "night.lock"

# Консоль прогона (старт из .cmd/.vbs) на этой машине — cp1251, а вывод шагов содержит
# «←», «·», «▸» и другие не-cp1251 символы. `print()` падал с UnicodeEncodeError в
# собственном `log()`, и это роняло ВЕСЬ прогон: шаги после сбойного не выполнялись
# (03–06.12 так не доходило до сборки индекса и построения ссылок — last_ok = 1.0).
# Замена символов вместо исключения: строка в журнале важнее её точной кодировки.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(errors="replace")
    except (AttributeError, ValueError):      # pythonw (поток = None) или подмена объекта
        pass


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


def corp_host(name: str) -> str | None:
    """Хост источника, который должен резолвиться, чтобы шаг имел смысл.

    Нужен для корп-ресурсов за VPN: `confluence.example.ru` internal-only, у него нет
    публичной A-записи, поэтому без поднятого туннеля шаг падает не «по коду», а на
    резолве имени — с `getaddrinfo failed` и трейсбеком на 30 строк в оповещении.
    """
    conf = project_config.source(name) or {}
    url = str(conf.get("base_url") or conf.get("url") or "")
    try:
        return urlparse(url).hostname
    except ValueError:
        return None


def dns_ok(host: str, timeout: float = 5.0) -> bool:
    """Резолвится ли имя (проверка доступа к корп-ресурсу, а не «настроен ли источник»)."""
    try:
        socket.setdefaulttimeout(timeout)
        socket.getaddrinfo(host, 443)
        return True
    except OSError:
        return False


def _digest_file(path: Path, cache: dict) -> str:
    """sha256 файла с кэшем по (размер, mtime): без него 125 МБ выгрузок читаются каждый раз."""
    st = path.stat()
    key = str(path)
    hit = cache.get(key)
    if hit and len(hit) == 3 and hit[0] == st.st_size and hit[1] == st.st_mtime_ns and hit[2]:
        return str(hit[2])
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    digest = h.hexdigest()
    cache[key] = [st.st_size, st.st_mtime_ns, digest]
    return digest


def _hash_paths(paths, cache: dict) -> str:
    h = hashlib.sha256()
    for p in paths:
        try:
            h.update(f"{p}|{_digest_file(p, cache)}".encode())
        except OSError:
            continue
    return h.hexdigest()


def raw_signature(cache: dict) -> str:
    """Отпечаток выгрузок ингестов — вход шага «Эпизоды».

    Считается по содержимому, а не по mtime: ингест, переписавший файл теми же байтами,
    изменения не означает, а настоящая правка видна и при сохранённом mtime.
    """
    files = sorted(p for p in (DATA / "raw").rglob("*.jsonl") if p.is_file())
    return _hash_paths(files, cache)


def build_signature(cache: dict) -> str:
    """Отпечаток входов сборки индекса: эпизоды, цепочки писем, профиль, сокращения."""
    cand = [DATA / "episodes_all.json", DATA / "threads.json", BASE / "project.yaml",
            DATA / "abbrev.json"]
    return _hash_paths([p for p in cand if p.exists()], cache)


def step_kind(step: dict) -> str:
    """Какой шаг можно пропустить, если его входы не менялись: «episodes» / «build»."""
    cmd = " ".join(str(c) for c in (step.get("cmd") or []))
    if "kb.make_episodes" in cmd:
        return "episodes"
    if "kb.cli" in cmd and " build" in cmd:
        return "build"
    return ""


def run(cmd: list[str], cwd: Path, env: dict | None = None, fh=None,
        timeout: int = 3 * 3600) -> tuple[int, list[str]]:
    """Выполнить шаг. Возвращает (код, последние строки вывода) — хвост нужен для
    оповещения: без него в Telegram уходит «шаг упал», и причину всё равно искать в логе.
    """
    t0 = time.time()
    log("$ " + " ".join(str(c) for c in cmd), fh)
    # Вывод шага — в UTF-8 независимо от кодовой страницы консоли: шаги печатают «↔», «→»
    # и другие не-cp1251 символы, и на cp1251 print падал с UnicodeEncodeError — из-за
    # этого шаги Telegram/встречи/почта завершались «код 1» за 0–17 с ещё до работы.
    child_env = dict(env or os.environ)
    # Явная установка, НЕ setdefault: если PYTHONIOENCODING уже задан снаружи (cp1251 из
    # .cmd или от родительской оболочки), шаг получит его и умрёт на первом же «←» ещё до
    # того, как отдаст строки: 07.12 `ingest_chtz_attachments` падал именно так, хотя
    # родитель уже был защищён. Родитель читает вывод как utf-8 (`encoding="utf-8"` ниже),
    # поэтому ребёнку utf-8 и нужен.
    child_env["PYTHONIOENCODING"] = "utf-8"
    child_env["PYTHONUTF8"] = "1"
    try:
        p = subprocess.run([str(c) for c in cmd], cwd=str(cwd), env=child_env,
                           capture_output=True, text=True, timeout=timeout,
                           encoding="utf-8", errors="replace",
                           # Скрытая консоль: прогон стартует из vbs, и если его когда-нибудь
                           # запустят под pythonw, шаг иначе покажет окно на экране.
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except FileNotFoundError as e:
        log(f"  ! интерпретатор не найден: {e}", fh)
        return 127, [f"интерпретатор не найден: {e}"]
    except subprocess.TimeoutExpired as e:
        # при таймауте stdout терялся — печатаем хвост, иначе непонятно, на чём встало
        tail = (e.output or b"")
        if isinstance(tail, bytes):
            tail = tail.decode("utf-8", "replace")
        lines = (tail or "").strip().splitlines()[-10:]
        log(f"  ! таймаут шага ({timeout} с); последние строки:", fh)
        for line in lines:
            log("  " + line, fh)
        return 124, [f"таймаут шага ({timeout} с)"] + lines
    lines = (p.stdout or "").strip().splitlines()[-15:]
    for line in lines:
        log("  " + line, fh)
    tail: list[str] = list(lines)
    if p.returncode != 0:
        err = (p.stderr or "").strip().splitlines()[-15:]
        for line in err:
            log("  ! " + line, fh)
        tail += err
    log(f"  код {p.returncode}, {time.time() - t0:.0f}s", fh)
    return p.returncode, tail


def _pid_alive(pid: int) -> bool:
    """Жив ли процесс. Не tasklist: под pythonw он мигает видимым окном консоли."""
    from .proc import pid_alive
    return pid_alive(pid)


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
        return json.loads(_state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def write_state(**kw) -> None:
    data = read_state()
    data.update(kw)
    data["updated"] = datetime.now().isoformat(timespec="seconds")
    DATA.mkdir(parents=True, exist_ok=True)
    _state_path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def previous_run_problem(state: dict) -> str:
    """Прошлый прогон не дошёл до конца? Строка для оповещения либо пусто.

    `started` пишется в начале прогона, `finished` — в самом конце. Если `finished`
    старше `started`, значит предыдущий прогон оборвался (машина ушла в перезагрузку,
    процесс убили, шаг повис и снялся) — и никто об этом не узнал.
    """
    started = str(state.get("started") or "")
    finished = str(state.get("finished") or "")
    if not started or not finished or finished >= started:
        return ""
    return (f"прошлый прогон начался {started[:16].replace('T', ' ')} и не завершился "
            f"(последний финиш {finished[:16].replace('T', ' ')}), "
            f"остановился на шаге {state.get('last_ok')}")


def _alert_text(problems: list[dict], logfile: Path, skipped_steps: list[dict] | None = None) -> str:
    """Текст оповещения о сбоях прогона: шаги, хвост вывода, проверки базы."""
    lines = [f"🚨 {project_config.project_key()} · база знаний: ночной прогон {datetime.now():%d.%m} с проблемами"]
    for s in (skipped_steps or []):
        lines.append(f"• шаг {s['num']} {s.get('title') or ''} — пропущен: {s.get('why') or 'источник недоступен'}")
    for p in problems:
        lines.append(f"• шаг {p['num']} {p.get('title') or ''} — код {p['rc']}")
        if str(p["num"]) == "9.5":
            continue                     # диагностику берём из отчёта ниже, без дублей
        shown = 0
        for t in (p.get("tail") or []):
            t = str(t).strip()
            # шапка и строки «всё хорошо» в оповещении только мешают: нужен сбой
            if not t or "[  OK  ]" in t or set(t) <= {"="} or t.startswith("Диагностика базы"):
                continue
            lines.append("   " + t[:170])
            shown += 1
            if shown >= 4:
                break
    if any(str(p["num"]) == "9.5" for p in problems):
        fails = alerts.health_fails()
        lines.append(f"   диагностика: FAIL {len(fails)}")
        for h in fails:
            lines.append("   [FAIL] " + h)
    lines.append(f"лог: {logfile}")
    return "\n".join(lines)


def _norm_num(x) -> str:
    """«9», 9, 9.0 → «9.0»: шаги в state пишутся и строками, и числами."""
    try:
        return str(float(x))
    except (TypeError, ValueError):
        return str(x)


def _drop_rerun(failed: list[str], finished: str) -> list[str]:
    """Убрать шаги, которые ПОСЛЕ ночного прогона успешно перезапущены вручную.

    Шаговые прогоны (`--only`) пишут своё состояние — `night_state_partial.json`.
    Если перезапуск был позже ночного финиша и прошёл без ошибок, сторож не должен
    пугать «шаги с ошибкой»: это уже исправленная история (11.12 в 07:30 пришёл
    алерт про 9.5, который вручную перезапустили и получили FAIL 0).
    """
    try:
        part = json.loads(STATE_PARTIAL.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return failed
    if str(part.get("finished") or "") <= (finished or ""):
        return failed
    if part.get("problems") or part.get("failed_steps"):
        return failed
    reran = {_norm_num(x) for x in (part.get("reran_steps") or [])}
    left = [f for f in failed if _norm_num(f) not in reran]
    if left != failed:
        alerts.note("сторож: шаги " + ", ".join(sorted(set(failed) - set(left)))
                    + " перезапущены вручную после прогона — оповещение снято")
    return left


def check() -> int:
    """Сторож: проверить, что последний ночной прогон завершился и дошёл до конца.

    Нужен потому, что оповещение из самого прогона не уходит, если прогон вообще не
    начался (машина выключена, задача не запустилась) или его убили до отправки.
    Запускается отдельной задачей планировщика утром.
    """
    state = read_state()
    # прогон может ещё идти (сторож запустили раньше, чем он закончил) — тогда молчим:
    # незавершённый финиш в state в этот момент ничего не значит
    if LOCK.exists():
        try:
            pid = int(LOCK.read_text().strip() or 0)
        except ValueError:
            pid = 0
        if pid and _pid_alive(pid):
            print(f"сторож: прогон ещё идёт (pid {pid}) — проверка отложена")
            alerts.note(f"сторож: прогон ещё идёт (pid {pid}), проверка пропущена")
            return 0
    steps, _ = steps_from_profile()
    last_num = max((float(s["num"]) for s in steps), default=11.0)
    finished = str(state.get("finished") or "")
    age_h = None
    try:
        age_h = (datetime.now() - datetime.fromisoformat(finished)).total_seconds() / 3600
    except ValueError:
        age_h = None

    problems: list[str] = []
    if age_h is None or age_h > 14:
        problems.append(
            f"прогон не завершился за последние 14 ч — последний финиш "
            f"{finished[:16].replace('T', ' ') or 'нет'}, "
            f"старт {str(state.get('started') or 'нет')[:16].replace('T', ' ')}; "
            f"возможно, машина выключена или задача не запустилась")
    else:
        # «дошёл до конца, но были сбои» и «оборвался» — разные состояния: `last_ok`
        # отстаёт и в первом случае (упавший шаг его не двигает), поэтому судить по нему
        # нельзя — смотрим, какие шаги реально упали.
        failed = _drop_rerun([str(x) for x in (state.get("failed_steps") or [])], finished)
        if failed:
            problems.append("прогон дошёл до конца, но шаги с ошибкой: " + ", ".join(failed))
        elif float(state.get("last_ok") or 0) + 0.001 < last_num and \
                float(state.get("problems") or 0) == 0 and state.get("start_step") in (1, 1.0):
            problems.append(f"прогон завершился не до конца: последний успешный шаг "
                            f"{state.get('last_ok')}, а в профиле {len(steps)} шагов "
                            f"(последний номер {last_num:g})")
    problems += [f"[FAIL] {h}" for h in alerts.health_fails()]

    if not problems:
        print("сторож: прогон в порядке")
        alerts.note(f"сторож: прогон в порядке (финиш {finished[:16].replace('T', ' ')}, "
                    f"last_ok={state.get('last_ok')})")
        return 0
    text = (f"🚨 {project_config.project_key()} · база знаний: ночной прогон не отработал\n"
            + "\n".join("• " + p for p in problems)
            + f"\nсостояние: {STATE}")
    print("\n".join(problems))
    alerts.send(text, kind="watchdog")
    return 1


def main() -> int:
    DATA.mkdir(parents=True, exist_ok=True)
    args = sys.argv[1:]
    quick = "--quick" in args
    resume = "--resume" in args
    dry = "--dry-run" in args
    force = "--force" in args
    from_step = float(args[args.index("--from") + 1]) if "--from" in args else None
    only_step = float(args[args.index("--only") + 1]) if "--only" in args else None

    if "--check" in args:
        return check()

    # До любого чтения/записи состояния: шаговые прогоны живут в своём файле и не
    # портят вердикт ночного прогона для утреннего сторожа.
    use_state(bool(only_step or from_step))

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

    # Отчёт «сколько нового принёс прогон» — только для ПОЛНОГО прогона. Шаговые
    # запуски (`--only`, `--from`, `--resume`) — это техобслуживание: догон после
    # VPN, перезапуск одного шага, ручная проверка. Раньше отчёт уходил на КАЖДЫЙ
    # такой запуск, и догон из шести шагов превратился в шесть сообщений «фрагменты»
    # с нулевой дельтой — то есть в спам.
    report_chunks = not (only_step or from_step or resume)

    logfile = DATA / f"night_run_{datetime.now():%Y%m%d_%H%M%S}.log"
    errors = 0
    skipped = 0
    skipped_nochange = 0
    problems: list[dict] = []
    skipped_steps: list[dict] = []
    ran_steps: list[float] = []        # какие шаги реально запускались (для сторожа)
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

            # состояние читаем ДО перезаписи `started`: в нём ещё лежит финиш прошлого прогона
            prev = previous_run_problem(read_state()) if not only_step else ""
            write_state(started=datetime.now().isoformat(timespec="seconds"),
                        last_ok=start - 1, quick=quick, start_step=start)
            log(f"старт прогона {datetime.now():%d.%m %H:%M}, режим="
                f"{'quick' if quick else 'full'}, с шага {start}, python={runtime_python()}",
                fh)
            state0 = read_state()
            digest_cache: dict = dict(state0.get("digest_cache") or {})
            # Отпечаток выгрузок считается в момент решения о пропуске (внутри цикла),
            # а не здесь: шаги 1–7 этого же прогона переписывают выгрузки, и решение
            # «пропустить пересборку» по состоянию ДО ингестов ложно (10.12: эпизоды и
            # индекс пропущены, диагностика — FAIL «episodes_all.json старее на 8.8 ч»).
            if prev:
                log("  ! " + prev, fh)
                alerts.send(f"🚨 {project_config.project_key()} · база знаний: " + prev, kind="previous-run")

            for step in steps:
                num = float(step["num"])
                if num < start:
                    continue
                if only_step and num != only_step:
                    continue
                if step.get("requires") and not has_source(str(step["requires"])):
                    log(f"=== {num} {step.get('title')}: источник не настроен — пропуск", fh)
                    write_state(last_ok=num)
                    skipped += 1
                    continue
                # Корп-ресурс за VPN: без туннеля имя не резолвится и шаг умирает
                # трейсбеком `getaddrinfo failed` — это «нет доступа», а не «шаг сломан».
                if step.get("requires"):
                    host = corp_host(str(step["requires"]))
                    if host and not dns_ok(host):
                        why = f"нет корп-DNS: {host} не резолвится (VPN не поднят)"
                        log(f"=== {num} {step.get('title')}: {why} — пропуск", fh)
                        write_state(last_ok=num)
                        skipped += 1
                        skipped_steps.append({"num": num, "title": step.get("title"), "why": why})
                        continue
                # Пропуск пересборки, когда её входы не менялись: эпизоды и индекс —
                # самые дорогие шаги ночи (≈600 с суммарно), а ингесты часто приносят
                # «0 новых» и ничего не правят. Отпечатки считаются по содержимому файлов.
                kind = step_kind(step)
                if kind and not force:
                    why = ""
                    if kind == "episodes":
                        # отпечаток считаем ЗДЕСЬ, после ингестов: иначе пропуск
                        # опирается на состояние до обновления выгрузок
                        if (state0.get("raw_sig") == raw_signature(digest_cache)
                                and (DATA / "episodes_all.json").exists()):
                            why = "выгрузки не менялись с прошлой сборки эпизодов"
                    else:
                        if (state0.get("build_sig") == build_signature(digest_cache)
                                and config.DB_PATH.exists()):
                            why = "эпизоды и цепочки писем не менялись с прошлой сборки"
                    if why:
                        log(f"=== {num} {step.get('title')}: {why} — пропуск", fh)
                        write_state(last_ok=num)
                        skipped_nochange += 1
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
                ran_steps.append(num)
                rc, tail = run(cmd, cwd=BASE, env=env, fh=fh,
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
                    rc, tail = run(cmd, cwd=BASE, env=env, fh=fh,
                                   timeout=int(step.get("timeout") or 3 * 3600))
                if rc == 0:
                    write_state(last_ok=num)
                    if kind == "episodes":
                        # сохраняем отпечаток, посчитанный ПОСЛЕ ингестов — именно эти
                        # выгрузки и превратились в episodes_all.json
                        write_state(raw_sig=raw_signature(digest_cache),
                                    digest_cache=digest_cache)
                    elif kind == "build":
                        write_state(build_sig=build_signature(digest_cache),
                                    digest_cache=digest_cache)
                else:
                    errors += 1
                    problems.append({"num": step["num"], "title": step.get("title"),
                                     "rc": rc, "tail": tail})

            # «сколько нового принёс прогон» — снимок счётчиков по источникам и
            # разница с прошлым прогоном. Только полный прогон: шаговые запуски
            # (`--only`) — техобслуживание, их отчёт превращается в спам.
            if report_chunks:
                try:
                    rep = chunk_delta.snapshot()
                    log("фрагменты: " + rep["text"].replace("\n", " | "), fh)
                    alerts.send(rep["text"], kind="chunk-delta")
                except Exception as e:             # noqa: BLE001 — отчёт не валит прогон
                    log(f"  ! отчёт по фрагментам не собрался: {type(e).__name__}: {e}", fh)

            write_state(finished=datetime.now().isoformat(timespec="seconds"),
                        problems=len(problems),
                        failed_steps=[str(p["num"]) for p in problems],
                        reran_steps=[str(r) for r in ran_steps],
                        skipped_steps=[str(s["num"]) for s in skipped_steps])
            log(f"завершено, шагов с ошибкой: {errors}, пропущено (нет источника): {skipped}, "
                f"пропущено (нет изменений): {skipped_nochange}; лог: {logfile}", fh)
            for s in skipped_steps:
                log(f"  пропуск: шаг {s['num']} {s.get('title')} — {s['why']}", fh)
        # оповещение — после закрытия лога, чтобы в тексте была готовая ссылка на него
        if problems or skipped_steps:
            alerts.send(_alert_text(problems, logfile, skipped_steps), kind="run")
    except BaseException as e:                 # noqa: BLE001 — сбой самого оркестратора
        tb = traceback.format_exc(limit=8)
        try:
            write_state(finished=datetime.now().isoformat(timespec="seconds"),
                        failed=f"{type(e).__name__}: {e}")
            log("  ! прогон упал: " + tb.splitlines()[-1], None)
        except Exception:                      # noqa: BLE001 — состояние уже не важно
            pass
        alerts.send(f"🚨 {project_config.project_key()} · база знаний: ночной прогон упал\n"
                    + "\n".join(tb.strip().splitlines()[-8:])
                    + f"\nлог: {logfile}", kind="crash")
        raise
    finally:
        LOCK.unlink(missing_ok=True)
    return 0 if errors == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
