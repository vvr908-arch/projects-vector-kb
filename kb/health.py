# -*- coding: utf-8 -*-
"""Контрольные проверки базы знаний: ловят сбой обновления ДО того, как он всплывёт в выдаче.

Зачем: сборка умеет «успешно» завершиться и оставить базу неполной или несогласованной —
оборванный ночной прогон (в chunks остаются только часть источников), не пересобранные
эпизоды (`episodes_all.json` старее raw), рассинхрон текста и вектора, потеря метки
проекта (фрагмент выпадает из выдачи по умолчанию), выпавшие из карточки ЧТЗ печатные
формы. Ни одна из этих поломок не даёт исключения — только тихо неверный поиск.

Проверки (FAIL — база непригодна, WARN — работать можно, но посмотреть надо):
  1. файлы индекса: БД, матрица векторов, мета сборки;
  2. объём по источникам и сравнение с базовой линией (успешный прогон) — ловит недосборку;
  3. матрица векторов: n = число чанков, размерность, нет NaN, нормированы, id без дыр;
  4. согласованность «текст ↔ вектор»: пересчёт эмбеддинга для выборки даёт ≈1 по косинусу;
  5. полнотекстовый индекс: покрывает все чанки и находит фрагменты по их же леммам;
  6. обязательные поля фрагмента непустые; коды ФР раскрыты в chunk_codes;
  7. метки проекта: у источников с `source_defaults` нет «не определено»;
  8. карточки ЧТЗ содержат объекты доработки из `chtz_base.json` (в т.ч. печатные формы);
  9. свежесть: `episodes_all.json` не старее выгрузок `raw/**/*.jsonl`;
 10. дубли (source, doc_id, chunk_no, text).

Запуск:
    python -m kb.health            # человеку: таблица проверок
    python -m kb.health --json     # машине: отчёт в stdout, код 1 при FAIL
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
from pathlib import Path

import numpy as np

from . import config, embed, project_config, store

BASE = config.BASE
BASELINE = config.KB_DIR / "health_baseline.json"
REPORT = config.KB_DIR / "health_report.json"
SHRINK_FAIL = 0.20       # падение объёма источника больше чем на 20 % — сбой сборки
SYNC_SAMPLE = 4          # сколько фрагментов пересчитывать для сверки «текст ↔ вектор»

results: list[dict] = []


def add(level: str, name: str, detail: str, value=None) -> None:
    results.append({"level": level, "check": name, "detail": detail, "value": value})


def ok(name: str, detail: str = "", value=None) -> None:
    add("OK", name, detail, value)


def warn(name: str, detail: str) -> None:
    add("WARN", name, detail)


def fail(name: str, detail: str) -> None:
    add("FAIL", name, detail)


def _con() -> sqlite3.Connection:
    con = sqlite3.connect(str(config.DB_PATH), timeout=20)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=20000")
    return con


# --- 1. файлы -----------------------------------------------------------------
def check_files() -> None:
    for label, path in (("БД", config.DB_PATH), ("векторы", config.VEC_PATH)):
        if not path.exists():
            fail("файлы", f"{label}: нет файла {path}")
            return
    age_h = (time.time() - config.DB_PATH.stat().st_mtime) / 3600
    ok("файлы", f"БД {config.DB_PATH.stat().st_size // 2**20} МБ · "
                f"векторы {config.VEC_PATH.stat().st_size // 2**20} МБ · "
                f"сборка {age_h:.1f} ч назад", round(age_h, 1))


# --- 2. объём и базовая линия --------------------------------------------------
def check_counts(con: sqlite3.Connection, rebase: bool = False) -> dict[str, int]:
    counts = {r["source"]: r["n"] for r in con.execute(
        "SELECT source, COUNT(*) n FROM chunks GROUP BY source ORDER BY n DESC")}
    total = sum(counts.values())
    if not total:
        fail("объём", "в chunks нет ни одного фрагмента")
        return counts
    base = {}
    if BASELINE.exists():
        try:
            base = (json.loads(BASELINE.read_text(encoding="utf-8")) or {}).get("counts") or {}
        except ValueError:
            base = {}
    if rebase:
        # Штатное переименование источника (confluence → confluence:<SPACE>) не потеря
        # данных, но ломает сравнение с базой: переустанавливаем базу по текущему индексу.
        save_baseline(counts)
        ok("объём", f"{total} фрагментов в {len(counts)} источниках; базовая линия обновлена",
           total)
        return counts
    problems = []
    for source, n in counts.items():
        prev = base.get(source)
        if prev and n < prev * (1 - SHRINK_FAIL):
            problems.append(f"{source}: {prev} → {n}")
    lost = [s for s in base if s not in counts]
    if problems or lost:
        fail("объём", "источники просели относительно базовой линии: "
                      + ", ".join(problems + [f"{s}: пропал" for s in lost]))
    else:
        ok("объём", f"{total} фрагментов в {len(counts)} источниках", total)
    return counts


# --- 3. матрица векторов -------------------------------------------------------
def check_vectors(con: sqlite3.Connection) -> np.ndarray | None:
    n = con.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    try:
        mat = store.load_vectors()
    except Exception as e:
        fail("векторы", f"не читается матрица: {type(e).__name__}: {e}")
        return None
    if mat.ndim != 2 or mat.shape[1] != config.EMBED_DIM:
        fail("векторы", f"форма матрицы {mat.shape}, ожидалось (N, {config.EMBED_DIM})")
        return None
    if mat.shape[0] != n:
        fail("векторы", f"строк {mat.shape[0]}, а фрагментов в БД {n} — индексы разъехались")
        return mat
    max_id = con.execute("SELECT MAX(id) FROM chunks").fetchone()[0] or 0
    if max_id != n:
        fail("векторы", f"id не плотные: max(id)={max_id}, строк {n} (вектор строки ≠ фрагмент)")
        return mat
    sample = np.asarray(mat[:: max(1, n // 500)], dtype=np.float32)
    if not np.isfinite(sample).all():
        fail("векторы", "в матрице есть NaN/Inf")
        return mat
    norms = np.linalg.norm(sample, axis=1)
    bad = int((np.abs(norms - 1.0) > 0.01).sum())
    if bad:
        warn("векторы", f"не нормированы: {bad} из {len(norms)} проверенных строк")
    else:
        ok("векторы", f"{mat.shape[0]}×{mat.shape[1]}, нормированы, id без дыр")
    return mat


# --- 4. текст ↔ вектор ---------------------------------------------------------
def check_text_vector_sync(con: sqlite3.Connection, mat: np.ndarray | None) -> None:
    if mat is None:
        return
    rows = con.execute(
        "SELECT id, text FROM chunks WHERE chars > 200 ORDER BY id LIMIT ? OFFSET ?",
        (SYNC_SAMPLE, max(0, con.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] // 3))
    ).fetchall()
    if not rows:
        warn("текст↔вектор", "нет фрагментов для выборки")
        return
    bad = []
    for r in rows:
        try:
            vec = np.asarray(embed.embed_one_cached(r["text"]), dtype=np.float32)
        except Exception as e:
            warn("текст↔вектор", f"эмбеддинг недоступен ({type(e).__name__}) — сверка пропущена")
            return
        cos = float(np.asarray(mat[r["id"] - 1]) @ vec)
        if cos < 0.999:
            bad.append((r["id"], round(cos, 4)))
    if bad:
        fail("текст↔вектор", f"вектор не соответствует тексту (id, cos): {bad}")
    else:
        ok("текст↔вектор", f"пересчёт {len(rows)} фрагментов совпал (cos ≥ 0.999)")


# --- 5. полнотекстовый индекс --------------------------------------------------
def check_fts(con: sqlite3.Connection) -> None:
    n = con.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    try:
        m = con.execute("SELECT COUNT(*) FROM chunks_fts").fetchone()[0]
    except sqlite3.Error as e:
        fail("FTS", f"индекс недоступен: {e}")
        return
    if m != n:
        fail("FTS", f"в индексе {m} записей, фрагментов {n}")
        return
    miss = []
    for r in con.execute("SELECT id, text_lemma FROM chunks WHERE length(text_lemma) > 60 "
                         "ORDER BY id LIMIT 40 OFFSET ?", (n // 2,)):
        tokens = [t for t in (r["text_lemma"] or "").split() if len(t) > 4][:3]
        for token in tokens:
            try:
                df = con.execute("SELECT COUNT(*) FROM chunks_fts WHERE chunks_fts MATCH ?",
                                 (f'"{token}"',)).fetchone()[0]
            except sqlite3.OperationalError:
                continue
            if not df or df > 200:
                continue
            found = con.execute("SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH ? LIMIT 500",
                                (f'"{token}"',)).fetchall()
            if not any(x[0] == r["id"] for x in found):
                miss.append(r["id"])
            break
        if len(miss) >= 3:
            break
    if miss:
        fail("FTS", f"фрагменты не находятся по своим же леммам: {miss}")
    else:
        ok("FTS", "покрывает все фрагменты, выборочный поиск по леммам находит их же")


# --- 6. обязательные поля ------------------------------------------------------
def check_fields(con: sqlite3.Connection) -> None:
    """Обязательные поля: непустые. Короткий текст — не пустое поле: в чатах и Confluence
    есть сообщения в 20–40 символов, это нормальные данные, а не потеря содержимого."""
    empty = con.execute("""
        SELECT COUNT(*) FROM chunks
        WHERE text IS NULL OR length(trim(text)) = 0
           OR text_lemma IS NULL OR length(trim(text_lemma)) = 0
           OR source IS NULL OR trim(source) = ''
           OR doc_id IS NULL OR trim(doc_id) = ''
           OR origin IS NULL OR trim(origin) = ''
    """).fetchone()[0]
    total = con.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] or 1
    if empty:
        fail("поля", f"{empty} фрагментов с пустым обязательным полем "
                     f"(text/text_lemma/source/doc_id/origin)")
    else:
        ok("поля", "text, text_lemma, source, doc_id, origin непустые у всех фрагментов")
    tiny = con.execute("SELECT COUNT(*) FROM chunks WHERE length(trim(text)) < 20").fetchone()[0]
    if tiny / total > 0.01:
        warn("короткие", f"{tiny} фрагментов короче 20 символов ({tiny / total:.1%}) — "
                         f"проверь, не обрезался ли ингест")
    loners = con.execute("""
        SELECT COUNT(*) FROM chunks c
        WHERE c.fr_codes IS NOT NULL AND trim(c.fr_codes) <> ''
          AND NOT EXISTS (SELECT 1 FROM chunk_codes cc WHERE cc.chunk_id = c.id)
    """).fetchone()[0]
    if loners:
        warn("коды", f"{loners} фрагментов с кодами ФР без записи в chunk_codes — "
                     f"фильтр по коду их не найдёт")
    else:
        ok("коды", "все коды из fr_codes раскрыты в chunk_codes")


# --- 7. метки проекта ----------------------------------------------------------
def check_projects(con: sqlite3.Connection) -> None:
    defaults = ((project_config.get("project") or {}).get("source_defaults") or {})
    default_label = ((project_config.get("project") or {}).get("default") or "не определено")
    if not defaults:
        warn("проекты", "source_defaults не заданы в профиле")
        return
    bad = []
    for source, expected in defaults.items():
        n = con.execute("SELECT COUNT(*) FROM chunks WHERE source=? AND "
                        "(json_extract(meta_json,'$.project') IS NULL "
                        " OR json_extract(meta_json,'$.project')=?)", (source, default_label)).fetchone()[0]
        if n:
            bad.append(f"{source}: {n}")
    if bad:
        fail("проекты", "у источников с source_defaults метка не проставлена ("
                        + ", ".join(bad) + ") — эти фрагменты выпадают из выдачи по умолчанию")
    else:
        ok("проекты", "метка проекта проставлена у всех источников с source_defaults")


# --- 8. карточки ЧТЗ -----------------------------------------------------------
def _norm(s: str) -> str:
    """Сравнимый вид строки: регистр, ё, кавычки-ёлочки, разделители.

    Без нормализации проверка ложно ругалась: в реестре объект записан строчными
    («печатная форма «Обеспечение выпускаемого изделия»»), а в карточке — с заглавной.
    """
    import re
    s = (s or "").lower().replace("ё", "е")
    for a in ("«", "»", "“", "”", "„"):
        s = s.replace(a, '"')
    s = re.sub(r"[\s_+\-.()\[\]{},;:\"'·•]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _name_words(s: str) -> set[str]:
    """Значимые слова названия объекта — для сравнения по СМЫСЛУ, а не по падежу.

    Реестр пишет один и тот же объект разными формулировками: «Печатная форма
    «Накладная КПП с QR»», «печатной формы «Накладная КПП QR»», «печатную форму
    «Накладная КПП c QR»» (латинская c), «печатную форму «Накладная КПП»». Требовать
    дословного присутствия КАЖДОЙ строки бессмысленно: карточка хранит канонические
    формулировки (`clean_objects` отбрасывает падежные обрубки), и проверка падала
    FAIL'ом на документе, у которого всё в порядке. Сравниваем набор значимых слов
    названия (односимвольные «с»/«и» отбрасываются, латиница приводится к кириллице).
    """
    import re
    s = (s or "").lower().replace("ё", "е").replace("c", "с")
    return {w for w in re.findall(r"[0-9a-zа-я]+", s) if len(w) > 1}


def _quoted(s: str) -> str:
    """Название объекта в кавычках («Накладная КПП с QR») или пустая строка."""
    import re
    m = re.search(r"[«\"']([^»\"']{3,})[»\"']", s or "")
    return m.group(1).strip() if m else ""


def _chtz_cards(con: sqlite3.Connection, codes: list[str]) -> list[str]:
    """Тексты карточек ЧТЗ по кодам (все карточки, а не одна на код)."""
    if not codes:
        return []
    marks = ",".join("?" * len(codes))
    rows = con.execute(
        f"SELECT text FROM chunks WHERE source='project' AND origin LIKE '%База ЧТЗ%' "
        f"AND UPPER(chtz) IN ({marks})", tuple(codes)).fetchall()
    return [(r["text"] or "") for r in rows]


def check_chtz_cards(con: sqlite3.Connection) -> None:
    path = project_config.path_of("1c.chtz_base") or (BASE / "chtz_base.json")
    if not path.exists():
        warn("карточки ЧТЗ", f"нет {path} — сверка объектов пропущена")
        return
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except ValueError as e:
        fail("карточки ЧТЗ", f"chtz_base.json не читается: {e}")
        return
    from .ingest_project_dor import codes_in_filename

    items = list(raw.values()) if isinstance(raw, dict) else list(raw)
    no_card: list[str] = []
    other_doc: list[str] = []
    gaps: list[str] = []
    checked = 0
    for it in items:
        code = (it.get("chtz") or "").strip().upper()
        want = [o for o in (it.get("objects") or []) if "ечатн" in str(o)]
        if not want:
            continue
        # код в реестре бывает неполным: запись «ВАС» соответствует карточке «ВАС23»,
        # собранной по имени файла (`ЧТЗ_ВАС_23_СКЛ19_…`). Берём оба источника кода,
        # иначе проверка требовала карточку, которой по такой записи и быть не может.
        codes = [c for c in [code, *codes_in_filename(str(it.get("file") or ""))] if c]
        texts = _chtz_cards(con, sorted(set(codes)))
        if not texts:
            no_card.append(code or (it.get("file") or "?"))
            continue
        # На один код ЧТЗ бывает несколько документов (КИВ10: ПРД179 и ПРД71/ПРД77),
        # а карточка собирается по коду — в базе остаётся одна. Сверять объекты такого
        # документа с чужой карточкой бессмысленно: это пробел в производной, не сбой.
        frs = [str(x).upper() for x in (it.get("fr_codes") or []) if str(x).strip()]
        own = [t for t in texts if not frs or any(fr in (t or "").upper() for fr in frs)]
        if not own:
            other_doc.append(f"{code} (карточка есть, но по другому документу; "
                             f"не покрыты ФР {', '.join(frs) or '—'})")
            continue
        checked += 1
        hay = _norm(" ".join(own))
        hay_words = _name_words(" ".join(own))
        for obj in want:
            if _norm(obj) in hay:          # каноническая формулировка — сразу ок
                continue
            # иначе сверяем по названию объекта: падеж и «с»/латинская c не важны
            name = _quoted(obj) or obj
            if _name_words(name) <= hay_words:
                continue
            gaps.append(f"{code}: нет «{name}»")
    if no_card:
        warn("карточки ЧТЗ", "нет карточки для: " + ", ".join(no_card[:8]))
    if other_doc:
        warn("карточки ЧТЗ", "документы без своей карточки: " + ", ".join(other_doc[:4]))
    if gaps:
        fail("карточки ЧТЗ", "карточка не содержит объекты из chtz_base.json: "
                             + "; ".join(gaps[:6]))
    elif not (no_card or other_doc):
        ok("карточки ЧТЗ", f"печатные формы из chtz_base.json присутствуют в карточках "
                           f"({checked} ЧТЗ)")


# --- 9. свежесть эпизодов ------------------------------------------------------
def check_freshness() -> None:
    episodes = config.KB_DIR / "episodes_all.json"
    if not episodes.exists():
        fail("свежесть", "нет episodes_all.json — сборке нечего индексировать")
        return
    newest_raw = 0.0
    for path in (config.RAW_DIR.rglob("*.jsonl")):
        newest_raw = max(newest_raw, path.stat().st_mtime)
    if not newest_raw:
        warn("свежесть", "выгрузок raw/*.jsonl нет — сравнить не с чем")
        return
    if episodes.stat().st_mtime < newest_raw - 1:
        lag_h = (newest_raw - episodes.stat().st_mtime) / 3600
        fail("свежесть", f"episodes_all.json старее выгрузок на {lag_h:.1f} ч — шаг "
                         f"`kb.make_episodes` не выполнялся (в индексе старые тексты)")
    else:
        ok("свежесть", "эпизоды не старее выгрузок источников")


# --- 10. дубли ----------------------------------------------------------------
def check_duplicates(con: sqlite3.Connection) -> None:
    # Сравнивать ПОЛНЫЙ текст, а не substr(text,1,200): у цепочек писем все разделы
    # начинаются одинаковой шапкой («Резюме цепочки: Re: …»), и префикс совпадал у
    # разных фрагментов с разным продолжением. Проверка давала 110 «повторов», хотя
    # ни одного настоящего дубля не было (`GROUP BY ... text` → 0).
    dup = con.execute("""
        SELECT COUNT(*) FROM (
            SELECT source, doc_id, COALESCE(chunk_no, -1) cn, text, COUNT(*) n
            FROM chunks GROUP BY source, doc_id, cn, text HAVING n > 1
        )
    """).fetchone()[0]
    if dup:
        warn("дубли", f"{dup} повторов (source, doc_id, chunk_no, text) — раздувают выдачу")
    else:
        ok("дубли", "повторов фрагментов нет")


def save_baseline(counts: dict[str, int]) -> None:
    """Базовая линия объёма: следующая диагностика сравнит сборку с ней."""
    if not counts:
        return
    payload = {"saved": time.strftime("%Y-%m-%dT%H:%M:%S"), "counts": counts}
    BASELINE.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    as_json = "--json" in args
    rebase = "--rebaseline" in args
    results.clear()
    try:
        con = _con()
    except Exception as e:
        print(f"нет доступа к БД {config.DB_PATH}: {type(e).__name__}: {e}")
        return 1
    try:
        check_files()
        counts = check_counts(con, rebase)
        mat = check_vectors(con)
        check_text_vector_sync(con, mat)
        check_fts(con)
        check_fields(con)
        check_projects(con)
        check_chtz_cards(con)
        check_freshness()
        check_duplicates(con)
    finally:
        con.close()

    fails = [r for r in results if r["level"] == "FAIL"]
    warns = [r for r in results if r["level"] == "WARN"]
    payload = {"checked_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
               "ok": not fails, "results": results,
               "fail": len(fails), "warn": len(warns)}
    try:
        REPORT.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        pass
    if not fails:
        save_baseline(load_baseline_counts() or {})

    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=1))
        return 1 if fails else 0

    print(f"Диагностика базы знаний · {payload['checked_at']}")
    print("=" * 78)
    mark = {"OK": "  OK  ", "WARN": " WARN ", "FAIL": " FAIL "}
    for r in results:
        print(f"[{mark.get(r['level'], r['level'])}] {r['check']:16} {r['detail']}")
    print("=" * 78)
    print(f"итог: FAIL {len(fails)}, WARN {len(warns)}"
          + ("" if not fails else " — база непригодна, смотри сборку и шаги ингеста"))
    return 1 if fails else 0


def load_baseline_counts() -> dict | None:
    """Счётчики текущей сборки — для сохранения базовой линии."""
    try:
        con = _con()
        try:
            return {r["source"]: r["n"] for r in con.execute(
                "SELECT source, COUNT(*) n FROM chunks GROUP BY source")}
        finally:
            con.close()
    except Exception:
        return None


if __name__ == "__main__":
    raise SystemExit(main())
