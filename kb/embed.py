"""Эмбеддинги bge-m3: локально на CPU (ONNX) или через корпоративный провайдер.

Политика движков (два разных сценария, разная цена ошибки):

  • обычная работа — поиск, бот, TUI. Режим `auto`: локальная модель, если она
    скачана (ничего не платим, вектор запроса ~3-4 с), при её недоступности —
    API. Так поиск переживает и отсутствие интернета, и сломанную ONNX.
  • сборка индекса (`kb.build`). Режим `build_backend` (по умолчанию `api`):
    фрагментов тысячи, локальная ONNX на CPU даёт ~0.25 текста/с против ~30 у
    провайдера — разница в два порядка, поэтому сборка идёт по сети, а при
    недоступности провайдера досчитывается локальной моделью.

Режим задаётся `KB_EMBED=auto|local|api` (обычная работа) и
`KB_EMBED_BUILD=api|local` (сборка). Фолбэк работает в обе стороны: сбой
текущего движка не роняет конвейер, а переводит его на второй и пишет причину
в лог `[embed] …`.
"""
from __future__ import annotations

import contextlib
import json
import os
import sys
import time
import urllib.error
import urllib.request

import numpy as np

from . import config


def _post(path: str, payload: dict, timeout: int = 120) -> dict:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        config.API_BASE + path,
        data=body,
        headers={"Authorization": f"Bearer {config.api_key()}",
                 "Content-Type": "application/json"},
    )
    last: Exception | None = None
    attempts = int(os.environ.get("KB_HTTP_RETRIES", "4"))
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            detail = e.read()[:300].decode("utf-8", "replace")
            # провайдер жив, но перегружен/лимитирует — ждём и пробуем ещё
            if e.code in (429, 500, 502, 503, 504) and attempt < attempts - 1:
                time.sleep(2 ** attempt)
                last = RuntimeError(f"HTTP {e.code}: {detail}")
                continue
            raise RuntimeError(f"HTTP {e.code}: {detail}") from e
        except Exception as e:
            # сеть мертва (DNS/отказ соединения/таймаут) — повтор не поможет:
            # выходим сразу, чтобы офлайн-режим не ждал backoff
            if isinstance(e, (urllib.error.URLError, ConnectionError, TimeoutError, OSError)):
                reason = getattr(e, "reason", e)
                raise RuntimeError(f"провайдер недоступен: {reason}") from e
            last = e
            time.sleep(2 ** attempt)
    raise RuntimeError(f"ответ не получен: {last}")


def _mode() -> str:
    """Режим обычной работы: KB_EMBED → профиль → auto."""
    return (os.environ.get("KB_EMBED") or getattr(config, "EMBED_BACKEND", "auto")).strip().lower()


def build_backend() -> str:
    """Движок для сборки индекса: KB_EMBED_BUILD → профиль → api.

    Сборка — массовая операция: на 1700 новых фрагментов локальная ONNX тратит
    ~1.7 часа, провайдер — минуту. Поэтому по умолчанию api, а локальная
    остаётся фолбэком внутри `embed_texts`.
    """
    return (os.environ.get("KB_EMBED_BUILD")
            or getattr(config, "EMBED_BUILD_BACKEND", "api") or "api").strip().lower()


@contextlib.contextmanager
def use_backend(mode: str | None):
    """Временно переключить движок (на время сборки), вернуть прежний после.

    Нужен, чтобы сборка шла через API, даже если обычная работа настроена на
    локальную модель: `backend()` читает KB_EMBED при каждом вызове.
    """
    mode = (mode or "").strip().lower()
    if not mode:
        yield
        return
    prev = os.environ.get("KB_EMBED")
    os.environ["KB_EMBED"] = mode
    _STATE["local_failed"] = None
    try:
        yield
    finally:
        if prev is None:
            os.environ.pop("KB_EMBED", None)
        else:
            os.environ["KB_EMBED"] = prev
        _STATE["local_failed"] = None


def backend() -> str:
    """Текущий режим эмбеддингов: 'local' (ONNX на CPU) или 'api' (провайдер)."""
    mode = _mode()
    if mode in ("local", "cpu", "onnx"):
        return "local"
    if mode in ("api", "remote", "bit"):
        return "api"
    # auto: локальная уже падала в этом процессе — не тратим на неё каждый батч
    if _STATE.get("local_failed"):
        return "api"
    try:
        from . import local_embed
        return "local" if local_embed.available() else "api"
    except Exception:
        return "api"



def _embed_local(texts: list[str], batch: int | None = None) -> np.ndarray:
    from . import local_embed
    return local_embed.embed(texts, batch=batch)


_STATS: dict = {
    "vectors_local": 0,      # сколько векторов посчитала локальная ONNX
    "vectors_api": 0,        # сколько посчитал провайдер
    "seconds_local": 0.0,
    "seconds_api": 0.0,
    "cached": 0,             # сколько взято из кэша без вычисления
    "fallback_api": 0,       # локальная упала → перешли на API (сколько раз)
    "fallback_local": 0,     # API упал → досчитали локальной
}


def reset_stats() -> None:
    for k in _STATS:
        _STATS[k] = 0 if isinstance(_STATS[k], int) else 0.0


def stats() -> dict:
    return dict(_STATS)


def _warn(msg: str) -> None:
    """Причина смены движка — в stderr, чтобы попала в лог сборки/ночного прогона."""
    print(f"[embed] {msg}", file=sys.stderr, flush=True)


def embed_texts(texts: list[str], batch: int | None = None) -> np.ndarray:
    """Возвращает матрицу (n, 1024), строки L2-нормированы.

    Движок берётся из `backend()`; сбой любого движка не роняет вызов, а
    переводит его на второй (причина пишется в лог).
    """
    if not texts:
        return np.zeros((0, config.EMBED_DIM), dtype=np.float32)
    if backend() == "local":
        if _STATE.get("local_failed"):
            # явный KB_EMBED=local, но модель уже падала в этом процессе —
            # не тратим время на повторную попытку в каждом запросе
            _STATS["fallback_api"] += 1
            _warn(f"локальная bge-m3 недоступна ранее ({_STATE['local_failed']}) — считаю через API")
        else:
            t_local = time.time()
            try:
                mat = _embed_local(texts, batch=batch)
                _STATS["seconds_local"] += time.time() - t_local
                _STATS["vectors_local"] += len(texts)
                return mat
            except Exception as e:
                # локальная модель — основной движок обычной работы; если она сломана,
                # поиск должен продолжиться на API, а не упасть
                _STATE["local_failed"] = f"{type(e).__name__}: {e}"
                _STATS["fallback_api"] += 1
                _warn(f"локальная bge-m3 недоступна ({type(e).__name__}: {e}) — считаю через API")
    batch = batch or config.EMBED_BATCH
    out: list[list[float]] = []
    for i in range(0, len(texts), batch):
        part = [t[:8000] for t in texts[i:i + batch]]
        t_api = time.time()
        try:
            data = _post("/embeddings", {"model": config.EMBED_MODEL, "input": part})
        except Exception as e:
            # провайдер недоступен (нет сети/квота) — досчитываем локальной моделью,
            # иначе ночной конвейер встанет на массовой индексации
            try:
                mat_local = _embed_local(part, batch=batch)
                out.extend(mat_local.tolist())
                _STATE["local_failed"] = None
                _STATS["fallback_local"] += 1
                _STATS["seconds_local"] += time.time() - t_api
                _STATS["vectors_local"] += len(part)
                _warn(f"API эмбеддингов недоступен ({type(e).__name__}: {e}) — "
                      f"досчитываю локальной bge-m3 ({len(part)} шт.)")
                continue
            except Exception as e2:
                _STATE["local_failed"] = f"{type(e2).__name__}: {e2}"
                raise RuntimeError(f"эмбеддинги: API ({type(e).__name__}) и локально "
                                   f"({type(e2).__name__}) недоступны") from e
        items = sorted(data["data"], key=lambda d: d["index"])
        out.extend(item["embedding"] for item in items)
        _STATS["seconds_api"] += time.time() - t_api
        _STATS["vectors_api"] += len(part)
    mat = np.asarray(out, dtype=np.float32)
    norms = np.linalg.norm(mat, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return mat / norms


def embed_one(text: str) -> np.ndarray:
    return embed_texts([text])[0]


_STATE: dict = {"local_failed": None}   # причина локального сбоя (для диагностики)


def local_status() -> dict:
    """Состояние локального эмбеддера — для /offline и диагностики."""
    try:
        from . import local_embed
        info = local_embed.info()
    except Exception as e:
        info = {"available": False, "error": f"{type(e).__name__}: {e}"}
    info["backend"] = backend()
    info["last_local_error"] = _STATE.get("local_failed")
    return info


def status_light() -> dict:
    """Движок и причина сбоя — БЕЗ инициализации локальной модели (~7 с).

    `local_status()` тянет `local_embed.info()` → `_load()`, то есть грузит ONNX-модель.
    Для машинного вывода CLI это недопустимо: в режиме `api` такой «диагностический»
    вызов съедает весь выигрыш по времени. В режиме `auto` фактический движок станет
    известен только после первого эмбеддинга — здесь отдаётся `auto`.
    """
    mode = (os.environ.get("KB_EMBED") or getattr(config, "EMBED_BACKEND", "auto")).lower()
    if mode in ("local", "cpu", "onnx"):
        backend_name = "local"
    elif mode in ("api", "remote", "bit"):
        backend_name = "api"
    else:
        backend_name = "auto"
    return {"backend": backend_name, "build_backend": build_backend(),
            "last_local_error": _STATE.get("local_failed")}


def _key(text: str) -> str:
    """Ключ кэша — md5 нормализованного текста, без префикса движка.

    Векторы bge-m3 от API и от локального ONNX лежат в одном пространстве
    (квантование int8 даёт расхождение в пределах ~2 %, косинус 0.98+), а размерность
    и L2-нормализация совпадают. Общий кэш избавляет от пересчёта тысяч текстов
    при переключении backend'а (`EMBED_BACKEND`), которое раньше обнуляло кэш.
    """
    import hashlib
    return hashlib.md5(text.strip().lower().encode("utf-8")).hexdigest()



def embed_texts_cached(texts: list[str], batch: int | None = None) -> np.ndarray:
    """Эмбеддинги с кэшем в базе: считается только то, чего ещё нет.

    Экономит не отклик (там доминирует модель), а повторную сборку индекса
    и работу при недоступности провайдера эмбеддингов.
    """
    from . import store
    if not texts:
        return np.zeros((0, 1024), dtype=np.float32)
    con = store.connect()          # connect() сам доводит схему (init_schema — раз за процесс),
                                    # повторный executescript здесь стоил ~1,5 с на каждый запрос
    keys = [_key(t) for t in texts]
    cached = store.get_embeddings(con, list(set(keys)))

    # совместимость с записями под префиксом движка (`local:`/`api:`): пока ключ
    # содержал движок, кэш разделился на три набора. Читаем все, предпочитая
    # вектор текущего backend'а, — иначе переключение EMBED_BACKEND считало бы заново
    # весь корпус (так письма ушли в пересчёт на 4986 чанков).
    missing = [k for k in set(keys) if k not in cached]
    if missing:
        own = backend()
        for pref in (own, "api" if own == "local" else "local"):
            q = {f"{pref}:{k}": k for k in missing if k not in cached}
            if not q:
                break
            old = store.get_embeddings(con, list(q))
            for ak, vec in old.items():
                cached[q[ak]] = vec

    # отметка использования: по last_used сборщик мусора решает, что удалять
    store.touch_embeddings(con, list(cached))

    todo, todo_idx = [], []
    for i, (key, text) in enumerate(zip(keys, texts)):
        if key not in cached:
            todo.append(text)
            todo_idx.append(i)
    _STATS["cached"] += len(texts) - len(todo)

    fresh: dict[str, np.ndarray] = {}
    if todo:
        # массовый досчёт — самое дорогое место сборки: по числу новых векторов
        # видно, уложится она в минуту (API) или в часы (локальная ONNX на CPU)
        if len(todo) >= 200:
            rate = "~30 текстов/с" if backend() == "api" else "~0.25 текста/с"
            _warn(f"новых векторов {len(todo)} из {len(texts)}, движок {backend()} ({rate})")
        # ПРАВИЛО: массовый расчёт всегда через провайдера. Локальная ONNX на CPU даёт
        # 0,3–1 текст/с (9900 векторов — часы), API той же bge-m3 — 12–16 текст/с,
        # векторы совпадают (косинус 1.0). Флаг per-call, поэтому не зависит от того,
        # как настроена обычная работа поиска.
        with use_backend(build_backend() if len(todo) >= 200 else None):
            mat = embed_texts(todo, batch=batch)
        pairs = []
        for idx, vec in zip(todo_idx, mat):
            fresh[keys[idx]] = vec
            pairs.append((keys[idx], vec))
        store.put_embeddings(con, pairs)
    con.close()

    out = np.zeros((len(texts), 1024), dtype=np.float32)
    for i, key in enumerate(keys):
        vec = cached.get(key)
        out[i] = vec if vec is not None else fresh[key]
    return out


def embed_one_cached(text: str) -> np.ndarray:
    return embed_texts_cached([text])[0]


def chat(messages: list[dict], model: str | None = None, max_tokens: int = 4000,
         temperature: float = 0.2) -> dict:
    """Вызов chat/completions. Возвращает dict с content, usage, cost."""
    payload = {
        "model": model or config.CHAT_MODEL,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
    }
    data = _post("/chat/completions", payload, timeout=300)
    choice = data["choices"][0]["message"]
    usage = data.get("usage", {})
    if usage.get("completion_tokens") and usage.get("completion_tokens") >= max_tokens * 0.98:
        usage["truncated"] = True
    return {"content": choice.get("content") or "", "usage": usage,
            "model": data.get("model", payload["model"])}
