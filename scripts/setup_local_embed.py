# -*- coding: utf-8 -*-
"""Скачать локальную модель эмбеддингов (bge-m3, ONNX) для работы без API.

    python scripts/setup_local_embed.py                 # в каталог из профиля
    python scripts/setup_local_embed.py --dir D:/models/bge-m3-onnx
    python scripts/setup_local_embed.py --repo Xenova/bge-m3 --mirror https://hf-mirror.com

Что кладётся в каталог: tokenizer.json, config.json, tokenizer_config.json,
special_tokens_map.json и одна из ONNX-моделей (int8 ~570 МБ или fp32 ~2.2 ГБ).

После скачивания в профиле:
    embeddings:
      backend: local            # или auto (api, при недоступности — локально)
      local_dir: <этот каталог>
      dim: 1024
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FILES = ("tokenizer.json", "config.json", "tokenizer_config.json", "special_tokens_map.json")
MODELS = ("onnx/model_uint8.onnx", "onnx/model_quantized.onnx", "onnx/model.onnx")


def default_dir() -> Path:
    env = os.environ.get("KB_LOCAL_EMBED_DIR")
    if env:
        return Path(env).expanduser()
    try:
        sys.path.insert(0, str(ROOT))
        from kb import project_config
        found = project_config.path_of("embeddings.local_dir")
        if found:
            return found
        return project_config.home() / "models" / "bge-m3-onnx"
    except Exception:
        return ROOT / "models" / "bge-m3-onnx"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default="", help="каталог модели (по умолчанию из профиля)")
    ap.add_argument("--repo", default="Xenova/bge-m3", help="репозиторий на HuggingFace")
    ap.add_argument("--mirror", default="", help="зеркало HF (например https://hf-mirror.com)")
    args = ap.parse_args()

    target = Path(args.dir).expanduser() if args.dir else default_dir()
    if args.mirror:
        os.environ["HF_ENDPOINT"] = args.mirror
    try:
        from huggingface_hub import hf_hub_download
    except ImportError:
        print("нужен huggingface-hub: pip install -r requirements-local-embed.txt", file=sys.stderr)
        return 2

    target.mkdir(parents=True, exist_ok=True)
    print(f"каталог модели: {target}")
    got_files, got_model = 0, False
    for name in FILES:
        dst = target / name
        if dst.exists() and dst.stat().st_size > 64:
            print(f"  уже есть: {name}")
            got_files += 1
            continue
        try:
            path = hf_hub_download(args.repo, name, cache_dir=str(target / "_hub"))
            dst.write_bytes(Path(path).read_bytes())
            print(f"  скачано: {name} ({dst.stat().st_size / 1e6:.1f} МБ)")
            got_files += 1
        except Exception as e:
            print(f"  НЕ скачалось {name}: {type(e).__name__}: {str(e)[:140]}")

    for name in MODELS:
        dst = target / Path(name).name
        if dst.exists() and dst.stat().st_size > 1024 * 1024:
            print(f"  уже есть: {dst.name} ({dst.stat().st_size / 1e6:.0f} МБ)")
            got_model = True
            break
        try:
            path = hf_hub_download(args.repo, name, cache_dir=str(target / "_hub"))
            dst.write_bytes(Path(path).read_bytes())
            print(f"  скачано: {name} ({dst.stat().st_size / 1e6:.0f} МБ)")
            got_model = True
            break
        except Exception as e:
            print(f"  вариант {name} не скачался: {type(e).__name__}: {str(e)[:100]}")

    ok = got_model and got_files >= 1
    print(f"\nитог: файлов {got_files}/{len(FILES)}, модель {'есть' if got_model else 'НЕТ'} → {target}")
    if ok:
        print("теперь в профиле: embeddings.backend = local, embeddings.local_dir = " + str(target))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
