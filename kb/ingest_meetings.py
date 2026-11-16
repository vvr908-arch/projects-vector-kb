"""Ингест расшифровок встреч: БИТ.Линк, старые демонстрации, Q&A.

Пишет JSONL: kb/data/raw/meetings/<источник>.jsonl
Формат записи: встреча -> сегменты с таймкодами -> чанки по ~1400 символов.

Источники задаются профилем проекта (sources.meetings.sources) — список пар
{path, kind}, где kind:
- bitlink_segments — JSON с сегментами [start, end, text] (приоритетный)
- bitlink_full     — полный текст встречи с шапкой (дата/длительность)
- modeling_demo    — расшифровки демонстраций
- qa               — вопросы-ответы
Файлы .txt ищутся рекурсивно; встречи, уже взятые из segments, не дублируются.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime
from pathlib import Path

from . import config, project_config

KB = config.KB_DIR
OUT = config.RAW_DIR / "meetings"
BASE = config.BASE

_MEET = project_config.source("meetings")
ROOM_URL = _MEET.get("room_url") or ""
TC_RE = re.compile(r"\[(\d{2}:\d{2}:\d{2})(?:\.\d{3})?\s*-\s*(\d{2}:\d{2}:\d{2})(?:\.\d{3})?\]:\s*(.*?)(?=\[\d{2}:\d{2}:\d{2}|\Z)", re.S)
HEAD_RE = re.compile(r"Начало встречи:\s*([\d\-: ]+).*?Длительность встречи:\s*([\d:]+)", re.S)
FNAME_RE = re.compile(r"(\d{4}-\d{2}-\d{2})_(\d{2})-(\d{2})_(\d+)min_(\d+)p")
CHUNK = int(_MEET.get("chunk_chars") or 1400)


def chunk_segments(segments: list[tuple[str, str, str]], max_chars: int = CHUNK) -> list[dict]:
    chunks, cur, start, size = [], [], None, 0
    prev_end = None
    for start_tc, end_tc, text in segments:
        text = re.sub(r"\s+", " ", text).strip()
        if not text:
            continue
        if cur and size + len(text) > max_chars:
            chunks.append({"start": start, "end": prev_end, "text": "\n".join(cur)})
            cur, size = [], 0
        if not cur:
            start = start_tc
        cur.append(text)
        size += len(text)
        prev_end = end_tc
    if cur:
        chunks.append({"start": start, "end": prev_end, "text": "\n".join(cur)})
    return chunks


def from_segments_json(path: Path) -> list[dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    rows = []
    for meeting_id, segs in data.items():
        m = FNAME_RE.search(meeting_id)
        date = m.group(1) if m else None
        duration = f"{m.group(4)} мин" if m else None
        participants = f"{m.group(5)} участников" if m else None
        segments = [(s[0], s[1], s[2]) for s in segs if len(s) >= 3]
        for i, ch in enumerate(chunk_segments(segments)):
            rows.append({
                "meeting_id": meeting_id, "date": date, "duration": duration,
                "participants": participants, "start": ch["start"], "end": ch["end"],
                "text": ch["text"], "source": "bitlink", "source_file": path.name,
                "record_url": ROOM_URL, "chunk_no": i,
            })
    return rows


def from_full_txt(path: Path) -> list[dict]:
    text = path.read_text(encoding="utf-8", errors="replace")
    head = HEAD_RE.search(text[:2000])
    date = head.group(1).strip()[:10] if head else None
    duration = head.group(2) if head else None
    segs = [(m.group(1), m.group(2), m.group(3)) for m in TC_RE.finditer(text)]
    if not segs:
        segs = [("00:00:00", "00:00:00", text)]
    rows = []
    for i, ch in enumerate(chunk_segments(segs)):
        rows.append({
            "meeting_id": path.stem.replace("_full", ""), "date": date, "duration": duration,
            "participants": None, "start": ch["start"], "end": ch["end"], "text": ch["text"],
            "source": "bitlink", "source_file": path.name, "record_url": ROOM_URL, "chunk_no": i,
        })
    return rows


def from_plain_txt(path: Path, source: str) -> list[dict]:
    text = path.read_text(encoding="utf-8", errors="replace")
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) < 200:
        return []
    m = re.search(r"(\d{4}[-_]\d{2}[-_]\d{2})", path.name)
    date = m.group(1).replace("_", "-") if m else None
    rows = []
    for i in range(0, len(text), CHUNK):
        part = text[i:i + CHUNK]
        rows.append({
            "meeting_id": path.stem, "date": date, "duration": None, "participants": None,
            "start": None, "end": None, "text": part, "source": source,
            "source_file": path.name, "record_url": None, "chunk_no": i // CHUNK,
        })
    return rows


def _resolve(raw: str) -> Path:
    path = Path(str(raw or "")).expanduser()
    return path if path.is_absolute() else (BASE / path)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="ingest_meetings")
    ap.add_argument("--out-dir", default=str(OUT))
    args = ap.parse_args(argv)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    conf = project_config.source("meetings")
    configured = conf.get("sources") or []
    if not configured:
        print("в профиле нет sources.meetings.sources — нечего собирать "
              "(укажите [{path: transcripts, kind: bitlink_full}])", file=sys.stderr)
        return 2

    batches: list[tuple[str, list[dict]]] = []
    seen_ids: set[str] = set()

    for item in configured:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind") or "bitlink_full")
        path = _resolve(str(item.get("path") or ""))
        if not path.exists():
            print(f"  пропуск ({kind}): нет пути {path}", file=sys.stderr)
            continue

        if kind == "bitlink_segments":
            rows = from_segments_json(path)
            seen_ids |= {r["meeting_id"] for r in rows}
            batches.append((kind, rows))
            continue

        files = sorted(path.rglob("*.txt")) if path.is_dir() else [path]
        files = [p for p in files if not p.name.startswith("_")]
        if kind == "bitlink_full":
            # в каталоге БИТ.Линка лежат пары «X.txt» и «X_full.txt»: берём полные версии,
            # иначе одна встреча попадёт в базу дважды (обрезок + полный текст)
            full_only = [p for p in files if p.stem.endswith("_full")]
            files = full_only or files
        elif kind == "qa":
            # Q&A обычно пишется в два файла на встречу: сырой и очищенный;
            # берём очищенные, если они есть
            clean_only = [p for p in files if p.stem.endswith("clean")]
            files = clean_only or files
        if not files:
            print(f"  пропуск ({kind}): в {path} нет .txt", file=sys.stderr)
            continue
        if kind == "bitlink_full":
            rows = [r for p in files for r in from_full_txt(p)
                    if r["meeting_id"] not in seen_ids]
        else:                                   # modeling_demo | qa | иные расшифровки
            rows = [r for p in files for r in load_safe(p, kind)
                    if r["meeting_id"] not in seen_ids]
        seen_ids |= {r["meeting_id"] for r in rows}
        batches.append((kind, rows))

    total = 0
    used: dict[str, int] = {}
    for name, rows in batches:
        if not rows:
            continue
        # имя файла = вид источника (стабильно между запусками), повторы — с номером
        used[name] = used.get(name, 0) + 1
        safe_name = re.sub(r"[^\w\-]+", "_", name, flags=re.UNICODE)[:60] or "meetings"
        if used[name] > 1:
            safe_name = f"{safe_name}_{used[name]}"
        path = out_dir / f"{safe_name}.jsonl"
        with path.open("w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        chars = sum(len(r["text"]) for r in rows)
        print(f"{safe_name}: записей {len(rows)}, символов {chars:,}, встреч "
              f"{len({r['meeting_id'] for r in rows})} -> {path.name}")
        total += len(rows)
    print(f"итого чанков встреч: {total}")
    return 0 if total else 1


def load_safe(p: Path, source: str) -> list[dict]:
    try:
        return from_plain_txt(p, source)
    except Exception as e:
        print(f"  пропуск {p.name}: {type(e).__name__}: {e}")
        return []


if __name__ == "__main__":
    raise SystemExit(main())
