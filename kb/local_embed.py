# -*- coding: utf-8 -*-
"""Локальный эмбеддинг BAAI/bge-m3 (ONNX, CPU) — работает без интернета.

Зачем: векторный поиск должен переживать отсутствие доступа к
ИИ-провайдеру. Модель — та же bge-m3 (1024 измерения), что и в API, поэтому
пространства признаков совместимы: индекс, посчитанный через API, продолжает
работать с локальными векторами запроса (и наоборот).

Устройство:
  • onnxruntime CPUExecutionProvider (уже стоит в venv Hermes), int8-модель;
  • токенизатор — tokenizers.Tokenizer из tokenizer.json (fast, без transformers);
  • пулинг — CLS (bge-m3 обучен на CLS-пулинге; mean pooling даёт хуже);
  • L2-нормализация, как в API.

Модель ставится `scripts/setup_local_bge.py` в каталог `embeddings.local_dir` профиля
(переопределяется KB_LOCAL_EMBED_DIR).
"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

import numpy as np

def _model_dir() -> Path:
    """Каталог ONNX-модели: env → профиль (embeddings.local_dir) → KB_HOME/models."""
    env = os.environ.get("KB_LOCAL_EMBED_DIR")
    if env:
        return Path(env).expanduser()
    try:
        from . import project_config
        found = project_config.path_of("embeddings.local_dir")
        if found:
            return found
        return project_config.home() / "models" / "bge-m3-onnx"
    except Exception:
        return Path.home() / "kb-models" / "bge-m3-onnx"


MODEL_DIR = _model_dir()
MAX_LEN = int(os.environ.get("KB_LOCAL_MAX_LEN", "512"))
BATCH = int(os.environ.get("KB_LOCAL_BATCH", "8"))
THREADS = int(os.environ.get("KB_LOCAL_THREADS", "4"))
POOLING = os.environ.get("KB_LOCAL_POOLING", "cls")  # cls | mean

_lock = threading.Lock()
_state: dict = {}


class LocalEmbeddingUnavailable(RuntimeError):
    pass


def _model_path() -> Path:
    for name in ("model_uint8.onnx", "model_quantized.onnx", "model_int8.onnx", "model.onnx"):
        p = MODEL_DIR / name
        if p.exists() and p.stat().st_size > 1024:
            return p
    raise LocalEmbeddingUnavailable(
        f"нет файла модели в {MODEL_DIR} — запустите scripts/setup_local_bge.py")


def _load() -> dict:
    """Ленивая загрузка сессии и токенизатора (одна на процесс)."""
    with _lock:
        if _state:
            return _state
        try:
            import onnxruntime as ort
            from tokenizers import Tokenizer
        except ImportError as e:  # pragma: no cover
            raise LocalEmbeddingUnavailable(f"нет onnxruntime/tokenizers: {e}") from e

        path = _model_path()
        tok_file = MODEL_DIR / "tokenizer.json"
        if not tok_file.exists():
            raise LocalEmbeddingUnavailable(f"нет tokenizer.json в {MODEL_DIR}")

        so = ort.SessionOptions()
        so.intra_op_num_threads = THREADS
        so.inter_op_num_threads = 1
        so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        sess = ort.InferenceSession(str(path), sess_options=so,
                                    providers=["CPUExecutionProvider"])

        tok = Tokenizer.from_file(str(tok_file))
        tok.enable_truncation(max_length=MAX_LEN)
        tok.enable_padding(pad_id=0, pad_token="<pad>", length=None)

        inputs = [i.name for i in sess.get_inputs()]
        _state.update({
            "sess": sess, "tok": tok, "inputs": inputs,
            "output": sess.get_outputs()[0].name, "dim": None, "model": path.name,
            "load_ms": None,
        })
        return _state


_count_tok = None


def count_tokens(text: str) -> int:
    """Число токенов БЕЗ усечения (в самой модели truncation=MAX_LEN включён)."""
    global _count_tok
    if _count_tok is None:
        from tokenizers import Tokenizer
        _count_tok = Tokenizer.from_file(str(MODEL_DIR / "tokenizer.json"))
    return len(_count_tok.encode(text, add_special_tokens=True).ids)


def available() -> bool:
    try:
        _load()
        return True
    except Exception:
        return False


def _encode(batch: list[str]) -> np.ndarray:
    st = _load()
    encs = st["tok"].encode_batch(batch)
    ids = np.array([e.ids for e in encs], dtype=np.int64)
    mask = np.array([e.attention_mask for e in encs], dtype=np.int64)
    feeds = {"input_ids": ids, "attention_mask": mask}
    if "token_type_ids" in st["inputs"]:
        feeds["token_type_ids"] = np.zeros_like(ids)
    feeds = {k: v for k, v in feeds.items() if k in st["inputs"]}
    hidden = st["sess"].run(None, feeds)[0]      # (batch, seq, 1024)
    if POOLING == "mean":
        m = mask[..., None].astype(np.float32)
        vec = (hidden * m).sum(axis=1) / np.clip(m.sum(axis=1), 1e-6, None)
    else:
        vec = hidden[:, 0]                       # CLS — как в bge-m3
    norm = np.linalg.norm(vec, axis=1, keepdims=True)
    return (vec / np.clip(norm, 1e-12, None)).astype(np.float32)


def embed(texts: list[str], batch: int | None = None) -> np.ndarray:
    """Векторы для списка текстов, L2-нормированные (cosine = dot)."""
    texts = [("" if t is None else str(t)) for t in texts]
    if not texts:
        return np.zeros((0, 1024), dtype=np.float32)
    bs = max(1, batch or BATCH)
    out = []
    for i in range(0, len(texts), bs):
        chunk = texts[i:i + bs]
        vec = _encode([t if t.strip() else "пусто" for t in chunk])
        out.append(vec)
    st = _state or _load()
    st["dim"] = out[0].shape[1] if out else None
    return np.vstack(out)


def embed_one(text: str) -> np.ndarray:
    return embed([text])[0]


def info() -> dict:
    try:
        st = _load()
        return {"available": True, "model": st["model"], "dir": str(MODEL_DIR),
                "dim": st["dim"], "threads": THREADS, "max_len": MAX_LEN, "pooling": POOLING}
    except Exception as e:
        return {"available": False, "dir": str(MODEL_DIR), "error": f"{type(e).__name__}: {e}"}


if __name__ == "__main__":
    import sys
    texts = sys.argv[1:] or ["проверка локального эмбеддинга", "складской учёт назначений"]
    t0 = time.perf_counter()
    vec = embed(texts)
    dt = time.perf_counter() - t0
    print(f"векторов: {len(vec)}, размерность: {vec.shape[1]}, время: {dt:.2f} c "
          f"({len(vec) / dt:.2f} текстов/с)")
    print("нормы:", [round(float(np.linalg.norm(v)), 4) for v in vec])
    print("сходство текстов:", float(np.dot(vec[0], vec[1])) if len(vec) > 1 else "—")
