# -*- coding: utf-8 -*-
"""Инкрементальная досборка корпуса в готовый индекс — без reset() всей базы.

Зачем: `kb.build` пересобирает ВСЁ (drop + вставка 32 тыс. чанков, лемматизация, FTS)
и на добавление одного документа тратит минуты, а при живом боте оставляет окно без
`chunks`. Здесь добавляются только строки одного корпуса: вставка чанков, эмбеддинги
(кэш считает лишь новые тексты), дописывание `vectors.npy`, rebuild FTS.

Запуск:
    python -m kb.add_source pmi                # добавить новый корпус
    python -m kb.add_source pmi --replace      # переиздать корпус (новая версия книги)
    python -m kb.add_source pmi --dry-run      # показать, что будет сделано
    python -m kb.add_source --compact          # уплотнить векторы/идентификаторы

Раскладка корпуса — `kb/data/raw/<корпус>/*.jsonl` (как у остальных ингестов).
Загрузчик берётся из `make_episodes`, для неизвестного корпуса — общий JSONL-загрузчик.

Соответствие «id чанка ↔ строка vectors.npy» (строка = id-1) сохраняется: новые строки
вставляются с бо́льшими id, векторы дописываются в конец. При `--replace` старые строки
удаляются ПОСЛЕ вставки, поэтому новые id остаются максимумом; на месте старых в матрице
остаются неиспользуемые строки (сироты) — их убирает `--compact` либо полный `build`.
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import numpy as np

from . import config, embed, lockfile, make_episodes, store, textutil

# корпус -> (загрузчик make_episodes, source, origin по умолчанию)
KNOWN = {
    "pmi": ("load_pmi", "pmi", "ПМИ (сквозной пример)"),
    "project": ("load_project", None, None),
    "xlsx": ("load_xlsx", None, None),
    "confluence": ("load_confluence", None, None),
    "mail": ("load_mail", None, None),
    "meetings": ("load_meetings", None, None),
}


def raw_dir(corpus: str) -> Path:
    return config.KB_DIR / "raw" / corpus


def load_episodes(corpus: str) -> list[dict]:
    """Эпизоды корпуса из raw-выгрузки (тот же загрузчик, что в ночной сборке)."""
    directory = raw_dir(corpus)
    if not directory.exists():
        raise SystemExit(f"нет каталога выгрузки: {directory}")
    files = sorted(directory.glob("*.jsonl"))
    if not files:
        raise SystemExit(f"в {directory} нет *.jsonl")
    spec = KNOWN.get(corpus)
    rows: list[dict] = []
    if spec and hasattr(make_episodes, spec[0]):
        loader = getattr(make_episodes, spec[0])
        for path in files:
            rows.extend(loader(path))
        return rows
    for path in files:                      # общий формат: doc_id/doc_title/text/...
        rows.extend(_load_generic(path, corpus))
    return rows


def _load_generic(path: Path, corpus: str) -> list[dict]:
    rows = []
    with path.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            text = (r.get("text") or "").strip()
            if not text:
                continue
            rows.append({
                "doc_id": r.get("doc_id") or path.stem,
                "doc_title": (r.get("doc_title") or path.stem)[:180],
                "date_from": r.get("date_from"),
                "from_msg": r.get("from_msg"),
                "to_msg": r.get("to_msg"),
                "text": text,
                "chunk_no": r.get("chunk_no") or 0,
                "fr_codes": r.get("fr_codes") or "",
                "ft_codes": r.get("ft_codes") or "",
                "chtz": r.get("chtz"),
                "author": r.get("author"),
                "source": r.get("source") or corpus,
                "origin": r.get("origin") or corpus,
                "file": r.get("file"),
                "sheet": r.get("sheet"),
                "step": r.get("step"),
            })
    return rows


def chunk_rows(eps: list[dict]) -> list[dict]:
    """Эпизоды -> строки таблицы chunks (та же схема полей, что в build)."""
    from . import build as _build      # локально: build тянет тяжёлые модули, цикл не нужен

    rows = []
    for e in eps:
        text = textutil.normalize(e["text"])
        source = e.get("source") or "?"
        origin = e.get("origin") or source
        enriched = (_build._enrich(source, e, text) if source == "pmi" else {})
        rows.append({
            "source": source,
            "doc_id": e["doc_id"],
            "doc_title": e.get("doc_title"),
            "page": e.get("page"),
            "chunk_no": e.get("chunk_no") or 0,
            "chars": len(text),
            "text": text,
            "text_lemma": textutil.lemmatize(text),
            "chtz": enriched.get("chtz") or e.get("chtz"),
            "bp_code": enriched.get("bp_code") or e.get("bp_code"),
            "bp_codes": enriched.get("bp_codes"),
            "bp_name": enriched.get("bp_name") or e.get("bp_name"),
            "codes": enriched.get("codes"),
            "ft_codes": enriched.get("ft_codes") or e.get("ft_codes") or "",
            "fr_codes": enriched.get("fr_codes") or e.get("fr_codes") or "",
            "fr_title": enriched.get("fr_title") or e.get("fr_title"),
            "author": e.get("author"),
            "origin": origin,
            "search_lc": " ".join(filter(None, [
                e.get("doc_title") or "", e.get("author") or "", origin])).lower(),
            "meta_json": json.dumps({
                "doc_id": e.get("doc_id"), "doc_title": e.get("doc_title"),
                "date_from": e.get("date_from"), "file": e.get("file"),
                "sheet": e.get("sheet"), "step": e.get("step"),
                "from": e.get("from_msg"), "to": e.get("to_msg"),
            }, ensure_ascii=False),
        })
    return rows


def existing_keys(con, source: str) -> set[tuple]:
    return {(r["doc_id"], r["chunk_no"]) for r in con.execute(
        "SELECT doc_id, chunk_no FROM chunks WHERE source = ?", (source,))}


def add(corpus: str, *, replace: bool = False, dry_run: bool = False,
        limit: int = 0) -> dict:
    if dry_run:                      # план без записи — замок не нужен
        return _add_locked(corpus, replace=replace, dry_run=True, limit=limit)
    with lockfile.index_lock(f"add_source {corpus}"):
        return _add_locked(corpus, replace=replace, dry_run=False, limit=limit)


def _add_locked(corpus: str, *, replace: bool = False, dry_run: bool = False,
                limit: int = 0) -> dict:
    t0 = time.time()
    eps = load_episodes(corpus)
    if limit:
        eps = eps[:limit]
    if not eps:
        raise SystemExit("эпизодов нет — проверить raw-выгрузку")

    con = store.connect()
    store.init_schema(con)
    source = eps[0].get("source") or corpus
    same_source = [e for e in eps if (e.get("source") or corpus) == source]
    if len(same_source) != len(eps):
        print(f"внимание: в корпусе несколько source ({sorted({e.get('source') for e in eps})}); "
              f"беру '{source}' ({len(same_source)} из {len(eps)})")
    rows = chunk_rows(same_source)

    have = existing_keys(con, source)
    fresh = [r for r in rows if (r["doc_id"], r["chunk_no"]) not in have]
    skipped = len(rows) - len(fresh)
    old_count = con.execute("SELECT COUNT(*) FROM chunks WHERE source = ?",
                            (source,)).fetchone()[0]
    print(f"корпус '{source}': в выгрузке {len(rows)}, уже в базе {old_count}, "
          f"к добавлению {len(fresh)}, пропущено дублей {skipped}"
          + (", режим replace" if replace else ""))
    if not fresh and not (replace and old_count):
        print("добавлять нечего")
        con.close()
        return {"added": 0, "removed": 0, "seconds": 0}
    if dry_run:
        for r in fresh[:3]:
            print(f"  · {r['doc_title'][:90]} | {r['chars']} симв.")
        con.close()
        return {"dry_run": True, "would_add": len(fresh), "would_remove": old_count if replace else 0}

    max_id = con.execute("SELECT MAX(id) FROM chunks").fetchone()[0] or 0
    if fresh:
        store.insert_chunks(con, fresh)     # id продолжают нумерацию: max_id+1 …
        first_id = con.execute("SELECT MIN(id) FROM chunks WHERE id > ?",
                               (max_id,)).fetchone()[0]
        got = con.execute("SELECT COUNT(*) FROM chunks WHERE id > ?", (max_id,)).fetchone()[0]
        if got != len(fresh) or first_id != max_id + 1:
            # конкурентная вставка или сбой — откатываем свои строки, чтобы не портить матрицу
            con.execute("DELETE FROM chunks WHERE id > ?", (max_id,))
            con.commit()
            con.close()
            raise SystemExit(f"вставка не сошлась с нумерацией (ждали {len(fresh)} с "
                             f"{max_id + 1}, получили {got} с {first_id}) — откатил")
    else:
        first_id, got = max_id + 1, 0

    # векторы: считаются только новые тексты (кэш), затем дописываются по позиции id-1
    vecs = None
    if fresh:
        vecs = embed.embed_texts_cached([r["text"] for r in fresh])
        norms = np.linalg.norm(vecs, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        vecs = vecs / norms
    old_mat = np.load(config.VEC_PATH) if Path(config.VEC_PATH).exists() else None
    dim = int(vecs.shape[1]) if vecs is not None else (
        int(old_mat.shape[1]) if old_mat is not None else 1024)
    if old_mat is not None and old_mat.shape[1] != dim:
        con.close()
        raise SystemExit(f"размерность не совпадает: матрица {old_mat.shape[1]}, "
                         f"модель {dim} — нужен полный build")
    need = max(first_id - 1 + len(fresh), max_id,
               len(old_mat) if old_mat is not None else 0)
    canvas = np.zeros((need, dim), dtype=np.float32)
    if old_mat is not None:
        canvas[:len(old_mat)] = old_mat
    if vecs is not None:
        canvas[first_id - 1:first_id - 1 + len(fresh)] = vecs
    store.save_vectors(canvas)

    removed = 0
    if replace and old_count:
        cur = con.execute(
            "DELETE FROM chunks WHERE source = ? AND id <= ?", (source, max_id)).rowcount
        removed = cur
        con.commit()

    store.rebuild_fts(con)
    total = con.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    store.set_meta(con, chunks=total, vectors=int(canvas.shape[0]), dim=dim,
                   embed_model=config.EMBED_MODEL,
                   built_at=time.strftime("%Y-%m-%dT%H:%M:%S"),
                   last_add=f"{source}: +{len(fresh)} -{removed}")
    con.close()
    out = {"source": source, "added": len(fresh), "removed": removed, "chunks": total,
           "seconds": round(time.time() - t0, 1)}
    print(f"готово: +{len(fresh)} чанков, -{removed}, в базе {total}, "
          f"векторов {canvas.shape[0]}, {out['seconds']} с")
    return out


def compact(dry_run: bool = False) -> dict:
    """Уплотнение: убрать «сиротские» строки матрицы и дыры в id (после replace).

    Полный build тоже это делает, но он пересчитывает лемматизацию и FTS для всего корпуса.
    Здесь берутся текущие id по порядку, матрица перестраивается по ним, id перенумеровываются.
    """
    if dry_run:
        return _compact_locked(dry_run=True)
    with lockfile.index_lock("compact"):
        return _compact_locked(dry_run=False)


def _compact_locked(dry_run: bool = False) -> dict:
    t0 = time.time()
    con = store.connect()
    ids = [r["id"] for r in con.execute("SELECT id FROM chunks ORDER BY id")]
    if not ids:
        con.close()
        raise SystemExit("база пуста")
    mat = store.load_vectors() if Path(config.VEC_PATH).exists() else None
    if mat is None:
        con.close()
        raise SystemExit("нет файла векторов — нужен полный build")
    if int(mat.shape[0]) < max(ids):
        con.close()
        raise SystemExit(f"матрица короче последнего id: {mat.shape[0]} < {max(ids)} — нужен build")
    holes = max(ids) - len(ids)
    print(f"чанков {len(ids)}, последний id {max(ids)}, дыр/сирот {holes}")
    if holes <= 0 or dry_run:
        print("уплотнение не требуется" if holes <= 0 else "dry-run: изменения не применены")
        con.close()
        return {"compact": False, "seconds": round(time.time() - t0, 1)}

    new_mat = np.asarray(mat[[i - 1 for i in ids]], dtype=np.float32)
    pairs = [(new_id, old_id) for new_id, old_id in enumerate(ids, start=1)]
    # id — PRIMARY KEY: сначала уводим в отрицательные, потом ставим новые (иначе конфликты)
    con.execute("UPDATE chunks SET id = -id")
    con.commit()
    con.executemany("UPDATE chunks SET id = ? WHERE id = ?",
                    [(new, -old) for new, old in pairs])
    con.commit()
    store.save_vectors(new_mat)
    store.rebuild_fts(con)
    store.set_meta(con, chunks=len(ids), vectors=int(new_mat.shape[0]),
                   built_at=time.strftime("%Y-%m-%dT%H:%M:%S"), compacted=True)
    con.close()
    out = {"compact": True, "chunks": len(ids), "seconds": round(time.time() - t0, 1)}
    print(f"уплотнено: {len(ids)} чанков, матрица {new_mat.shape}, {out['seconds']} с")
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="add_source")
    ap.add_argument("corpus", nargs="?", help="имя каталога в kb/data/raw (pmi, project, …)")
    ap.add_argument("--replace", action="store_true", help="переиздать корпус (новая версия книги)")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--compact", action="store_true", help="уплотнить матрицу и id")
    ap.add_argument("--limit", type=int, default=0, help="ограничить число эпизодов")
    args = ap.parse_args(argv)
    if args.compact:
        return 0 if compact(dry_run=args.dry_run) else 1
    if not args.corpus:
        ap.error("укажите корпус: pmi, project, xlsx, confluence, mail, meetings")
    add(args.corpus, replace=args.replace, dry_run=args.dry_run, limit=args.limit)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
