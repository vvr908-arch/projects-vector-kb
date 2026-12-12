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

from . import config, embed, lockfile, make_episodes, projects, store, textutil

# корпус -> (загрузчик make_episodes, source, origin по умолчанию)
KNOWN = {
    "pmi": ("load_pmi", "pmi", "ПМИ (сквозной пример)"),
    "master": ("load_master", "master", "Мастер-файл (реестр ФР/ФТ, история)"),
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
                "page": r.get("page"),
                "fr_codes": r.get("fr_codes") or "",
                "ft_codes": r.get("ft_codes") or "",
                "chtz": r.get("chtz"),
                "author": r.get("author"),
                "source": r.get("source") or corpus,
                "origin": r.get("origin") or corpus,
                "file": r.get("file"),
                "sheet": r.get("sheet"),
                "section": r.get("section"),
                "step": r.get("step"),
                "project": r.get("project"),
                "links": r.get("links") or [],
                # поля реестра Confluence: без них построчные фрагменты, вставленные
                # через JSONL, теряют раздел, шапку таблицы и ссылки ячеек
                "space": r.get("space"), "space_name": r.get("space_name"),
                "page_id": r.get("page_id"), "page_title": r.get("page_title"),
                "section": r.get("section"), "section_path": r.get("section_path"),
                "sections": r.get("sections"), "depth": r.get("depth"),
                "date_source": r.get("date_source"), "updated": r.get("updated"),
                "url": r.get("url"), "mode": r.get("mode"), "table": r.get("table"),
                "row": r.get("row"), "header": r.get("header"), "urls": r.get("urls"),
            })
    return rows


def meta_of(e: dict, project, raw: dict | None = None, **extra) -> str:
    """Единый `meta_json` фрагмента — общий для ингеста и для полной пересборки.

    Раньше набор полей собирался в двух местах (`add_source.chunk_rows` и три места
    `build.py`), и они разъезжались: в собранной базе у чата не было вложений и
    участников, у Confluence — гиперссылок, хотя ингест их писал. Поле, добавленное
    здесь, теперь получают оба пути; второй реализации этого JSON быть не должно.

    `raw` — исходные метаданные парсера (ЧТЗ, моделирование): они сохраняются целиком,
    стандартные поля ложатся поверх, `extra` — поверх всего.
    """
    data = dict(raw or {})
    # None не затирает исходные метаданные парсера: у ЧТЗ имя файла приходит в `raw`
    # как meta['file'], а эпизод этого ключа не знает
    data.update({k: v for k, v in {
        "doc_id": e.get("doc_id"), "doc_title": e.get("doc_title"),
        "date_from": e.get("date_from"), "file": e.get("file"),
        "sheet": e.get("sheet"), "step": e.get("step"),
        "from": e.get("from_msg"), "to": e.get("to_msg"),
        # Confluence: пространство → разделы → страница. Без этих ключей чанк
        # знает только склеенный doc_title, и дерево источника не построить.
        "space": e.get("space"), "space_name": e.get("space_name"),
        "page_id": e.get("page_id"), "page_title": e.get("page_title"),
        "section": e.get("section"), "section_path": e.get("section_path"),
        "sections": e.get("sections"), "depth": e.get("depth"),
        "date_source": e.get("date_source"), "updated": e.get("updated"),
        # реестр: строка таблицы — отдельный фрагмент
        "mode": e.get("mode"), "table": e.get("table"), "row": e.get("row"),
        "header": e.get("header"), "urls": e.get("urls"),
        # почта и цепочки
        "subject": e.get("subject"), "sender": e.get("sender"),
        "sender_name": e.get("sender_name"), "to": e.get("to"), "cc": e.get("cc"),
        "folder": e.get("folder"), "conversation_id": e.get("conversation_id"),
        "forward_of": e.get("forward_of"), "kind": e.get("kind"),
        "fingerprint": e.get("fingerprint"), "msgs": e.get("msgs"),
        "url": e.get("url"),
        # метка проекта: поиск по умолчанию фильтрует по основному проекту,
        # и фрагмент без метки в выдачу не попадёт вовсе
        "project": project,
        # участники эпизода списком: фильтр «я участник» отличает присутствие
        # в разговоре от собственных реплик (author — склейка через запятую)
        "participants": e.get("participants"),
        # имена файлов эпизода: в тексте стоит метка «[файл X.docx]», а сам файл
        # должен быть в метаданных — иначе карточка показывает «вложения: нет»
        # и фильтр «с вложениями» его не видит
        "attachments": e.get("attachments"),
        # гиперссылки документа: только навигация из карточки, в поиске не участвуют
        "links": e.get("links"),
    }.items() if v is not None})
    data.update(extra)
    return json.dumps(data, ensure_ascii=False)


def chunk_rows(eps: list[dict]) -> list[dict]:
    """Эпизоды -> строки таблицы chunks (та же схема полей, что в build)."""
    from . import build as _build      # локально: build тянет тяжёлые модули, цикл не нужен

    rows = []
    for e in eps:
        text = textutil.normalize(e["text"])
        source = e.get("source") or "?"
        origin = e.get("origin") or source
        enriched = (_build._enrich(source, e, text) if source == "pmi" else {})
        # Метка проекта — как в build: без неё фильтр «только проект» (включён всегда)
        # исключает фрагмент из поиска. Досборка через add_source раньше брала только
        # e["project"], которого у Confluence/почты нет, и корпус молча выпадал из выдачи
        project = e.get("project") or projects.project_for(
            {**e, "source": source, "text": text}, source)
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
            "meta_json": meta_of(e, project),
        })
    return rows


def existing_keys(con, sources) -> set[tuple]:
    """Ключи уже вставленных фрагментов по всем source корпуса (Confluence: по пространствам)."""
    values = [s for s in (sources if isinstance(sources, (list, tuple, set)) else [sources]) if s]
    if not values:
        return set()
    marks = ",".join("?" * len(values))
    return {(r["source"], r["doc_id"], r["chunk_no"]) for r in con.execute(
        f"SELECT source, doc_id, chunk_no FROM chunks WHERE source IN ({marks})", values)}


def _notify(progress, phase: str, done: int, total: int, message: str = "") -> None:
    """Сообщить вызывающему о ходе работы. Колбэк не должен ломать сборку."""
    if not progress:
        return
    try:
        progress(phase, int(done), int(total), message)
    except Exception:                           # noqa: BLE001 — прогресс не критичен
        pass


def add(corpus: str, *, replace: bool = False, dry_run: bool = False,
        limit: int = 0, drop_source: str | list[str] = "",
        drop_docs: list[str] | tuple[str, ...] = (),
        progress=None) -> dict:
    """Добавить корпус в индекс.

    `drop_docs` — doc_id, чьи прежние фрагменты удалить после вставки: так обновляется
    отдельный документ источника без переиздания всего корпуса (веб-ингест файлов).
    `progress(phase, done, total, message)` — колбэк прогресса для веб-задания.
    """
    if dry_run:                      # план без записи — замок не нужен
        return _add_locked(corpus, replace=replace, dry_run=True, limit=limit,
                           drop_source=drop_source, drop_docs=drop_docs,
                           progress=None)
    with lockfile.index_lock(f"add_source {corpus}"):
        return _add_locked(corpus, replace=replace, dry_run=False, limit=limit,
                           drop_source=drop_source, drop_docs=drop_docs,
                           progress=progress)


def _add_locked(corpus: str, *, replace: bool = False, dry_run: bool = False,
                limit: int = 0, drop_source: str | list[str] = "",
                drop_docs: list[str] | tuple[str, ...] = (),
                progress=None) -> dict:
    t0 = time.time()
    _notify(progress, "read", 0, 1, "читаю выгрузку корпуса")
    eps = load_episodes(corpus)
    if limit:
        eps = eps[:limit]
    if not eps:
        raise SystemExit("эпизодов нет — проверить raw-выгрузку")

    con = store.connect()
    store.init_schema(con)
    # Корпус может быть разбит на несколько source (Confluence: отдельный на пространство).
    # Берём ВСЕ, иначе add_source --replace переиздал бы только первое пространство,
    # а хвост корпуса остался бы старым.
    values = sorted({(e.get("source") or corpus) for e in eps})
    if len(values) > 1:
        print(f"корпус {corpus}: источников {len(values)} "
              f"({', '.join(values[:6])}{' …' if len(values) > 6 else ''})")
    source = values[0] if len(values) == 1 else corpus
    drop = [str(s).strip() for s in
            (drop_source if isinstance(drop_source, (list, tuple, set))
             else str(drop_source or "").split(",")) if str(s).strip()]
    drop = [s for s in drop if s not in values]
    rows = chunk_rows(eps)

    have = existing_keys(con, values)
    doc_ids = [str(d) for d in drop_docs if str(d)]
    removed_docs = 0
    if doc_ids:
        # Обновлённый документ: прежние фрагменты удаляются ДО расчёта «что уже вставлено».
        # Если удалять после, изменённые чанки с теми же chunk_no попадут в дубли и
        # останутся старыми — обновление файла молча не сработает.
        smarks = ",".join("?" * len(values))
        dmarks = ",".join("?" * len(doc_ids))
        removed_docs = con.execute(
            f"DELETE FROM chunks WHERE source IN ({smarks}) AND doc_id IN ({dmarks})",
            (*values, *doc_ids)).rowcount
        con.commit()
        have = existing_keys(con, values)      # пересчёт: иначе свежие чанки сочтутся дублями
        _notify(progress, "cleanup", 0, 1,
                f"прежние фрагменты обновлённых документов: {removed_docs}")
    if replace:
        # --replace удалит ВСЕ старые строки корпуса (ниже), поэтому вставлять нужно ВСЕ:
        # иначе «свежими» окажутся только новые ключи, а неизменившиеся фрагменты
        # (3480 текстовых страниц Confluence при выносе реестров) удалятся и не вернутся
        fresh = list(rows)
    else:
        fresh = [r for r in rows if (r["source"], r["doc_id"], r["chunk_no"]) not in have]
    # Внутри одного батча ключ тоже может повториться (перекрывающиеся окна чата, части
    # одного эпизода): фильтр выше сверяется только с базой, поэтому такие повторы
    # проходили насквозь и ложились дублями. Оставляем последнее вхождение ключа.
    _seen: set[tuple] = set()
    _uniq: list[dict] = []
    for r in reversed(fresh):
        k = (r["source"], r["doc_id"], r["chunk_no"])
        if k in _seen:
            continue
        _seen.add(k)
        _uniq.append(r)
    _uniq.reverse()
    fresh = _uniq
    skipped = len(rows) - len(fresh)
    _notify(progress, "prepare", 0, max(len(fresh), 1),
            f"новых фрагментов {len(fresh)}, дублей {skipped}")
    marks = ",".join("?" * len(values))
    old_count = con.execute(f"SELECT COUNT(*) FROM chunks WHERE source IN ({marks})",
                            values).fetchone()[0]
    stale = 0
    if drop:
        dmarks = ",".join("?" * len(drop))
        stale = con.execute(f"SELECT COUNT(*) FROM chunks WHERE source IN ({dmarks})",
                            drop).fetchone()[0]
        if stale and not replace:
            print(f"внимание: в базе есть старые source {drop} ({stale} чанков) — "
                  f"без --replace они останутся и продублируют корпус")
    print(f"корпус '{source}': в выгрузке {len(rows)}, уже в базе {old_count}, "
          f"к добавлению {len(fresh)}, пропущено дублей {skipped}"
          + (", режим replace" if replace else "")
          + (f", устаревших source к удалению {stale}" if stale else ""))
    if not fresh and not (replace and old_count) and not stale:
        if removed_docs:
            # FTS — внешняя таблица по chunks: после удаления без rebuild в ней
            # остаются id, которых уже нет, и поиск отдаёт призраки.
            store.rebuild_fts(con)
            total = con.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
            store.set_meta(con, chunks=total,
                           built_at=time.strftime("%Y-%m-%dT%H:%M:%S"),
                           last_add=f"{source}: +0 -{removed_docs}")
            print(f"добавлять нечего, удалено фрагментов {removed_docs}")
            con.close()
            return {"source": source, "added": 0, "removed": 0,
                    "removed_docs": removed_docs, "chunks": total, "seconds": 0}
        print("добавлять нечего")
        con.close()
        return {"added": 0, "removed": 0, "seconds": 0}
    if dry_run:
        for r in fresh[:3]:
            print(f"  · {r['doc_title'][:90]} | {r['chars']} симв.")
        con.close()
        return {"dry_run": True, "would_add": len(fresh),
                "would_remove": (old_count if replace else 0) + (stale if replace else 0)}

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

    # векторы: считаются только новые тексты (кэш), затем дописываются по позиции id-1.
    # Батчами — чтобы веб-задание могло показать ход эмбеддинга на длинном источнике.
    vecs = None
    if fresh:
        step = max(1, int(getattr(config, "EMBED_BATCH", 32) or 32))
        parts = []
        # массовый ингест — всегда движком сборки (API): локальная ONNX на CPU
        # считает 0,3–1 текст/с, и источник на пару тысяч фрагментов повисает на часы
        with embed.use_backend(embed.build_backend()):
            for start in range(0, len(fresh), step):
                _notify(progress, "embed", start, len(fresh),
                        f"эмбеддинги {start}/{len(fresh)}")
                parts.append(embed.embed_texts_cached(
                    [r["text"] for r in fresh[start:start + step]]))
        _notify(progress, "embed", len(fresh), len(fresh),
                f"эмбеддинги {len(fresh)}/{len(fresh)}")
        vecs = np.vstack(parts)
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
            f"DELETE FROM chunks WHERE source IN ({marks}) AND id <= ?",
            (*values, max_id)).rowcount
        removed = cur
        con.commit()
    if replace and drop:
        # переименование source (Confluence: 'confluence' → 'confluence:<SPACE>'):
        # без этого в базе остаются чаики старого корпуса и корпус ищется дважды
        dmarks = ",".join("?" * len(drop))
        removed += con.execute(
            f"DELETE FROM chunks WHERE source IN ({dmarks}) AND id <= ?",
            (*drop, max_id)).rowcount
        con.commit()

    _notify(progress, "fts", 0, 1, "перестраиваю полнотекстовый индекс")
    store.rebuild_fts(con)
    # коды ФР/ФТ/ЧТЗ — в chunk_codes: без перестройки фильтр по коду не видит
    # вставленные фрагменты (после досборки Confluence 2379 чанков имели коды
    # только в колонке fr_codes, а health показывал «коды не раскрыты»)
    try:
        store.rebuild_codes(con)
    except Exception as exc:                     # индекс кодов не критичен для выдачи
        print(f"внимание: chunk_codes не перестроены ({type(exc).__name__}: {exc})")
    total = con.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    store.set_meta(con, chunks=total, vectors=int(canvas.shape[0]), dim=dim,
                   embed_model=config.EMBED_MODEL,
                   built_at=time.strftime("%Y-%m-%dT%H:%M:%S"),
                   last_add=f"{source}: +{len(fresh)} -{removed}")
    con.close()
    out = {"source": source, "added": len(fresh), "removed": removed,
           "removed_docs": removed_docs, "chunks": total,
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
    # Отображение исходного файла НУЖНО снять до записи: Windows не даёт открыть
    # на запись файл, который этот же процесс держит в mmap (OSError 22), — из-за этого
    # уплотнение падало уже после перенумерации id и оставляло матрицу «длинной»
    mat = None
    import gc
    gc.collect()
    pairs = [(new_id, old_id) for new_id, old_id in enumerate(ids, start=1)]
    # id — PRIMARY KEY: сначала уводим в отрицательные, потом ставим новые (иначе конфликты)
    con.execute("UPDATE chunks SET id = -id")
    con.commit()
    con.executemany("UPDATE chunks SET id = ? WHERE id = ?",
                    [(new, -old) for new, old in pairs])
    con.commit()
    # FTS перестраиваем ДО записи матрицы: если запись упадёт (Windows не отдаёт файл),
    # останется согласованный полнотекстовый индекс; иначе в нём живут старые rowid,
    # и поиск падает с IndexError на матрице нового размера
    store.rebuild_fts(con)
    store.save_vectors(new_mat)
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
    ap.add_argument("--drop-source", default="",
                    help="удалить чанки этих source при --replace (через запятую): "
                         "переименование корпуса, напр. confluence → confluence:SPACE")
    args = ap.parse_args(argv)
    if args.compact:
        return 0 if compact(dry_run=args.dry_run) else 1
    if not args.corpus:
        ap.error("укажите корпус: pmi, project, xlsx, confluence, mail, meetings")
    add(args.corpus, replace=args.replace, dry_run=args.dry_run, limit=args.limit,
        drop_source=args.drop_source)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
