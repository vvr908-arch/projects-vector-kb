# -*- coding: utf-8 -*-
"""Режим «Анализ»: углублённый разбор корпуса по вопросу пользователя.

Три фазы, и это главное отличие от «Исследования» (там один проход поиска и один
синтез по 20 фрагментам):

  1. Скрининг (дешёвый). Многоязычный поиск ПО КАЖДОМУ источнику отдельно с учётом
     фильтров панели. Задача — найти документы, где есть хоть что-то релевантное,
     и отбросить заведомо нерелевантное. На выходе — список документов с их
     релевантными разделами, оценка времени и стоимости следующей фазы.
  2. Анализ (дорогой). Каждый документ уходит в модель ОТДЕЛЬНЫМ вызовом, параллельно.
     Если релевантных разделов больше одного, в модель идёт документ целиком: по
     двум-трём фрагментам модель не видит контекста и путает «упомянуто» с
     «описано». Документ, не содержащий ответа, помечается нерелевантным — но
     остаётся в отчёте отдельным списком (это тоже результат: «смотрели, нет»).
  3. Сводка (один вызов). Отчёт по аспектам со ссылками на документы + перечень
     рассмотренных и отклонённых.

Почему параллельно: один документ — один независимый вызов модели, между ними нет
общего состояния; последовательный проход по 30 документам — это 10+ минут ожидания
при том же расходе. Потоки, а не процессы: работа внутри — сетевой вызов и SQLite
(соединение открывается своё на каждый поток).

Техническая статистика каждого «субагента» (токены вход/выход/кэш, время, стоимость)
собирается по `usage` ответа провайдера и складывается в отчёт и в `llm_usage`.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from . import config, embed, project_config, query_intent, search, store

# Цены по умолчанию ($ за 1M токенов: вход / выход / кэш-вход). Значения — тариф
# bit-hosted на 02.12.2026; в профиле их можно переопределить своей таблицей.
DEFAULT_PRICES: dict[str, dict] = {
    "deepseek-v4-flash-thinking": {"in": 0.400, "out": 0.800, "cache": 0.200},
    "deepseek-v4-flash": {"in": 0.400, "out": 0.800, "cache": 0.200},
    "deepseek-v4.1-flash": {"in": 0.500, "out": 2.000, "cache": 0.150},
    "gemma-4-26b-a4b-it": {"in": 0.200, "out": 0.800, "cache": 0.100},
    "gemma-4-26b": {"in": 0.200, "out": 0.800, "cache": 0.100},
}

# Разделитель пары «источник ␟ ключ узла» — тот же, что в фильтре панели (util.js DOC_SEP).
DOC_SEP = "\x1f"

SECTION_FALLBACK = "без раздела"

# Источники, у которых фрагменты — страницы ОДНОГО документа (Confluence, PDF, Excel,
# мастер-файл). Только для них имеет смысл «весь документ»: у чата doc_id — это весь
# чат за два года, и «полный текст» превратился бы в первые 60 тыс. знаков переписки.
DEFAULT_FULL_DOC_SOURCES = ("confluence", "docs", "xlsx", "master", "pmi", "chtz",
                            "modeling", "project", "1c", "doc")
_HIDE = threading.Lock()


def settings() -> dict:
    """Действующие настройки режима (профиль → умолчания)."""
    return config.analysis_settings()


def enabled() -> bool:
    return bool(settings().get("enabled", True))


# ------------------------------------------------------------------ оценка цены

def prices() -> dict:
    """Таблица цен: умолчания, поверх — `analysis.prices` из профиля."""
    out = {k: dict(v) for k, v in DEFAULT_PRICES.items()}
    extra = settings().get("prices") or {}
    if isinstance(extra, dict):
        for model, row in extra.items():
            if not isinstance(row, dict):
                continue
            base = dict(out.get(str(model)) or {"in": 0.4, "out": 0.8, "cache": 0.2})
            for key in ("in", "out", "cache"):
                if row.get(key) is not None:
                    try:
                        base[key] = float(row[key])
                    except (TypeError, ValueError):
                        pass
            out[str(model)] = base
    return out


def call_cost(model: str, usage: dict | None) -> float:
    """Стоимость одного вызова по формуле биллинга: (вход−кэш)·in + кэш·cache + выход·out."""
    usage = usage or {}
    table = prices().get(model) or prices().get("*") or {"in": 0.4, "out": 0.8, "cache": 0.2}
    details = usage.get("prompt_tokens_details") or {}
    cached = int(details.get("cached_tokens") or usage.get("cached_tokens") or 0)
    prompt = int(usage.get("prompt_tokens") or 0)
    fresh = max(0, prompt - cached)
    out_tokens = int(usage.get("completion_tokens") or 0)
    cost = (fresh * table["in"] + cached * table.get("cache", table["in"])
            + out_tokens * table["out"]) / 1_000_000
    if usage.get("cost"):                       # провайдер сам прислал стоимость — она точнее
        try:
            return float(usage["cost"])
        except (TypeError, ValueError):
            pass
    return round(cost, 6)


def _tokens_est(chars: int) -> int:
    """Грубая оценка токенов по знакам: для русского ≈3 знака на токен, для кода хуже."""
    return int(math.ceil(max(0, chars) / 3.0))


# --------------------------------------------------------------------- фильтры

_SEARCH_KEYS = ("source", "chtz", "fr", "date_from", "date_to", "project", "author",
                "has_attachments", "doc_id", "section", "under", "author_role", "docs")


def _filters(**kw) -> dict:
    """Только заданные фильтры: пустые не сужают поиск, лишние ключи не доходят до hybrid.

    Панель присылает `has_att`, а `search.hybrid` ждёт `has_attachments`; ключи вроде
    `bp`/`origin` в анализ не входят вовсе — иначе TypeError внутри потока скрининга.
    """
    out = {k: v for k, v in kw.items() if v not in (None, "", [], ())}
    if "has_att" in out:
        out["has_attachments"] = out.pop("has_att")
    return {k: v for k, v in out.items() if k in _SEARCH_KEYS}


# ------------------------------------------------------------------ скрининг

def _source_list(con, cfg: dict, explicit=None, filters: dict | None = None) -> list[str]:
    """Источники, по которым идёт отдельный поиск: явные, иначе все, что есть в базе.

    Отбор идёт В ПРЕДЕЛАХ текущих фильтров (проект, даты, автор, отбор документов):
    раньше брались самые крупные источники всего корпуса, и при фильтре проекта в
    скрининг не попадали мелкие источники этого проекта — обычный поиск документы
    находил, а кнопка «Заполнить фильтр по запросу» нет. `max_sources = 0` — без
    потолка (все подходящие источники); положительное число — только N самых крупных.
    """
    if explicit:
        return [str(s) for s in explicit if str(s).strip()]
    where, params = search._filter_where(con, **(filters or {}))
    sql = "SELECT source, COUNT(*) AS n FROM chunks"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " GROUP BY source ORDER BY n DESC"
    names = [r["source"] for r in con.execute(sql, params).fetchall()]
    limit = int(cfg.get("max_sources") or 0)
    return names[:limit] if limit > 0 else names


def _variants(question: str, cfg: dict) -> list[dict]:
    """Запрос и его переводы на языки корпуса — то, что делает поиск многоязычным.

    Перевод берётся у `query_intent.translate` напрямую, независимо от
    `search.cross_language.enabled`: в обычном поиске кросс-язык выключен как
    слишком дорогой на каждый запрос, а в «Анализе» он — часть замысла режима.
    """
    out = [{"lang": "", "query": question, "source": "вопрос"}]
    if not cfg.get("multilingual", True):
        return out
    langs = [str(x).strip().lower() for x in (cfg.get("languages") or []) if str(x).strip()]
    if not langs:
        langs = ["en"]
    base_lang = query_intent.detect_lang(question)
    max_langs = int(cfg.get("max_langs") or 2)
    seen = {question.strip().lower()}
    for lang in langs[:max_langs]:
        if lang == base_lang:
            continue
        try:
            translated = query_intent.translate(question, lang, base_lang)
        except Exception:                       # noqa: BLE001 — перевод не обязателен
            translated = None
        if not translated:
            continue
        low = translated.strip().lower()
        if low in seen:
            continue
        seen.add(low)
        out.append({"lang": lang, "query": translated, "source": "перевод"})
    return out


def _section_of(hit: dict) -> str:
    raw = hit.get("meta_json") or "{}"
    try:
        meta = json.loads(raw) if isinstance(raw, str) else (raw or {})
    except ValueError:
        meta = {}
    section = str(meta.get("section") or meta.get("path") or "").strip()
    return section or SECTION_FALLBACK


def screen(question: str, *, sources=None, top_docs: int | None = None,
           per_source_k: int | None = None, threshold: float | None = None,
           keywords: list[str] | None = None, emit=None, **filter_kw) -> dict:
    """Фаза 1: многоязычный поиск по каждому источнику → документы-кандидаты.

    Возвращает план анализа: список документов с релевантными разделами, статистику
    поиска и оценку стоимости/времени следующей фазы. Ни одного платного вызова
    анализа здесь нет — только поиск (эмбеддинги + FTS) и один дешёвый перевод.
    """
    cfg = settings()
    started = time.monotonic()
    send = _emitter(emit)
    top = int(top_docs or cfg.get("top_docs") or 30)
    kq = int(per_source_k or cfg.get("per_source_k") or 8)
    thr = float(threshold if threshold is not None else (cfg.get("threshold") or 0.42))
    filters = _filters(**filter_kw)

    con = store.connect()
    try:
        srcs = _source_list(con, cfg, sources, filters)
    finally:
        con.close()

    variants = _variants(question, cfg)
    # Интент (определение/поиск), терм и пороговая логика решаются ОДИН раз — по
    # формулировке пользователя, а не по каждому переводу: иначе английский вариант
    # («what are the … requirements») включал режим определения, русский — нет, и один
    # смысл давал разные проходы (замер: расхождение top-10 при идентичном переводе).
    inherited_plan = query_intent.plan(question)
    send("stage", {"stage": "screen",
                   "detail": f"источников {len(srcs)}, формулировок {len(variants)}"})

    docs: dict[tuple[str, str], dict] = {}
    searches = 0
    failed: list[str] = []
    total_steps = max(1, len(srcs) * len(variants))
    step = 0
    # Источники независимы (у каждого свой поиск, своё соединение с БД), поэтому идут
    # параллельно: 15 источников × 2 формулировки последовательно — это 2,5 минуты
    # ожидания на кнопке. `search_parallel` — сколько источников одновременно.
    workers = max(1, min(int(cfg.get("search_parallel") or 1), max(1, len(srcs))))

    def _one_source(src: str) -> dict:
        """Все формулировки одного источника: поиск, ошибки — в результат, не наружу."""
        out = {"src": src, "items": [], "searches": 0, "error": None}
        for variant in variants:
            send("progress", {"phase": "search", "source": src, "n": len(srcs),
                              "query": variant["query"], "lang": variant["lang"],
                              "docs": len(docs)})
            try:
                # План наследуется: режим и терм — из вопроса пользователя, текст — свой.
                # У перевода «терм» и есть его собственная формулировка, иначе буст
                # определения считался бы по русскому термину в английском проходе.
                plan_v = dict(inherited_plan)
                if plan_v.get("intent") == "definition" and variant["lang"]:
                    plan_v["term"] = variant["query"]
                hits = search.hybrid(variant["query"], k=kq, source=src,
                                     threshold=thr, respect_codes=True,
                                     intent_plan=plan_v, **filters)
                out["searches"] += 1
            except Exception as exc:              # noqa: BLE001 — один источник не рушит скрининг
                out["error"] = f"{src}: {type(exc).__name__}: {exc}"
                hits = []
            out["items"].append((variant, hits))
        return out

    pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="kb-screen")
    try:
        futures = [pool.submit(_one_source, src) for src in srcs]
        finished = 0
        for fut in as_completed(futures):
            try:
                res = fut.result()
            except Exception as exc:              # noqa: BLE001 — поток умер, остальные живы
                failed.append(f"скрининг: {type(exc).__name__}: {exc}")
                continue
            finished += 1
            searches += res["searches"]
            if res["error"]:
                failed.append(res["error"])
            for variant, hits in res["items"]:
                step += 1
                for hit in hits:
                    key = (str(hit.get("source") or ""), str(hit.get("doc_id") or ""))
                    item = docs.get(key)
                    if item is None:
                        item = {
                            "source": key[0], "doc_id": key[1],
                            "title": hit.get("doc_title") or key[1],
                            "origin": hit.get("origin") or "",
                            "sections": [], "chunks": [], "queries": [],
                            "best_cos": 0.0, "hits": 0, "chars": 0,
                        }
                        docs[key] = item
                    cos = float(hit.get("cos") or 0.0)
                    item["best_cos"] = max(item["best_cos"], round(cos, 4))
                    item["hits"] += 1
                    item["chars"] += int(hit.get("chars") or 0)
                    section = _section_of(hit)
                    if section not in item["sections"]:
                        item["sections"].append(section)
                    if hit.get("id") not in item["chunks"]:
                        item["chunks"].append(hit.get("id"))
                    if variant["query"] not in item["queries"]:
                        item["queries"].append(variant["query"])
                send("progress", {"phase": "done", "i": finished, "n": len(srcs),
                                  "step": step, "steps": total_steps,
                                  "source": res["src"], "query": variant["query"],
                                  "lang": variant["lang"], "docs": len(docs)})
    finally:
        pool.shutdown(wait=True)

    # Отбрасываем заведомо нерелевантное: документ, у которого лучший фрагмент ниже
    # порога, ничего не даст и в анализе — модель потратит токены на пересказ «не про это».
    kept = [d for d in docs.values() if d["best_cos"] >= thr]
    kept.sort(key=lambda d: (d["best_cos"], len(d["sections"]), d["hits"]), reverse=True)
    kept = kept[:top]

    by_source: dict[str, int] = {}
    for doc in kept:
        by_source[doc["source"]] = by_source.get(doc["source"], 0) + 1

    plan = {
        "question": question,
        "variants": variants,
        "sources": srcs,
        "docs": kept,
        "dropped_below_threshold": len(docs) - len([d for d in docs.values() if d["best_cos"] >= thr]),
        "candidates": len(docs),
        "by_source": by_source,
        "searches": searches,
        "failed": failed,
        "threshold": thr,
        "keywords": keywords or [],
        "filters": filters,
        "elapsed": round(time.monotonic() - started, 1),
    }
    plan["estimate"] = estimate(kept, cfg)
    send("plan", plan)
    return plan


def plan_from_docs(question: str, doc_keys: list[str], *, emit=None,
                   **filter_kw) -> dict:
    """План анализа по ЯВНО выбранным документам (отбор в панели) — без скрининга.

    Это второй вход в режим: панель сначала заполняет фильтр результатом скрининга,
    пользователь его правит руками (добавляет и убирает документы), и анализ должен
    идти ровно по тому, что стоит в фильтре. Такие документы уходят в модель целиком
    (`force_full`): пользователь выбрал их осознанно, искать «релевантные разделы»
    в них уже нечего.
    """
    cfg = settings()
    started = time.monotonic()
    send = _emitter(emit)
    docs, missing = [], []
    con = store.connect()
    try:
        for raw in doc_keys:
            source, _, doc_id = str(raw).partition(DOC_SEP)
            if not str(doc_id).strip():
                continue
            row = con.execute(
                """SELECT COUNT(*) AS n, COALESCE(SUM(chars), 0) AS chars
                   FROM chunks WHERE source = ? AND doc_id = ?""",
                (source, doc_id)).fetchone()
            if not row or not row["n"]:
                missing.append(raw)
                continue
            title_row = con.execute(
                """SELECT doc_title FROM chunks WHERE source = ? AND doc_id = ?
                   LIMIT 1""", (source, doc_id)).fetchone()
            docs.append({
                "source": source, "doc_id": doc_id,
                "title": (title_row["doc_title"] if title_row else "") or doc_id,
                "origin": "", "sections": [], "chunks": [],
                "queries": [question], "best_cos": None, "hits": 0,
                "chars": int(row["chars"] or 0), "force_full": True,
                "manual": True,
            })
    finally:
        con.close()
    send("stage", {"stage": "screen", "detail": f"документов из отбора: {len(docs)}"})
    plan = {
        "question": question,
        "variants": [{"lang": "", "query": question, "source": "отбор"}],
        "sources": sorted({d["source"] for d in docs}),
        "docs": docs,
        "dropped_below_threshold": 0,
        "candidates": len(docs),
        "by_source": _by_source(docs),
        "searches": 0,
        "failed": [f"нет в базе: {m}" for m in missing],
        "threshold": None,
        "keywords": [],
        "filters": _filters(**filter_kw),
        "elapsed": round(time.monotonic() - started, 1),
        "manual_selection": True,
    }
    plan["estimate"] = estimate(docs, cfg)
    send("plan", plan)
    return plan


def _by_source(docs: list[dict]) -> dict:
    out: dict[str, int] = {}
    for doc in docs:
        key = str(doc.get("source") or "")
        out[key] = out.get(key, 0) + 1
    return out


# ---------------------------------------------------------------------- оценка

def _use_full_doc(doc: dict, cfg: dict) -> bool:
    """Брать ли документ целиком (а не найденные разделы).

    Два условия сразу: источник документный (у чата doc_id — весь чат) и в документе
    больше одного релевантного раздела (или несколько независимых попаданий — тогда
    документ явно про этот вопрос, и узкая выборка только обманет модель).
    """
    src = str(doc.get("source") or "").lower()
    if doc.get("force_full"):
        # документ выбран пользователем в отборе (шаг 2 панели): релевантные разделы
        # искать негде — в модель идёт текст целиком, с потолком doc_max_chars
        return True
    allowed = cfg.get("full_doc_sources") or list(DEFAULT_FULL_DOC_SOURCES)
    if not any(src.startswith(str(prefix).lower()) for prefix in allowed):
        return False
    need = int(cfg.get("sections_for_full_doc") or 2)
    sections = [s for s in (doc.get("sections") or []) if s and s != SECTION_FALLBACK]
    if len(sections) >= need:
        return True
    return len(doc.get("chunks") or []) >= max(3, need + 1)


def estimate(docs: list[dict], cfg: dict | None = None) -> dict:
    """Оценка стоимости и времени фазы анализа по списку документов.

    Считается по объёму документа (если релевантных разделов ≥ `sections_for_full_doc`,
    в модель идёт весь документ — это и дороже, и точнее) и по цене выбранной модели.
    Оценка намеренно пессимистична: лучше пообещать дороже, чем удивить счётом.
    """
    cfg = cfg or settings()
    model = str(cfg.get("model") or "") or config.ANSWER_MODEL
    synth_model = str(cfg.get("synth_model") or "") or config.CHAT_MODEL
    doc_max = int(cfg.get("doc_max_chars") or 60000)
    max_out = int(cfg.get("max_tokens") or 1400)
    per_doc_s = float(cfg.get("seconds_per_doc") or 25)
    parallel = max(1, int(cfg.get("parallelism") or 4))
    prompt_overhead = 900                      # инструкция + аспекты в каждом вызове

    rows, tokens_in, tokens_out = [], 0, 0
    for doc in docs:
        full = _use_full_doc(doc, cfg)
        chars = min(doc_max, int(doc.get("chars") or 0)) if full else min(doc_max, 4000)
        t_in = _tokens_est(chars) + prompt_overhead
        tokens_in += t_in
        tokens_out += max_out
        rows.append({"source": doc.get("source"), "doc_id": doc.get("doc_id"),
                     "title": doc.get("title"), "mode": "весь документ" if full else "разделы",
                     "chars": chars, "tokens_in": t_in})

    table = prices()
    price = table.get(model) or {"in": 0.4, "out": 0.8}
    cost = (tokens_in * price["in"] + tokens_out * price["out"]) / 1_000_000
    # Сводка — самая дорогая часть по выходу: results всех субагентов уходят в один
    # промпт, а у reasoning-модели выход упирается в лимит и повторяется с удвоенным
    # (замер: 3 документа дали 5.8k вход / 10k выход и ~95 с). Считаем по факту, а не
    # по оптимистичному «2000 токенов на отчёт».
    synth_cap = int(cfg.get("synth_max_tokens") or 8000)
    synth_in = 2000 + 1200 * len(docs)
    synth_out = int(synth_cap * 2)          # reasoning + возможный повтор на обрыве
    synth_cost = (synth_in * price["in"] + synth_out * price["out"]) / 1_000_000
    # замер: 3 документа, отчёт 2.7 тыс. знаков — 40–55 с у thinking-модели
    synth_seconds = max(40.0, synth_out / 300.0)
    seconds = math.ceil(len(docs) / parallel) * per_doc_s + synth_seconds if docs else 0
    return {
        "docs": len(docs),
        "parallelism": parallel,
        "model": model,
        "synth_model": synth_model,
        "tokens_in": tokens_in + synth_in,
        "tokens_out": tokens_out + synth_out,
        "cost_usd": round(cost + synth_cost, 4),
        "cost_docs_usd": round(cost, 4),
        "seconds": int(seconds),
        "rows": rows,
    }


# ------------------------------------------------------------- фаза 2: анализ

def _doc_text(con, doc: dict, cfg: dict) -> tuple[str, str]:
    """Текст документа для анализа: целиком или только релевантные фрагменты.

    Документ целиком нужен, когда релевантных разделов больше одного: два-три
    фрагмента вырваны из контекста, и модель уверенно пишет «не описано» о том, что
    описано абзацем выше. Ограничение `doc_max_chars` — защита от 300-страничных PDF.
    """
    sections_full = int(cfg.get("sections_for_full_doc") or 2)
    limit = int(cfg.get("doc_max_chars") or 60000)
    full = _use_full_doc(doc, cfg)
    if full:
        rows = con.execute(
            """SELECT text FROM chunks WHERE source = ? AND doc_id = ?
               ORDER BY COALESCE(page, 0), COALESCE(chunk_no, 0)""",
            (doc.get("source"), doc.get("doc_id"))).fetchall()
        text = "\n\n".join((r["text"] or "") for r in rows)
        mode = "весь документ"
    else:
        ids = [i for i in (doc.get("chunks") or []) if i is not None]
        if not ids:
            return "", "нет текста"
        marks = ",".join("?" * len(ids))
        rows = con.execute(
            f"SELECT id, text FROM chunks WHERE id IN ({marks})", ids).fetchall()
        order = {int(i): n for n, i in enumerate(ids)}
        rows = sorted(rows, key=lambda r: order.get(int(r["id"]), 10 ** 6))
        text = "\n\n".join((r["text"] or "") for r in rows)
        mode = "разделы"
    if len(text) > limit:
        head = text[: int(limit * 0.6)]
        tail = text[-int(limit * 0.3):]
        text = head + "\n\n[…середина документа опущена…]\n\n" + tail
        mode += " (обрезан)"
    return text, mode


def _chat(messages: list[dict], *, model: str, max_tokens: int,
          temperature: float = 0.1, attempts: int = 2) -> dict:
    """Вызов модели с повтором на удвоенном лимите.

    Повод для повтора — не только пустой `content`: у reasoning-модели рассуждение
    съедает лимит и ответ обрывается на первом абзаце (`finish_reason=length`,
    `usage.truncated`). Замер на сводке: при лимите 4000 вернулся один заголовок
    «## Единый отчёт» — формально непустой, поэтому проверять надо и обрыв.
    """
    usage_total: dict = {}
    res: dict = {}
    budget = int(max_tokens)
    for attempt in range(max(1, attempts)):
        res = embed.chat(messages, model=model, max_tokens=budget,
                         temperature=temperature if attempt == 0 else 0.3)
        _merge_usage(usage_total, res.get("usage"))
        text = (res.get("content") or "").strip()
        truncated = bool((res.get("usage") or {}).get("truncated"))
        if text and not truncated:
            break
        budget *= 2
    res["usage_total"] = usage_total
    return res


def _merge_usage(dst: dict, src: dict | None) -> dict:
    """Сложение usage нескольких вызовов (и вложенных details)."""
    if not src:
        return dst
    for key, value in src.items():
        if isinstance(value, dict):
            inner = dst.setdefault(key, {})
            for k2, v2 in value.items():
                if isinstance(v2, (int, float)):
                    inner[k2] = inner.get(k2, 0) + v2
        elif isinstance(value, (int, float)):
            dst[key] = dst.get(key, 0) + value
    return dst


def _json_object(raw: str) -> dict | None:
    raw = (raw or "").strip()
    if not raw:
        return None
    for chunk in re.findall(r"\{.*\}", raw, re.S):
        try:
            data = json.loads(chunk)
        except ValueError:
            continue
        if isinstance(data, dict):
            return data
    return None


def _lang_label(code: str) -> str:
    """Код языка → человекочитаемое название для промпта («ru» → «русский»).

    Модель слушается лучше названия, чем кода; неизвестный код отдаём как есть.
    """
    code = str(code or "").strip().lower()
    if not code:
        return "русский"
    try:
        return str(config.languages().get(code) or code)
    except Exception:                              # noqa: BLE001 — промпт не должен падать
        return code


def _fmt_quote(template: str, **kw) -> str:
    """Подстановка в шаблон правила цитат: сломанный шаблон не должен ронять анализ."""
    try:
        return template.format(**kw)
    except (KeyError, IndexError, ValueError):
        return template


def _quote_rule(code: str) -> str:
    """Правило о цитатах из профиля (`llm.prompt.quote_on` / `quote_off`) — как в ответе.

    Флаг перевода цитат (`llm.translate_citations` / `llm.citations_language`) в анализе
    обязан соблюдаться: цитаты находок попадают в отчёт и в подокументный разбор, и
    расхождение «в ответе перевод, в анализе оригинал» пользователь видит сразу.
    """
    try:
        tpl = config.prompt_templates()
    except Exception:                              # noqa: BLE001 — промпт не должен падать
        tpl = {}
    language = _lang_label(code)
    try:
        translate = config.translate_citations()
    except Exception:                              # noqa: BLE001
        translate = False
    if not translate:
        return _fmt_quote(tpl.get("quote_off") or "", target="", language=language, code=code)
    try:
        target_code = str(config.citations_language() or "").strip().lower()
    except Exception:                              # noqa: BLE001
        target_code = "synth"
    if target_code in ("", "synth"):
        target = f"язык синтеза ({language})"
        target_lang = language
    elif target_code == "original":
        # `citations_language: original` — переводить некуда; держим правило «как есть»
        # (комбинация встречается, когда флаг включён через окружение, а профиль говорит original)
        return _fmt_quote(tpl.get("quote_off") or "", target="", language=language, code=code)
    else:
        target = f"язык {_lang_label(target_code)} ({target_code})"
        target_lang = _lang_label(target_code)
    return _fmt_quote(tpl.get("quote_on") or "", target=target, target_lang=target_lang,
                      language=language, code=code)


def _doc_prompt(question: str, aspects: list[str], doc: dict, text: str,
                mode: str, cfg: dict, lang: str = "") -> list[dict]:
    """Промпт анализа одного документа. Плейсхолдеры — из профиля."""
    prompts = cfg.get("prompt") or {}
    template = str(prompts.get("doc") or "").strip() or (
        "Ты анализируешь ОДИН документ корпуса на соответствие вопросу исследователя.\n"
        "Вопрос: {question}\nАспекты, которые интересуют: {aspects}\n"
        "Язык ответа: {language}\n\n"
        "Документ: {title} (источник: {source}, раздел(ы): {sections}, режим: {mode})\n"
        "---\n{document}\n---\n\n"
        "Правила:\n"
        "1. Оценивай только по тексту документа. Внешние знания не используй.\n"
        "2. Релевантен документ или нет — решай по вопросу, а не по отдельным словам:\n"
        "   «слово встретилось» ещё не значит «есть ответ».\n"
        "3. Каждое содержательное утверждение подкрепляй короткой дословной цитатой (до 300 знаков).\n"
        "4. Язык ответа — {language}: на нём пиши summary, finding, aspect и reason, даже если\n"
        "   документ на другом языке.\n"
        "5. {QUOTE_RULES}\n"
        "6. Развёрнутость summary — до {summary_sentences} предложений на документ: что именно\n"
        "   даёт документ по вопросу, без пересказа всего текста.\n"
        "7. Если ответа нет — так и напиши: это ценный результат, а не ошибка.\n\n"
        "Верни ТОЛЬКО JSON без пояснений:\n"
        '{"relevant": true|false, "summary": "до {summary_sentences} предложений о том, что даёт документ по вопросу", '
        '"findings": [{"aspect": "аспект", "finding": "что нашлось", "quote": "цитата"}], '
        '"reason": "почему нерелевантен (только если relevant=false)"}')
    lang_name = _lang_label(lang or config.synth_language())
    quote_rule = _quote_rule(lang or config.synth_language())
    sentences = max(1, int(cfg.get("summary_sentences") or 3))
    filled = (template
              .replace("{language}", lang_name)
              .replace("{QUOTE_RULES}", quote_rule)
              .replace("{summary_sentences}", str(sentences))
              .replace("{question}", question)
              .replace("{aspects}", "; ".join(aspects) or "—")
              .replace("{title}", str(doc.get("title") or doc.get("doc_id") or ""))
              .replace("{source}", str(doc.get("source") or ""))
              .replace("{sections}", ", ".join(doc.get("sections") or []) or "—")
              .replace("{mode}", mode)
              .replace("{document}", text))
    if "{language}" not in template:
        # Пользовательский шаблон без плейсхолдера языка: правило дописываем сами,
        # иначе разбор англоязычного документа вернётся по-английски и сводка смешает языки.
        filled += f"\n\nЯзык ответа — {lang_name}: на нём пиши summary, finding, aspect и reason."
    if "{QUOTE_RULES}" not in template:
        filled += f"\n{quote_rule}"
    if "{summary_sentences}" not in template:
        filled += f"\nРазвёрнутость summary — до {sentences} предложений на документ."
    return [{"role": "user", "content": filled}]


def analyze_doc(question: str, doc: dict, aspects: list[str], cfg: dict,
                *, user: dict | None = None) -> dict:
    """Анализ одного документа = один «субагент». Возвращает результат и его статистику.

    Ошибка внутри потока не должна ронять весь режим: она возвращается как результат
    с `error`, попадает в статистику и в отчёт как «не удалось проанализировать».
    """
    started = time.monotonic()
    model = str(cfg.get("model") or "") or config.ANSWER_MODEL
    max_out = int(cfg.get("max_tokens") or 1400)
    # Язык ответа — тот же, что у сводки (`llm.answer_language`): подокументный разбор
    # и отчёт должны быть на одном языке, иначе сводка переводит находки на ходу.
    lang = config.synth_language()
    con = store.connect()
    try:
        text, mode = _doc_text(con, doc, cfg)
    finally:
        con.close()
    if not text.strip():
        return {"source": doc.get("source"), "doc_id": doc.get("doc_id"),
                "title": doc.get("title"), "relevant": None, "error": "нет текста",
                "mode": mode, "summary": "", "findings": [], "reason": "",
                "stats": {"seconds": 0.0, "tokens_in": 0, "tokens_out": 0,
                          "cached": 0, "cost_usd": 0.0, "model": model}}

    key = _doc_cache_key(question, doc, text, model, cfg, lang)
    cached = None if cfg.get("no_cache") else cache_get(key)
    if cached:
        out = dict(cached)
        out["cached"] = True
        out["mode"] = mode
        out["stats"] = {"model": str(cached.get("stats", {}).get("model") or model),
                        "seconds": 0.0, "tokens_in": 0, "tokens_out": 0, "cached": 0,
                        "cost_usd": 0.0, "doc_chars": len(text), "mode": mode}
        _log(user, question, out)                    # факт вызова в журнал, но с нулевой ценой
        return out

    messages = _doc_prompt(question, aspects, doc, text, mode, cfg, lang)
    res: dict = {}
    try:
        res = _chat(messages, model=model, max_tokens=max_out)
    except Exception as exc:                     # noqa: BLE001 — сеть/ключ/модель
        return {"source": doc.get("source"), "doc_id": doc.get("doc_id"),
                "title": doc.get("title"), "relevant": None,
                "error": f"{type(exc).__name__}: {exc}", "mode": mode, "summary": "",
                "findings": [], "reason": "",
                "stats": {"seconds": round(time.monotonic() - started, 1),
                          "tokens_in": 0, "tokens_out": 0, "cached": 0,
                          "cost_usd": 0.0, "model": model}}

    usage = res.get("usage_total") or res.get("usage") or {}
    data = _json_object(res.get("content") or "") or {}
    findings = []
    for row in (data.get("findings") or []):
        if not isinstance(row, dict):
            continue
        quote = str(row.get("quote") or "").strip()
        findings.append({"aspect": str(row.get("aspect") or "").strip(),
                         "finding": str(row.get("finding") or "").strip(),
                         "quote": quote[:400]})
    details = usage.get("prompt_tokens_details") or {}
    stats = {
        "model": res.get("model") or model,
        "seconds": round(time.monotonic() - started, 1),
        "tokens_in": int(usage.get("prompt_tokens") or 0),
        "tokens_out": int(usage.get("completion_tokens") or 0),
        "cached": int(details.get("cached_tokens") or 0),
        "cost_usd": call_cost(res.get("model") or model, usage),
        "doc_chars": len(text),
        "mode": mode,
    }
    out = {
        "source": doc.get("source"), "doc_id": doc.get("doc_id"),
        "title": doc.get("title"), "sections": doc.get("sections") or [],
        "best_cos": doc.get("best_cos"), "mode": mode,
        "relevant": data.get("relevant"),
        "summary": str(data.get("summary") or "").strip(),
        "findings": findings,
        "reason": str(data.get("reason") or "").strip(),
        "raw_missing_json": not bool(data),
        "stats": stats,
    }
    _log(user, question, out)
    if not out.get("error"):
        cache_put(key, {k: out[k] for k in
                        ("source", "doc_id", "title", "sections", "best_cos",
                         "relevant", "summary", "findings", "reason", "raw_missing_json",
                         "stats", "mode")})
    return out


def _log(user: dict, question: str, result: dict) -> None:
    """Расход субагента — в общий журнал llm_usage (по нему потом видно, кто сколько сжёг)."""
    stats = result.get("stats") or {}
    user = user or {}
    try:
        con = store.connect()
        try:
            prefix = ""
            if result.get("source") or result.get("doc_id"):
                prefix = f"[{result.get('source')}:{result.get('doc_id')}] "
            store.log_usage(
                con, user_id=user.get("user_id"), username=user.get("username"),
                chat_id=user.get("chat_id"), kind="analysis",
                question=f"{prefix}{question}",
                model=stats.get("model"),
                usage={"prompt_tokens": stats.get("tokens_in"),
                       "completion_tokens": stats.get("tokens_out"),
                       "prompt_tokens_details": {"cached_tokens": stats.get("cached")},
                       "cost": stats.get("cost_usd")},
                elapsed=stats.get("seconds"))
        finally:
            con.close()
    except Exception:                              # noqa: BLE001 — журнал не должен ронять анализ
        pass


# ------------------------------------------------------------ фаза 3: сводка

def _synth_prompt(question: str, aspects: list[str], results: list[dict],
                  cfg: dict, lang: str) -> list[dict]:
    """Промпт сводки. Отклонённые документы в модель НЕ идут.

    Их разбор уже оплачен и лежит в результатах: модели нечего с ними делать, кроме
    как переписать причину отказа, а это лишние токены и риск, что она начнёт
    пересказывать нерелевантное. Список доклеивает код (`_rejected_block`) уже после
    ответа модели — текст отчёта от этого не меняется, а раздел появляется всегда.
    """
    prompts = cfg.get("prompt") or {}
    template = str(prompts.get("synth") or "").strip() or (
        "Ты — аналитик проекта внедрения. Ниже результаты анализа ОТДЕЛЬНЫХ документов "
        "по одному вопросу. Собери единый отчёт.\n"
        "Вопрос: {question}\nАспекты: {aspects}\nЯзык ответа: {language}\n\n"
        "Правила:\n"
        "1. Структура — по аспектам: раздел на аспект. В каждом разделе — что удалось "
        "найти и в каких документах (имя документа в квадратных скобках).\n"
        "2. Опирайся ТОЛЬКО на результаты анализа ниже; ничего не додумывай.\n"
        "3. Если по аспекту ничего нет — скажи это прямо в его разделе.\n"
        "4. Не упоминай документы, которых нет в результатах, и не пиши про них "
        "«нерелевантен»: список рассмотренных и отклонённых документов добавит программа.\n"
        "5. Не пересказывай документы по одному: отчёт нужен по аспектам.\n\n"
        "РЕЗУЛЬТАТЫ:\n{results}\n")
    lang_name = _lang_label(lang)
    filled = (template
              .replace("{question}", question)
              .replace("{aspects}", "; ".join(aspects) or "—")
              .replace("{language}", lang_name)
              .replace("{results}", _results_text(results))
              # шаблон из старой версии профиля мог сохранить {rejected}: не оставляем
              # в промпте голый плейсхолдер и не подсовываем туда отклонённые документы
              .replace("{rejected}", "(список отклонённых документов дописывается "
                                     "программой в конце отчёта)"))
    if "{language}" not in template:
        filled += f"\n\nЯзык ответа — {lang_name}: на нём пиши весь отчёт."
    if "цитат" not in template.lower():
        # Цитаты в сводке не переводятся никогда: переводится только текст отчёта.
        filled += ("\n\nЦитаты из результатов приводи дословно на языке оригинала и НЕ переводи "
                   "их на язык ответа: переводится только сам отчёт, цитаты остаются как "
                   "в документе (коды ФР/ФТ/ЧТЗ, номера и даты — всегда как есть).")
    return [{"role": "user", "content": filled}]


def _results_text(results: list[dict], limit: int = 30000) -> str:
    """Результаты субагентов текстом: компактно, но с цитатами (по ним пишется отчёт)."""
    parts = []
    for n, res in enumerate(results, 1):
        if res.get("error"):
            parts.append(f"[D{n}] {res.get('title')} ({res.get('source')}): ОШИБКА "
                         f"анализа — {res.get('error')}")
            continue
        lines = [f"[D{n}] {res.get('title')} ({res.get('source')}, разделы: "
                 f"{', '.join(res.get('sections') or []) or '—'})",
                 f"    релевантен: {'да' if res.get('relevant') else 'нет'}"
                 + (f" · {res.get('summary')}" if res.get("summary") else "")]
        if res.get("reason"):
            lines.append(f"    причина: {res.get('reason')}")
        for f in (res.get("findings") or [])[:5]:
            quote = (f.get("quote") or "").strip()
            lines.append(f"    - [{f.get('aspect') or 'без аспекта'}] {f.get('finding')}"
                         + (f' · «{quote[:300]}»' if quote else ""))
        parts.append("\n".join(lines))
    text = "\n".join(parts)
    return text[:limit]


def _rejected_block(rejected: list[dict], errors: list[dict] | None = None) -> str:
    """Раздел «Рассмотрены и признаны нерелевантными» — собирает код, не модель.

    Документ, который уже разобран и отклонён, модели больше не нужен: она бы только
    переписала причину своими словами, потратив токены. Раздел доклеивается к готовому
    отчёту (и в отчёт без модели), поэтому в выдаче он есть всегда и в одном формате.
    """
    if not rejected and not errors:
        return ""
    lines = ["## Рассмотрены и признаны нерелевантными"]
    for res in rejected:
        lines.append(f"- [{res.get('title')}] ({res.get('source')}): "
                     f"{res.get('reason') or res.get('summary') or 'ответа нет'}")
    for res in errors or []:
        lines.append(f"- [{res.get('title')}] ({res.get('source')}): "
                     f"анализ не удался — {res.get('error')}")
    return "\n".join(lines)


def _digest(question: str, results: list[dict], aspects: list[str]) -> str:
    """Отчёт без модели: собирается из находок субагентов.

    Нужен в двух случаях, и оба реальные: (1) релевантных документов не нашлось —
    звать модель не над чем, а отчёт всё равно обязателен («смотрели, ответа нет»);
    (2) модель вернула пустой ответ (обрыв, лимит) — результат анализа не должен
    пропадать из выдачи из-за одного неудачного вызова.
    """
    by_aspect: dict[str, list[tuple[str, dict, dict]]] = {}
    for res in results:
        if res.get("error") or res.get("relevant") is False:
            continue
        for finding in res.get("findings") or []:
            aspect = str(finding.get("aspect") or "").strip() or "без аспекта"
            by_aspect.setdefault(aspect, []).append((str(res.get("title") or res.get("doc_id")), res, finding))
    lines = [f"# Отчёт по вопросу: «{question}»", ""]
    if not by_aspect:
        lines.append("По вопросу не нашлось ни одного документа с ответом: "
                     "все рассмотренные материалы признаны нерелевантными.")
        lines.append("")
    order = [a for a in aspects if a in by_aspect] + [a for a in by_aspect if a not in aspects]
    for aspect in order:
        lines.append(f"## {aspect}")
        for title, res, finding in by_aspect[aspect]:
            text = str(finding.get("finding") or "").strip()
            quote = str(finding.get("quote") or "").strip()
            lines.append(f"- [{title}] ({res.get('source')}): {text}"
                         + (f" — «{quote[:300]}»" if quote else ""))
        lines.append("")
    rejected = [r for r in results if r.get("relevant") is False]
    errors = [r for r in results if r.get("error")]
    tail = _rejected_block(rejected, errors)
    if tail:
        lines.append(tail)
    return "\n".join(lines).strip()


def synth(question: str, plan: dict, results: list[dict], cfg: dict,
          *, user: dict | None = None) -> dict:
    """Фаза 3: единый отчёт по аспектам + список отклонённых документов."""
    started = time.monotonic()
    # По умолчанию сводку собирает llm.answer_model, а не llm.chat_model: это сборка
    # готовых находок, а не рассуждение. Замер на 30 документах: reasoning-модель
    # потратила 16.8 тыс. токенов на «размышления», всё равно упёрлась в лимит
    # (обрыв) и стоила $0.053 против $0.013 у обычной — и та же сводка на обычной
    # модели уложилась в один вызов без обрыва.
    model = str(cfg.get("synth_model") or "") or config.ANSWER_MODEL
    aspects = [str(a) for a in (cfg.get("aspects") or []) if str(a).strip()]
    if not aspects:
        aspects = _aspects_from_results(results)
    rejected = [r for r in results if r.get("relevant") is False]
    ok = [r for r in results if r.get("relevant") is not False and not r.get("error")]
    if not ok:
        # звать модель не над чем: все документы отклонены или упали. Отчёт собираем
        # локально — пользователь должен увидеть результат, а не пустоту
        return {"report": _digest(question, results, aspects), "error": "",
                "stats": {"model": "", "seconds": round(time.monotonic() - started, 1),
                          "tokens_in": 0, "tokens_out": 0, "cached": 0, "cost_usd": 0.0},
                "aspects": aspects, "rejected": rejected, "analyzed": 0,
                "fallback": "нет релевантных документов"}
    lang = config.synth_language()
    errors = [r for r in results if r.get("error")]
    messages = _synth_prompt(question, aspects, ok + errors, cfg, lang)
    res: dict = {}
    report, error = "", ""
    attempts = [model] + ([config.ANSWER_MODEL] if config.ANSWER_MODEL
                          and config.ANSWER_MODEL != model else [])
    for name in attempts:
        try:
            res = _chat(messages, model=name, max_tokens=int(cfg.get("synth_max_tokens") or 8000))
            report = (res.get("content") or "").strip()
            truncated = bool((res.get("usage") or {}).get("truncated"))
            error = ""
        except Exception as exc:                  # noqa: BLE001 — сеть/ключ/модель
            report, truncated = "", False
            error = f"{type(exc).__name__}: {exc}"
        if report and not truncated:
            model = name
            break
        if report:
            # ответ есть, но оборван: оставляем его как последний шанс и пробуем ещё раз
            error = error or f"ответ оборван по лимиту ({name})"
    fallback = ""
    if not report:
        # пустой ответ модели — не повод отдавать пустую выдачу
        report = _digest(question, results, aspects)
        fallback = error or "модель вернула пустой ответ"
    # Раздел про отклонённые документы доклеивает код: в промпт они не идут вовсе,
    # а в отчёте появляться обязаны. `_digest` уже содержит этот раздел — не задваиваем.
    tail = _rejected_block(rejected, errors)
    if tail and "Рассмотрены и признаны нерелевантными" not in report:
        report = report.rstrip() + "\n\n" + tail
    usage = res.get("usage_total") or res.get("usage") or {}

    details = usage.get("prompt_tokens_details") or {}
    stats = {"model": res.get("model") or model,
             "seconds": round(time.monotonic() - started, 1),
             "tokens_in": int(usage.get("prompt_tokens") or 0),
             "tokens_out": int(usage.get("completion_tokens") or 0),
             "cached": int(details.get("cached_tokens") or 0),
             "cost_usd": call_cost(res.get("model") or model, usage)}
    _log(user, f"[сводка] {question}", {"stats": stats})
    return {"report": report, "error": error, "stats": stats, "fallback": fallback,
            "aspects": aspects, "rejected": rejected, "analyzed": len(ok)}


def _aspects_from_results(results: list[dict]) -> list[str]:
    """Аспекты, если профиль их не задал: берём из находок субагентов."""
    out: list[str] = []
    for res in results:
        for f in res.get("findings") or []:
            aspect = str(f.get("aspect") or "").strip()
            if aspect and aspect.lower() not in {a.lower() for a in out}:
                out.append(aspect)
    return out[:8]


# --------------------------------------------------- кэш субагентов и прогоны

# Кэш результата анализа ОДНОГО документа: файл на ключ, без общей блокировки —
# субагенты работают параллельно и пишут разные файлы. Ключ включает текст документа,
# модель и шаблон промпта, поэтому переиндексация или правка промпта инвалидируют
# кэш сами, без ручной очистки.

def _run_dir() -> Path:
    path = Path(config.KB_DIR) / "analysis"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _cache_dir() -> Path:
    path = Path(config.KB_DIR) / "cache" / "analysis_docs"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _sha(text: str) -> str:
    return hashlib.sha1((text or "").encode("utf-8", "replace")).hexdigest()


def _doc_cache_key(question: str, doc: dict, text: str, model: str, cfg: dict,
                   lang: str = "") -> str:
    """Ключ кэша: вопрос + документ + ЕГО ТЕКСТ + модель + шаблон + язык/цитаты.

    Хеш текста, а не doc_id: после переиндексации документ с тем же ключом может
    содержать другой текст, и старый анализ к нему не относится. Язык синтеза и
    режим цитат входят в ключ: шаблон от них не меняется, а ответ — да (иначе после
    смены языка вернулся бы старый разбор на прежнем языке).
    """
    prompt = str((cfg.get("prompt") or {}).get("doc") or "")
    try:
        quotes = "1" if config.translate_citations() else "0"
    except Exception:                              # noqa: BLE001
        quotes = "?"
    try:
        cit_lang = str(config.citations_language() or "")
    except Exception:                              # noqa: BLE001
        cit_lang = ""
    raw = "\x1f".join([_sha(" ".join((question or "").lower().split())),
                       str(doc.get("source") or ""), str(doc.get("doc_id") or ""),
                       _sha(text), str(model), _sha(prompt),
                       str(lang or ""), quotes, cit_lang,
                       str(cfg.get("summary_sentences") or "")])
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def cache_get(key: str) -> dict | None:
    path = _cache_dir() / f"{key}.json"
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def cache_put(key: str, payload: dict) -> None:
    path = _cache_dir() / f"{key}.json"
    tmp = path.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        return
    cache_gc()


def cache_gc(limit: int | None = None) -> dict:
    """Кэш в разумных размерах: старые файлы удаляем по mtime."""
    cfg = settings()
    limit = int(limit or cfg.get("cache_max_docs") or 3000)
    files = sorted(_cache_dir().glob("*.json"), key=lambda p: p.stat().st_mtime)
    removed = 0
    for path in (files[:-limit] if len(files) > limit else []):
        try:
            path.unlink()
            removed += 1
        except OSError:
            pass
    return {"files": len(files) - removed, "removed": removed}


def cache_stats() -> dict:
    files = list(_cache_dir().glob("*.json"))
    size = sum(p.stat().st_size for p in files)
    return {"docs": len(files), "mb": round(size / 1048576, 2),
            "dir": str(_cache_dir()), "runs_dir": str(_run_dir()),
            "runs": len(list(_run_dir().glob("*.json")))}


# ------------------------------------------------------------------ прогоны

def save_run(question: str, plan: dict, result: dict, *, run_id: str | None = None) -> str:
    """Кладёт прогон на диск: отчёт можно пересобрать, не платя за анализ снова."""
    run_id = run_id or f"{time.strftime('%Y%m%d_%H%M%S')}_{_sha(question)[:6]}"
    payload = {
        "id": run_id,
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "question": question,
        "aspects": result.get("aspects") or [],
        "plan": {"docs": plan.get("docs") or [], "by_source": plan.get("by_source") or {},
                 "manual_selection": plan.get("manual_selection", False),
                 "filters": plan.get("filters") or {}},
        "results": result.get("results") or [],
        "report": result.get("report") or "",
        "report_fallback": result.get("report_fallback") or "",
        "report_error": result.get("report_error") or "",
        "report_model": (result.get("synth_stats") or {}).get("model") or "",
        "totals": result.get("totals") or {},
        "estimate": result.get("estimate") or {},
        "elapsed": result.get("elapsed"),
        "parallelism": result.get("parallelism"),
    }
    path = _run_dir() / f"{run_id}.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)
    return run_id


def list_runs(limit: int = 20) -> list[dict]:
    """Последние прогоны: дата, вопрос, документов, стоимость, длина отчёта."""
    out = []
    for path in sorted(_run_dir().glob("*.json"), key=lambda p: p.stat().st_mtime,
                       reverse=True)[:limit]:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        out.append({"id": data.get("id") or path.stem,
                    "ts": data.get("ts"), "question": data.get("question"),
                    "docs": len(data.get("results") or []),
                    "report_len": len(data.get("report") or ""),
                    "cost_usd": (data.get("totals") or {}).get("cost_usd"),
                    "model": data.get("report_model") or ""})
    return out


def load_run(run_id: str) -> dict:
    if not re.fullmatch(r"[0-9A-Za-z_.-]+", str(run_id or "")):
        raise ValueError("плохой идентификатор прогона")
    path = _run_dir() / f"{run_id}.json"
    if not path.is_file():
        raise FileNotFoundError(f"прогон {run_id} не найден в {_run_dir()}")
    return json.loads(path.read_text(encoding="utf-8"))


def resynth(run_id: str, *, model: str | None = None, cfg: dict | None = None,
            user: dict | None = None) -> dict:
    """Пересобрать отчёт сохранённого прогона — без повторного анализа документов.

    Платится один вызов сводки. Нужно, когда отчёт вышел пустым/оборванным, когда
    нужна другая модель или после правки шаблона `analysis.prompt.synth`.
    """
    cfg = dict(cfg or settings())
    if model:
        cfg["synth_model"] = model
    run = load_run(run_id)
    results = run.get("results") or []
    summary = synth(run.get("question") or "", run.get("plan") or {}, results, cfg, user=user)
    run["report"] = summary.get("report") or ""
    run["report_fallback"] = summary.get("fallback") or ""
    run["report_error"] = summary.get("error") or ""
    run["report_model"] = (summary.get("stats") or {}).get("model") or ""
    run["synth_stats"] = summary.get("stats") or {}
    run["resynth"] = run.get("resynth") or []
    run["resynth"].append({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                           "model": run["report_model"],
                           "cost_usd": (summary.get("stats") or {}).get("cost_usd")})
    path = _run_dir() / f"{run_id}.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(run, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)
    return {"id": run_id, "report": run["report"], "report_model": run["report_model"],
            "report_fallback": run["report_fallback"], "report_error": run["report_error"],
            "stats": summary.get("stats") or {},
            "rejected": summary.get("rejected") or [],
            "analyzed": summary.get("analyzed")}


# --------------------------------------------------------------------- запуск

def _emitter(emit):
    def send(name: str, payload: dict) -> None:
        if emit is None:
            return
        try:
            emit(name, payload)
        except Exception:                          # noqa: BLE001 — интерфейс не ломает анализ
            pass
    return send


def run(question: str, *, plan: dict | None = None, top_docs: int | None = None,
        sources=None, parallelism: int | None = None, aspects: list[str] | None = None,
        emit=None, user: dict | None = None, no_cache: bool = False,
        **filter_kw) -> dict:
    """Полный цикл: скрининг → параллельный анализ документов → сводный отчёт.

    `plan` можно передать готовым (панель сначала показывает смету и спрашивает
    подтверждение, а не гоняет скрининг дважды).
    """
    cfg = dict(settings())
    if not cfg.get("enabled", True):
        raise RuntimeError("режим «анализ» выключен в профиле (analysis.enabled)")
    if parallelism:
        cfg["parallelism"] = parallelism
    if aspects:
        cfg["aspects"] = aspects
    if no_cache:
        cfg["no_cache"] = True
    send = _emitter(emit)
    started = time.monotonic()

    def send_stage(stage: str, **extra) -> None:
        send("stage", {"stage": stage, **extra})

    send_stage("screen")
    plan = plan or screen(question, top_docs=top_docs, sources=sources, emit=emit, **filter_kw)
    docs = plan.get("docs") or []
    aspects_list = [str(a) for a in (cfg.get("aspects") or aspects or []) if str(a).strip()]
    if not aspects_list:
        aspects_list = [v.get("query") for v in (plan.get("variants") or [])][:3]
    if not docs:
        return {"question": question, "plan": plan, "results": [], "report": "",
                "error": "по фильтрам не нашлось ни одного релевантного документа",
                "stats": {"docs": 0}, "totals": {"cost_usd": 0.0, "seconds": 0.0},
                "elapsed": round(time.monotonic() - started, 1)}

    parallel = max(1, int(cfg.get("parallelism") or 4))
    send_stage("analysis", docs=len(docs), parallelism=parallel)
    results: list[dict] = []
    with ThreadPoolExecutor(max_workers=parallel, thread_name_prefix="kb-analysis") as pool:
        futures = {pool.submit(analyze_doc, question, doc, aspects_list, cfg, user=user): doc
                   for doc in docs}
        for n, future in enumerate(as_completed(futures), 1):
            doc = futures[future]
            try:
                result = future.result()
            except Exception as exc:              # noqa: BLE001 — поток не должен ронять цикл
                result = {"source": doc.get("source"), "doc_id": doc.get("doc_id"),
                          "title": doc.get("title"), "relevant": None,
                          "error": f"{type(exc).__name__}: {exc}",
                          "stats": {"cost_usd": 0.0, "seconds": 0.0,
                                    "tokens_in": 0, "tokens_out": 0}}
            results.append(result)
            send("progress", {"i": n, "n": len(docs), "doc": doc.get("title"),
                              "source": doc.get("source"),
                              "relevant": result.get("relevant")})
            send("doc", result)

    # порядок отчёта — как в плане (по релевантности скрининга), а не по времени готовности
    order = {(str(d.get("source")), str(d.get("doc_id"))): n for n, d in enumerate(docs)}
    results.sort(key=lambda r: order.get((str(r.get("source")), str(r.get("doc_id"))), 10 ** 6))

    send_stage("synth", analyzed=len(results))
    summary = synth(question, plan, results, cfg, user=user)
    totals = {"tokens_in": 0, "tokens_out": 0, "cached": 0, "cost_usd": 0.0, "seconds": 0.0}
    for res in results + [{"stats": summary.get("stats") or {}}]:
        stats = res.get("stats") or {}
        for key in ("tokens_in", "tokens_out", "cached"):
            totals[key] += int(stats.get(key) or 0)
        totals["cost_usd"] += float(stats.get("cost_usd") or 0)
        totals["seconds"] += float(stats.get("seconds") or 0)
    totals["cost_usd"] = round(totals["cost_usd"], 4)
    totals["seconds"] = round(totals["seconds"], 1)

    cached_n = len([r for r in results if r.get("cached")])
    out = {
        "question": question,
        "plan": plan,
        "results": results,
        "cached": cached_n,
        "report": summary.get("report") or "",
        "report_error": summary.get("error") or "",
        "report_fallback": summary.get("fallback") or "",
        "synth_stats": summary.get("stats") or {},
        "aspects": summary.get("aspects") or aspects_list,
        "rejected": [{"title": r.get("title"), "source": r.get("source"),
                      "reason": r.get("reason") or r.get("summary")} for r in summary.get("rejected") or []],
        "analyzed": summary.get("analyzed"),
        "totals": totals,
        "estimate": plan.get("estimate") or {},
        "elapsed": round(time.monotonic() - started, 1),
        "parallelism": parallel,
    }
    # прогон на диск: отчёт пересобирается без повторного анализа документов
    try:
        out["run_id"] = save_run(question, plan, out)
    except Exception as exc:                      # noqa: BLE001 — сохранение не должно ломать выдачу
        out["run_save_error"] = f"{type(exc).__name__}: {exc}"
    # Кадр `answer` НЕ отправляем: его шлёт интерфейс (сервер — один раз, с total_ms).
    # Два источника одного события давали в панели отчёт и список нерелевантных дважды.
    return out


# --------------------------------------------------------------------- отчёты

def format_plan(plan: dict) -> str:
    """Смета и список документов — то, что видит пользователь до подтверждения."""
    est = plan.get("estimate") or {}
    lines = [f"Найдено документов: {len(plan.get('docs') or [])} "
             f"(кандидатов {plan.get('candidates')}, отброшено по порогу "
             f"{plan.get('dropped_below_threshold')}, поисков {plan.get('searches')})"]
    if plan.get("by_source"):
        lines.append("по источникам: " + ", ".join(
            f"{k} — {v}" for k, v in sorted(plan["by_source"].items(), key=lambda kv: -kv[1])))
    lines.append("")
    for n, doc in enumerate(plan.get("docs") or [], 1):
        row = next((r for r in est.get("rows") or []
                    if r.get("doc_id") == doc.get("doc_id")), {})
        lines.append(f"{n:2d}. [{doc.get('source')}] {doc.get('title')}")
        lines.append(f"    разделы: {', '.join(doc.get('sections') or []) or '—'}"
                     f" · cos {doc.get('best_cos')} · фрагментов {doc.get('hits')}"
                     f" · режим анализа: {row.get('mode', '—')}")
    lines.append("")
    lines.append(f"Оценка: {est.get('docs')} документов — около {est.get('seconds')} с "
                 f"при параллельности {est.get('parallelism')}, "
                 f"токенов ≈ {est.get('tokens_in')} вход / {est.get('tokens_out')} выход, "
                 f"стоимость ≈ ${est.get('cost_usd')} "
                 f"(модель {est.get('model')}, сводка — {est.get('synth_model')})")
    if plan.get("failed"):
        lines.append("сбои поиска: " + "; ".join(plan["failed"][:3]))
    return "\n".join(lines)


def stats_table(result: dict) -> str:
    """Техническая статистика субагентов: токены, время, стоимость — по каждому документу."""
    rows = [("документ", "релев.", "ток.вх", "ток.вых", "с", "$")]
    for res in result.get("results") or []:
        stats = res.get("stats") or {}
        title = f"[{res.get('source')}] {str(res.get('title'))[:44]}"
        if res.get("cached"):
            title += " (кэш)"
        rows.append((title,
                     "да" if res.get("relevant") else ("нет" if res.get("relevant") is False
                                                        else ("ошибка" if res.get("error") else "—")),
                     str(stats.get("tokens_in") or 0), str(stats.get("tokens_out") or 0),
                     str(stats.get("seconds") or 0), f"{float(stats.get('cost_usd') or 0):.4f}"))
    summary = (result.get("totals") or {})
    rows.append(("СВОДКА", "", str(summary.get("tokens_in") or 0),
                 str(summary.get("tokens_out") or 0), str(summary.get("seconds") or 0),
                 f"{float(summary.get('cost_usd') or 0):.4f}"))
    widths = [max(len(r[i]) for r in rows) for i in range(6)]
    out = []
    for n, row in enumerate(rows):
        out.append("  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)))
        if n == 0:
            out.append("  ".join("-" * w for w in widths))
    return "\n".join(out)


def format_report(result: dict) -> str:
    """Полный отчёт для CLI: смета, статистика субагентов, сводка, отклонённые."""
    parts = [result.get("report") or "(сводка не получена)"]
    if result.get("report_error"):
        parts.append(f"\n[сводка не собралась: {result['report_error']}]")
    parts.append("\n\n--- статистика анализа ---\n" + stats_table(result))
    if result.get("rejected"):
        parts.append("\n--- рассмотрены и признаны нерелевантными ---")
        for row in result["rejected"]:
            parts.append(f"- [{row.get('source')}] {row.get('title')}: {row.get('reason') or '—'}")
    return "\n".join(parts)
