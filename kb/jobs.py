# -*- coding: utf-8 -*-
"""Фоновые задания веб-интерфейса: ингест источника, сборка индекса, проверка.

Зачем свои задания, а не синхронный запрос: эмбеддинг источника — это десятки секунд
(провайдер ~30 текстов/с), а полная сборка — минуты. Держать HTTP-соединение открытым
всё это время нельзя: браузер показывает таймаут, а повторный клик запускает вторую
запись в индекс. Поэтому задание живёт в потоке сервера, а клиент подписывается на
прогресс через SSE (`/api/jobs/<id>/stream`).

Хранение — в памяти процесса: журнал нужен, чтобы увидеть прогресс и итог, а не как
история на неделю. После перезапуска сервера задания начинаются с чистого листа.
"""
from __future__ import annotations

import threading
import time
import traceback
import uuid
from collections import OrderedDict

MAX_JOBS = 40
KEEP_SECONDS = 24 * 3600


class JobCancelled(Exception):
    """Задание отменено пользователем (проверяется на шагах длинного цикла)."""


class Job:
    def __init__(self, kind: str, title: str, meta: dict | None = None):
        self.id = "job_" + uuid.uuid4().hex[:12]
        self.kind = kind
        self.title = title
        self.meta = meta or {}
        self.status = "pending"          # pending | running | done | error | cancelled
        self.phase = ""
        self.progress = 0
        self.message = ""
        self.result: dict | None = None
        self.error = ""
        self.created = time.strftime("%Y-%m-%dT%H:%M:%S")
        self.started = ""
        self.finished = ""
        self.cancel_requested = False
        self._lock = threading.RLock()
        self._seq = 0
        self._events: list[tuple[int, str, dict]] = []

    # ----- события
    def _emit(self, etype: str, data: dict) -> None:
        with self._lock:
            self._seq += 1
            self._events.append((self._seq, etype, data))
            if len(self._events) > 4000:            # длинный лог не должен съедать память
                del self._events[:1000]

    def step(self, phase: str, progress: float, message: str = "") -> None:
        """Новый этап: фаза, процент (0…100) и что происходит сейчас."""
        self.check_cancel()
        with self._lock:
            self.phase = phase
            self.progress = max(0, min(100, int(progress)))
            if message:
                self.message = message
        self._emit("progress", {"phase": phase, "progress": self.progress,
                                "message": self.message})

    def log(self, text: str) -> None:
        for line in str(text or "").splitlines():
            line = line.rstrip()
            if line:
                self._emit("log", {"line": line})

    def check_cancel(self) -> None:
        if self.cancel_requested:
            raise JobCancelled()

    # ----- состояние
    def start(self) -> None:
        with self._lock:
            self.status = "running"
            self.started = time.strftime("%Y-%m-%dT%H:%M:%S")
        self._emit("state", self.snapshot(include_events=False))

    def done(self, result: dict | None = None) -> None:
        with self._lock:
            self.status = "done"
            self.progress = 100
            self.result = result or {}
            self.finished = time.strftime("%Y-%m-%dT%H:%M:%S")
        self._emit("done", self.snapshot(include_events=False))

    def fail(self, exc: BaseException) -> None:
        with self._lock:
            self.status = "error"
            self.error = f"{type(exc).__name__}: {exc}"
            self.finished = time.strftime("%Y-%m-%dT%H:%M:%S")
        self._emit("error", {"message": self.error})

    def cancelled(self) -> None:
        with self._lock:
            self.status = "cancelled"
            self.finished = time.strftime("%Y-%m-%dT%H:%M:%S")
        self._emit("cancelled", {"message": "задание отменено"})

    def snapshot(self, include_events: bool = True, since: int = 0) -> dict:
        with self._lock:
            out = {
                "id": self.id, "kind": self.kind, "title": self.title, "meta": self.meta,
                "status": self.status, "phase": self.phase, "progress": self.progress,
                "message": self.message, "result": self.result, "error": self.error,
                "created": self.created, "started": self.started, "finished": self.finished,
                "seq": self._seq,
            }
            if include_events:
                out["events"] = [{"seq": s, "type": t, **d}
                                 for s, t, d in self._events if s > since]
            return out

    def cancel(self) -> None:
        self.cancel_requested = True
        self._emit("log", {"line": "запрошена отмена — остановлюсь после текущего шага"})


# --------------------------------------------------------------------------- реестр

_JOBS: "OrderedDict[str, Job]" = OrderedDict()
_LOCK = threading.RLock()


def _prune() -> None:
    """Убрать старые завершённые задания: журнал нужен свежий, а не архив."""
    now = time.time()
    for job_id, job in list(_JOBS.items()):
        if job.status in ("done", "error", "cancelled") and job.finished:
            try:
                finished = time.mktime(time.strptime(job.finished, "%Y-%m-%dT%H:%M:%S"))
            except ValueError:
                continue
            if now - finished > KEEP_SECONDS:
                _JOBS.pop(job_id, None)
    while len(_JOBS) > MAX_JOBS:
        victim = next((jid for jid, j in _JOBS.items()
                       if j.status in ("done", "error", "cancelled")), None)
        if not victim:
            break
        _JOBS.pop(victim, None)


def _run(job: Job, fn) -> None:
    job.start()
    try:
        result = fn(job)
        job.done(result if isinstance(result, dict) else {"result": result})
    except JobCancelled:
        job.cancelled()
    except SystemExit as exc:                       # так add_source сообщает об ошибке данных
        job.fail(RuntimeError(str(getattr(exc, "code", exc) or "задание прервано")))
    except BaseException as exc:                    # noqa: BLE001 — падение фиксируем в задании
        job.log(traceback.format_exc(limit=6))
        job.fail(exc)


def submit(kind: str, title: str, fn, meta: dict | None = None) -> Job:
    """Запустить задание в фоне. `fn(job)` получает объект с прогрессом и отменой."""
    job = Job(kind, title, meta)
    with _LOCK:
        _prune()
        _JOBS[job.id] = job
    threading.Thread(target=_run, args=(job, fn), name=f"job-{kind}", daemon=True).start()
    return job


def get(job_id: str) -> Job | None:
    with _LOCK:
        return _JOBS.get(str(job_id or ""))


def list_jobs(limit: int = 20) -> list[dict]:
    with _LOCK:
        jobs = list(_JOBS.values())[-limit:]
    return [j.snapshot(include_events=False) for j in reversed(jobs)]


def cancel(job_id: str) -> bool:
    job = get(job_id)
    if not job or job.status not in ("pending", "running"):
        return False
    job.cancel()
    return True


def active() -> list[dict]:
    with _LOCK:
        return [j.snapshot(include_events=False) for j in _JOBS.values()
                if j.status in ("pending", "running")]


class JobStream:
    """Подмена stdout на время задания: печать add_source/чанкера попадает в журнал."""

    def __init__(self, job: Job, echo=None):
        self.job = job
        self.echo = echo
        self._buf = ""

    def write(self, text: str) -> int:
        self._buf += text
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            if line.strip():
                self.job.log(line)
                if self.echo:
                    try:
                        self.echo.write(line + "\n")
                    except Exception:               # noqa: BLE001
                        pass
        return len(text)

    def flush(self) -> None:
        if self._buf.strip():
            self.job.log(self._buf)
            self._buf = ""

    def isatty(self) -> bool:
        return False
