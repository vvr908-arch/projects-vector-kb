# -*- coding: utf-8 -*-
"""Ингест локальных документов: папки с .docx/.pdf/.md/.txt/.html → фрагменты.

Это универсальный источник: он не требует внешних систем и годится, чтобы
проверить установку целиком, а также чтобы подключить к базе проектную
документацию (ТЗ, регламенты, заметки), которая просто лежит на диске.

Настройка — профиль проекта (`project.yaml`):

    sources:
      docs:
        paths: [docs, 'Проектная документация']   # пути от KB_HOME
        recursive: true
        chunk_chars: 1200
        max_chars: 1800
        extensions: [docx, pdf, md, txt, html]

Пишет JSONL: <data>/raw/docs/<slug>.jsonl (по файлу на каждый исходный документ).
Запуск: python -m kb.ingest_docs [--path ПУТЬ ...] [--limit N] [--clean]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import datetime
from pathlib import Path

from . import config, project_config, textutil
from .struct_chunk import chunk_document

DEFAULT_EXT = ("docx", "pdf", "md", "txt", "html")


def slug(name: str) -> str:
    s = re.sub(r"[^\w\-]+", "_", name, flags=re.UNICODE).strip("_")
    return s[:80] or "doc"


def _conf() -> dict:
    return project_config.source("docs")


def doc_paths(override: list[str] | None = None) -> list[Path]:
    """Каталоги (или файлы) для ингеста: аргументы → профиль."""
    raw = override if override else (_conf().get("paths") or [])
    out = []
    for item in raw:
        path = Path(str(item)).expanduser()
        if not path.is_absolute():
            path = config.BASE / path
        if path.exists():
            out.append(path)
        else:
            print(f"  пропуск (нет пути): {path}", file=sys.stderr)
    return out


def discover(roots: list[Path], extensions: list[str], recursive: bool) -> list[Path]:
    files: list[Path] = []
    exts = {e.lower().lstrip(".") for e in extensions}
    for root in roots:
        if root.is_file() and root.suffix.lower().lstrip(".") in exts:
            files.append(root)
            continue
        pattern = "**/*" if recursive else "*"
        for path in sorted(root.glob(pattern)):
            if path.is_file() and path.suffix.lower().lstrip(".") in exts:
                files.append(path)
    # одноимённые файлы в разных папках не схлопываются: ключ — полный путь
    return files


def text_of(path: Path) -> str:
    """Текст документа: docx (абзацы + таблицы), pdf (страницы), иначе как есть."""
    ext = path.suffix.lower().lstrip(".")
    if ext == "docx":
        from . import docx_struct
        blocks = docx_struct.parse_docx(path)
        parts = []
        for block in blocks:
            if not isinstance(block, dict):
                parts.append(str(block))
                continue
            if block.get("kind") == "table":
                parts.append(docx_struct._render_table(block.get("rows") or [],
                                                       block.get("has_header", True)))
            else:
                parts.append(str(block.get("text") or ""))
        return "\n\n".join(p for p in parts if p.strip())
    if ext == "pdf":
        from .doc_pipeline import pages_from_pdf
        pages = pages_from_pdf(str(path))
        parts = []
        for page in pages:
            lines = page.get("lines") or []
            block = "\n".join(str(ln.get("text") or "") if isinstance(ln, dict) else str(ln)
                              for ln in lines)
            if block.strip():
                parts.append(block)
        text = "\n\n".join(parts)
        if not text.strip():
            print(f"  {path.name}: текстового слоя нет (скан) — нужен OCR, "
                  f"см. docs/06-local-docs.md", file=sys.stderr)
        return text
    if ext in ("html", "htm"):
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(path.read_text(encoding="utf-8", errors="replace"), "html.parser")
        for tag in soup(["script", "style"]):
            tag.decompose()
        return soup.get_text("\n")
    return path.read_text(encoding="utf-8", errors="replace")


def file_date(path: Path) -> str:
    """Дата документа: из имени (2024_07_18_…), иначе mtime файла."""
    m = re.search(r"(?<!\d)(\d{4})[-_.](\d{2})[-_.](\d{2})(?!\d)", path.name)
    if m:
        try:
            return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))).strftime("%Y-%m-%d")
        except ValueError:
            pass
    return datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d")


def main(argv=None) -> int:
    conf = _conf()
    ap = argparse.ArgumentParser(prog="ingest_docs",
                                 description="Локальные документы (.docx/.pdf/.md/.txt/.html) → индекс")
    ap.add_argument("--path", action="append", default=[], help="каталог или файл (можно несколько)")
    ap.add_argument("--limit", type=int, default=0, help="файлов на запуск (0 — все)")
    ap.add_argument("--out-dir", default="")
    ap.add_argument("--clean", action="store_true", help="удалить прежнюю выгрузку raw/docs")
    args = ap.parse_args(argv)

    roots = doc_paths(args.path)
    if not roots:
        print("не задано ни одного каталога: укажите --path или sources.docs.paths в профиле",
              file=sys.stderr)
        return 2

    extensions = [str(e) for e in (conf.get("extensions") or DEFAULT_EXT)]
    files = discover(roots, extensions, bool(conf.get("recursive", True)))
    if args.limit:
        files = files[: args.limit]
    if not files:
        print(f"в указанных путях нет файлов {extensions}: {', '.join(str(r) for r in roots)}",
              file=sys.stderr)
        return 1

    out_dir = Path(args.out_dir) if args.out_dir else config.RAW_DIR / "docs"
    if args.clean and out_dir.exists():
        for old in out_dir.glob("*.jsonl"):
            old.unlink()
    out_dir.mkdir(parents=True, exist_ok=True)

    chunk_chars = int(conf.get("chunk_chars") or 1200)
    max_chars = int(conf.get("max_chars") or 1800)
    total_chunks = 0
    seen_hashes: set[str] = set()

    for path in files:
        try:
            text = textutil.normalize(text_of(path))
        except Exception as e:
            print(f"  {path.name}: не прочитан ({type(e).__name__}: {e})", file=sys.stderr)
            continue
        if len(text) < 40:
            continue
        rel = str(path.relative_to(config.BASE)) if str(path).startswith(str(config.BASE)) else path.name
        chunks = chunk_document(text, target_chars=chunk_chars, hard_max=max_chars)
        rows = []
        for i, ch in enumerate(chunks, 1):
            body = ch.get("text") if isinstance(ch, dict) else str(ch)
            body = textutil.normalize(body or "")
            if len(body) < 20:
                continue
            digest = hashlib.sha1(body.lower().encode("utf-8")).hexdigest()
            if digest in seen_hashes:        # одинаковые куски (колонтитулы, шапки) — один раз
                continue
            seen_hashes.add(digest)
            rows.append({
                "source": "doc",
                "doc_id": rel,
                "doc_title": path.stem,
                "file": rel,
                "page": (ch.get("page") if isinstance(ch, dict) else None),
                "chunk": i,
                "date": file_date(path),
                "text": body,
            })
        if not rows:
            continue
        out_path = out_dir / f"{slug(path.stem)}.jsonl"
        with out_path.open("w", encoding="utf-8") as f:
            for row in rows:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        total_chunks += len(rows)
        print(f"  {rel}: {len(rows)} фрагментов -> {out_path.name}")

    print(f"готово: файлов {len(files)}, фрагментов {total_chunks} -> {out_dir}")
    return 0 if total_chunks else 1


if __name__ == "__main__":
    raise SystemExit(main())
