# -*- coding: utf-8 -*-
"""Режим «исследование»: вопрос → план → несколько поисков → слияние → синтез.

Отличие от `ask`: там один поиск и один синтез, здесь вопрос разбирается на
аспекты, по каждому ищется отдельно, выдача сливается RRF, а ответ строится по
разделам плана — с явным перечислением того, чего в базе нет. Это режим
«разобраться в теме», а не «найти один факт».

Модуль — оркестратор: поиск, группировка фрагментов, контекст, правила цитат и
языка берутся из `search.py` и `ask.py`; лимиты и тексты промптов — из
`project.yaml` → `research:`. Своей логики ранжирования и нарезки здесь нет,
иначе она разъедется с обычным поиском.

События для интерфейсов (`emit(name, payload)`): stage, plan, progress, merged.
`merged` отдаёт СЫРЫЕ фрагменты — в JSON их превращает вызывающий слой
(`service.research`), чтобы веб получал те же карточки, что и обычный поиск.
"""
from __future__ import annotations

import json
import re
import time

from . import ask as ask_mod
from . import config, embed, project_config, search

# Служебные слова вопроса: в эвристическом плане (когда модель недоступна) они
# только размывают запрос. Лемматизатор здесь не нужен — план черновой.
_STOP = {
    "как", "какие", "какой", "какая", "каких", "каком", "что", "чем", "где", "когда",
    "почему", "зачем", "кто", "кого", "сколько", "можно", "нужно", "надо", "есть",
    "было", "были", "будет", "это", "этот", "эта", "эти", "для", "про", "при", "над",
    "под", "без", "или", "если", "чтобы", "также", "расскажи", "опиши", "объясни",
    "сравни", "покажи", "найди", "подробно", "кратко", "вообще", "все", "всех",
    "the", "and", "for", "with", "what", "how", "why", "when", "which", "that",
    "this", "are", "was", "were", "does", "do", "did", "can", "you", "about",
}


def settings() -> dict:
    """Действующие настройки режима (профиль → умолчания)."""
    return config.research_settings()


def enabled() -> bool:
    """Включён ли режим в профиле (общий выключатель для всех интерфейсов)."""
    return bool(settings().get("enabled", True))


def bot_enabled() -> bool:
    """Доступна ли команда `/research` в Telegram-боте (отдельный выключатель)."""
    return bool(settings().get("bot", True)) and enabled()


# --------------------------------------------------------------------- план

def _chat(messages: list[dict], *, model: str, max_tokens: int,
          temperature: float = 0.1, attempts: int = 2) -> dict:
    """Вызов модели с повтором на увеличенном лимите.

    У reasoning-моделей рассуждение может съесть ВЕСЬ лимит: приходит пустой
    `content` и `finish_reason=length` (замер: 1200 токенов целиком ушли в
    reasoning и план не вернулся вовсе). Поэтому второй заход идёт с удвоенным
    лимитом, а расход складывается по всем попыткам — иначе он теряется.
    """
    usage: dict = {}
    res: dict = {}
    budget = int(max_tokens)
    for attempt in range(max(1, attempts)):
        res = embed.chat(messages, model=model, max_tokens=budget,
                         temperature=temperature if attempt == 0 else 0.3)
        _merge_usage(usage, res.get("usage"))
        if (res.get("content") or "").strip():
            break
        budget *= 2
    res["usage_total"] = usage
    return res


def _json_object(raw: str) -> dict | None:
    """Первый JSON-объект из ответа модели (обёртки ```json и пояснения не мешают)."""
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


def _clean_query(text) -> str:
    """Запрос из плана: без кавычек, нумерации и хвостовых пояснений."""
    q = str(text or "").strip()
    q = re.sub(r"^\s*(?:\d+[.)]|[-*•])\s*", "", q)
    q = q.strip("«»\"'“”„‘’ .?!,;:")
    q = re.sub(r"\s+", " ", q)
    return q[:180]


def _keywords(text: str, limit: int = 4) -> str:
    """Ключевые слова вопроса — основа чернового плана и упрощения запроса."""
    words = re.findall(r"[A-Za-zА-Яа-яЁё0-9][\w\-.]{2,}", text or "")
    picked: list[str] = []
    for word in words:
        low = word.lower()
        if len(low) < 4 or low in _STOP:
            continue
        if low not in picked:
            picked.append(low)
    return " ".join(picked[:limit])


def _heuristic_plan(question: str, facets: list[str], cap: int) -> dict:
    """План без модели: вопрос, ключевые слова и первые аспекты.

    Нужен, когда провайдер модели недоступен или вернул не JSON: режим обязан
    выдать хоть какой-то поиск, а не упасть.
    """
    base = re.sub(r"^\s*(?:какие|какой|какая|каких|что|как|где|когда|почему|зачем|"
                  r"чем|кто|сколько|how|what|where|when|why|which)\s+",
                  "", question.strip().rstrip("?.! "), flags=re.IGNORECASE)
    terms = _keywords(question)
    out: list[dict] = []
    if base:
        out.append({"q": _clean_query(base), "aspect": "вопрос целиком"})
    if terms:
        out.append({"q": terms, "aspect": "ключевые слова"})
    for facet in facets[:2]:
        if terms and len(out) < cap:
            out.append({"q": _clean_query(f"{terms} {facet}"), "aspect": facet})
    if not out:
        out.append({"q": _clean_query(question), "aspect": "вопрос целиком"})
    return {"subqueries": out[:cap], "source": "heuristic", "shape": ""}


def make_plan(question: str, *, max_subqueries: int | None = None,
              model: str | None = None, use_model: bool = True,
              ai: bool = False) -> dict:
    """Разобрать вопрос на 2–N поисковых запросов-аспектов.

    Сначала модель (дешёвая по умолчанию), при любом сбое — эвристика. План
    кэшируется вызывающим слоем не здесь: у CLI/бота он одноразовый.

    `ai=True` — флаг «ИИ-поиск»: список аспектов профиля НЕ используется, модель
    сама понимает смысл вопроса и сама называет аспекты (`prompt.plan_ai`).
    `facets` остаются подсказкой только для обычного плана.
    """
    cfg = settings()
    cap = max(2, int(max_subqueries or cfg.get("max_subqueries") or 5))
    facets = [] if ai else [str(x).strip() for x in (cfg.get("facets") or [])
                            if str(x).strip()]
    plan = {"question": question, "shape": "", "subqueries": [], "source": "",
            "facets": facets, "ai": bool(ai), "reason": ""}
    if not use_model:
        plan.update(_heuristic_plan(question, facets, cap))
        plan["reason"] = "план без модели"
        return plan

    prompt = (cfg.get("prompt") or {}).get("plan_ai" if ai else "plan") or ""
    if ai and not str(prompt).strip():
        # профиль старше флага «ИИ-поиск»: своего шаблона ещё нет — берём общий,
        # но facets в него не подставляем, модель определит аспекты сама
        prompt = (cfg.get("prompt") or {}).get("plan") or ""
    if "{question}" not in str(prompt):
        # промпт из профиля могли отредактировать и потерять плейсхолдер: без него
        # модель получает задание без самого вопроса и возвращает пустой план
        prompt = str(prompt) + "\n\nВопрос: {question}"
    hints = (", ".join(facets) if facets
             else ("определи сам по смыслу вопроса" if ai else "основные аспекты темы"))
    user = (str(prompt).replace("{question}", question)
            .replace("{max}", str(cap))
            .replace("{facets}", hints)
            .replace("{INTRO}", project_config.project_intro()))
    plan_model = (model or cfg.get("plan_model") or config.CHEAP_MODEL or config.CHAT_MODEL)
    try:
        res = _chat([{"role": "user", "content": user}], model=plan_model,
                    max_tokens=2000, temperature=0.1, attempts=3)
        data = _json_object(res.get("content") or "")
    except Exception as exc:                       # noqa: BLE001 — сеть/ключ/модель
        plan.update(_heuristic_plan(question, facets, cap))
        plan["reason"] = f"план моделью недоступен ({type(exc).__name__}) — взят черновой"
        return plan

    raw = data.get("subqueries") if isinstance(data, dict) else None
    said = [str(x).strip() for x in ((data or {}).get("aspects") or [])
            if str(x).strip()] if isinstance(data, dict) else []
    subs: list[dict] = []
    seen: set[str] = set()
    for item in (raw or []):
        if isinstance(item, dict):
            q, aspect = item.get("q") or item.get("query"), item.get("aspect") or ""
        else:
            q, aspect = item, ""
        q = _clean_query(q)
        if len(q) < 3:
            continue
        key = q.lower().replace("ё", "е")
        if key in seen:
            continue
        seen.add(key)
        # имя аспекта: своё у запроса → из списка плана → из списка профиля
        fallback = ""
        if len(subs) < len(facets):
            fallback = facets[len(subs)]
        elif len(subs) < len(said):
            fallback = said[len(subs)]
        subs.append({"q": q, "aspect": _clean_query(aspect) or fallback})
        if len(subs) >= cap:
            break
    if not subs:
        plan.update(_heuristic_plan(question, facets, cap))
        plan["reason"] = "модель вернула план без запросов — взят черновой"
        plan["usage"] = res.get("usage_total") or res.get("usage") or {}
        return plan
    plan.update({"subqueries": subs, "source": "model",
                 "shape": str((data or {}).get("shape") or "").strip()[:300],
                 "aspects": said[:cap],
                 "reason": (f"ИИ-поиск: аспекты определила модель {plan_model}"
                            if ai else f"план моделью {plan_model}"),
                 "usage": res.get("usage_total") or res.get("usage") or {},
                 "model": res.get("model") or plan_model})
    return plan


# ------------------------------------------------------------------ поиски

def _filters(**kw) -> dict:
    """Только заданные фильтры — `search.hybrid` не любит None в списках."""
    return {key: value for key, value in kw.items() if value not in (None, "", [], ())}


def _simplify(query: str) -> str:
    """Запрос для повторного прохода по пустому аспекту: 2–3 ключевых слова."""
    return _keywords(query, limit=3)


def _add_hits(item: dict, hits: list[dict]) -> int:
    """Добавить фрагменты аспекта без дублей по id. Возвращает число новых."""
    added = 0
    for hit in hits:
        hid = hit.get("id")
        if hid is None or hid in item["_ids"]:
            continue
        item["_ids"].add(hid)
        item["hits"].append(hit)
        added += 1
    return added


def merge(aspects: list[dict], *, max_fragments: int = 20, max_per_doc: int = 2,
          rrf_k: int = 60) -> list[dict]:
    """Слияние выдачи подзапросов: RRF + квоты на документ.

    RRF, а не `max(cos)`: у разных подзапросов разные распределения косинуса, и
    один «жирный» запрос иначе забирает весь контекст. Квота на документ нужна,
    чтобы одно ЧТЗ на 200 фрагментов не вытеснило остальные источники.
    """
    scores: dict[int, float] = {}
    first: dict[int, dict] = {}
    aspect_of: dict[int, str] = {}
    for item in aspects:
        for rank, hit in enumerate(item.get("hits") or [], 1):
            hid = hit.get("id")
            if hid is None:
                continue
            scores[hid] = scores.get(hid, 0.0) + 1.0 / (rrf_k + rank)
            first.setdefault(hid, hit)
            aspect_of.setdefault(hid, item.get("aspect") or "")

    def doc_key(hit: dict):
        return (hit.get("source"), hit.get("doc_id") or hit.get("doc_title"))

    picked: list[dict] = []
    per_doc: dict[tuple, int] = {}
    taken: set[int] = set()

    def take(hid: int) -> bool:
        if hid in taken or len(picked) >= max_fragments:
            return False
        hit = first[hid]
        key = doc_key(hit)
        if per_doc.get(key, 0) >= max_per_doc:
            return False
        item = dict(hit)
        item["rrf"] = round(scores[hid], 6)
        item["aspect"] = aspect_of.get(hid) or ""
        picked.append(item)
        taken.add(hid)
        per_doc[key] = per_doc.get(key, 0) + 1
        return True

    # 1) по одному лучшему фрагменту на каждый аспект: покрытие важнее глубины
    for item in aspects:
        for hit in item.get("hits") or []:
            if hit.get("id") is not None and take(hit["id"]):
                break
    # 2) остальное — по общему баллу
    for hid in sorted(scores, key=lambda x: (-scores[x], -(first[x].get("cos") or 0))):
        take(hid)
    return picked


def _coverage(aspects: list[dict]) -> list[dict]:
    """Что нашлось по каждому аспекту: сколько фрагментов и документов."""
    out = []
    for item in aspects:
        hits = item.get("hits") or []
        docs = {(h.get("source"), h.get("doc_id") or h.get("doc_title")) for h in hits}
        state = "skipped" if item.get("skipped") else ("ok" if hits else "empty")
        out.append({"aspect": item.get("aspect") or "",
                    "queries": list(item.get("queries") or []),
                    "found": len(hits), "docs": len(docs),
                    "refined": bool(item.get("refined")),
                    "state": state})
    return out


# ------------------------------------------------------------------- синтез

def _system_prompt(lang: str | None, translate_quotes: bool | None) -> str:
    """Системный промпт исследования: правила профиля + язык и цитаты из `llm.*`."""
    cfg = settings()
    code = (lang or config.synth_language()).strip().lower()
    quotes = (config.translate_citations() if translate_quotes is None
              else bool(translate_quotes))
    phrases = config.refusal_phrases(code)
    template = (cfg.get("prompt") or {}).get("synth") or ""
    return (str(template)
            .replace("{INTRO}", project_config.project_intro())
            .replace("{NO_ANSWER}", phrases.get("no_answer") or "")
            .replace("{LANG_RULES}", ask_mod._lang_rules(code))
            .replace("{QUOTE_RULES}", ask_mod._quote_rules(
                quotes, code, config.citations_language())))


def _user_prompt(question: str, plan: dict, coverage: list[dict], groups: list[dict],
                 hint: str | None = None) -> str:
    lines = [f"Исследовательский вопрос: {question}", "", "План исследования:"]
    for i, sub in enumerate(plan.get("subqueries") or [], 1):
        aspect = sub.get("aspect") or "аспект"
        lines.append(f"{i}. {aspect}: поиск «{sub.get('q')}»")
    words = {"ok": "найдено", "empty": "не найдено", "skipped": "не искалось (лимит времени)"}
    parts = []
    for item in coverage:
        tail = f" ({item.get('found')} фрагм.)" if item.get("state") == "ok" else ""
        parts.append(f"{item.get('aspect') or 'аспект'} — {words.get(item.get('state'), '—')}{tail}")
    lines += ["", "Покрытие поиска: " + "; ".join(parts) if parts else "", ""]
    if hint:
        lines += [f"Указание к ответу: {hint}", ""]
    lines += ["Источники:", "", ask_mod._context(groups)]
    return "\n".join(lines)


def _merge_usage(dst: dict, src: dict | None) -> dict:
    """Сложить расход нескольких вызовов модели (план + уточнение + синтез)."""
    for key, value in (src or {}).items():
        if isinstance(value, dict):
            bucket = dst.setdefault(key, {})
            for k2, v2 in value.items():
                if isinstance(v2, (int, float)):
                    bucket[k2] = bucket.get(k2, 0) + v2
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            dst[key] = dst.get(key, 0) + value
    return dst


def _strip_refusal(text: str, code: str) -> tuple[str, bool]:
    """Снять префикс NOTFOUND и ссылки при отказе — как в обычном синтезе."""
    if not text.upper().startswith("NOTFOUND"):
        return text, False
    phrases = config.refusal_phrases(code)
    body = text[len("NOTFOUND"):].lstrip(" :—-\n")
    body = re.sub(r"\s*\[S\d+\]", "", body)
    body = re.sub(r"\(\s*S\d+\s*,?\s*\)", "", body)
    body = re.sub(r"\s\bS\d+\b", "", body)
    body = re.sub(r"\s+([.,;])", r"\1", body)
    return ((phrases.get("no_answer") or "") + (" " + body if body else "")).strip(), True


# --------------------------------------------------------------------- запуск

def run(question: str, *, k: int | None = None, source=None, chtz=None, fr=None,
        date_from=None, date_to=None, project=None, author=None,
        has_attachments=None, doc_id=None, section=None, under=None,
        author_role=None, threshold: float | None = None,
        lang: str | None = None, translate_quotes: bool | None = None,
        model: str | None = None, max_subqueries: int | None = None,
        plan: dict | None = None, plan_only: bool = False,
        ai: bool = False,
        synth_hint: str | None = None, emit=None, docs=None) -> dict:
    """Провести исследование вопроса по базе.

    `emit(name, payload)` получает события для интерфейсов: `stage` (plan/search/
    synth), `plan`, `progress` (i, n, q), `merged` (сырые фрагменты + покрытие).
    `plan_only=True` — остановиться после плана (кнопка «показать план»).
    `ai=True` — «ИИ-поиск»: аспекты определяет модель по смыслу вопроса.
    `synth_hint` — короткое указание к ответу (бот просит компактнее).
    """
    cfg = settings()
    if not cfg.get("enabled", True):
        raise RuntimeError("режим «исследование» выключен в профиле (research.enabled)")
    started = time.monotonic()
    budget = float(cfg.get("time_budget_s") or 150)
    kq = int(k or cfg.get("k_per_query") or 4)
    thr = config.COS_THRESHOLD if threshold is None else float(threshold)

    def send(name: str, payload: dict) -> None:
        if emit is None:
            return
        try:
            emit(name, payload)
        except Exception:                          # noqa: BLE001 — интерфейс не должен ломать поиск
            pass

    code = (lang or config.synth_language()).strip().lower()
    quotes = (config.translate_citations() if translate_quotes is None
              else bool(translate_quotes))
    base = {"question": question, "lang": code, "translate_citations": quotes,
            "plan_only": bool(plan_only)}

    send("stage", {"stage": "plan"})
    plan = plan or make_plan(question, max_subqueries=max_subqueries, ai=ai)
    send("plan", plan)
    if plan_only:
        return {**base, "plan": plan, "coverage": [], "hits": [], "groups": [],
                "answer": "", "found": False, "usage": {}, "aspects_ok": 0,
                "aspects_total": len(plan.get("subqueries") or []), "partial": False,
                "elapsed": time.monotonic() - started}

    filters = _filters(source=source, chtz=chtz, fr=fr, date_from=date_from,
                       date_to=date_to, project=project, author=author,
                       has_attachments=has_attachments, doc_id=doc_id,
                       section=section, under=under, author_role=author_role,
                       docs=docs)
    usage = _merge_usage({}, plan.get("usage"))

    send("stage", {"stage": "search"})
    aspects: list[dict] = []
    by_aspect: dict[str, dict] = {}
    subs = plan.get("subqueries") or []
    for sub in subs:
        query = (sub.get("q") or "").strip()
        if not query:
            continue
        aspect = (sub.get("aspect") or "").strip()
        item = by_aspect.get(aspect.lower())
        if item is None:
            item = {"aspect": aspect, "queries": [], "hits": [], "_ids": set()}
            by_aspect[aspect.lower()] = item
            aspects.append(item)
        if time.monotonic() - started > budget:
            item["skipped"] = True
            continue
        send("progress", {"i": len(item["queries"]) + 1, "n": len(subs),
                          "q": query, "aspect": aspect})
        try:
            hits = search.hybrid(query, k=kq, threshold=thr, **filters)
        except Exception as exc:                   # noqa: BLE001 — один аспект не должен ронять всё
            hits = []
            item["error"] = f"{type(exc).__name__}: {exc}"
        item["queries"].append(query)
        _add_hits(item, hits)

    # один раунд уточнения по пустым аспектам: не больше двух доп. запросов
    if int(cfg.get("refine_rounds") or 0) > 0:
        extra = 0
        for item in aspects:
            if extra >= 2 or time.monotonic() - started > budget:
                break
            if item["hits"] or item.get("skipped"):
                continue
            source_q = item["queries"][0] if item["queries"] else question
            simple = _simplify(source_q)
            if not simple or simple in item["queries"]:
                continue
            send("progress", {"i": len(subs), "n": len(subs), "q": simple,
                              "aspect": item["aspect"], "refine": True})
            try:
                hits = search.hybrid(simple, k=kq, threshold=thr, **filters)
            except Exception:                      # noqa: BLE001
                hits = []
            item["queries"].append(simple)
            item["refined"] = True
            _add_hits(item, hits)
            extra += 1

    merged = merge(aspects, max_fragments=int(cfg.get("max_fragments") or 20),
                   max_per_doc=int(cfg.get("max_per_doc") or 2),
                   rrf_k=int(config.RRF_K or 60))
    coverage = _coverage(aspects)
    ok = sum(1 for c in coverage if c["state"] == "ok")
    total = len(coverage)
    send("merged", {"hits": merged, "coverage": coverage, "plan": plan,
                    "aspects_ok": ok, "aspects_total": total})

    if not merged:
        phrases = config.refusal_phrases(code)
        answer = phrases.get("no_answer_empty") or ""
        elapsed = time.monotonic() - started
        # план уже стоил денег: расход должен попасть в журнал, даже если ответа нет
        ask_mod.LAST.clear()
        ask_mod.LAST.update({"usage": usage, "model": "", "elapsed": elapsed,
                             "question": question, "kind": "research"})
        return {**base, "plan": plan, "coverage": coverage, "hits": [], "groups": [],
                "answer": answer, "found": False, "usage": usage,
                "aspects_ok": 0, "aspects_total": total, "partial": bool(total),
                "elapsed": elapsed}

    groups = ask_mod.group_hits(merged, question=question)
    send("stage", {"stage": "synth", "found": len(merged)})
    partial = ok < total
    user = _user_prompt(question, plan, coverage, groups, hint=synth_hint)
    res = _chat(
        [{"role": "system", "content": _system_prompt(code, quotes)},
         {"role": "user", "content": user}],
        model=model or cfg.get("synth_model") or config.CHAT_MODEL,
        max_tokens=int(cfg.get("max_tokens") or 6000), temperature=0.2, attempts=2)
    _merge_usage(usage, res.get("usage_total") or res.get("usage"))
    text, refused = _strip_refusal((res.get("content") or "").strip(), code)
    text = ask_mod._expand_chtz(text)
    elapsed = time.monotonic() - started

    # расход пишем в тот же журнал, что и обычный ответ: `log_ask` читает LAST
    ask_mod.LAST.clear()
    ask_mod.LAST.update({"usage": usage, "model": res.get("model") or "", "elapsed": elapsed,
                         "question": question, "kind": "research",
                         "t_llm_ms": round(elapsed * 1000)})
    return {**base, "plan": plan, "coverage": coverage, "hits": merged, "groups": groups,
            "answer": text, "found": not refused, "usage": usage,
            "model": res.get("model") or "",
            "aspects_ok": ok, "aspects_total": total, "partial": partial,
            "searches": [{"aspect": it["aspect"], "queries": list(it["queries"]),
                          "found": len(it["hits"]), "skipped": bool(it.get("skipped"))}
                         for it in aspects],
            "elapsed": elapsed}


def format_plan(plan: dict) -> str:
    """План человекочитаемо: для CLI, TUI и сообщения бота."""
    subs = plan.get("subqueries") or []
    if not subs:
        return "план пуст"
    lines = [f"план поиска ({len(subs)} аспект.):"]
    for i, sub in enumerate(subs, 1):
        aspect = sub.get("aspect") or "аспект"
        lines.append(f"  {i}. {aspect} — «{sub.get('q')}»")
    if plan.get("reason"):
        lines.append(f"  ({plan['reason']})")
    return "\n".join(lines)


def format_coverage(coverage: list[dict], ok: int | None = None, total: int | None = None) -> str:
    """Покрытие: какие аспекты закрыты материалами, какие нет."""
    if not coverage:
        return ""
    ok = ok if ok is not None else sum(1 for c in coverage if c["state"] == "ok")
    total = total if total is not None else len(coverage)
    lines = [f"покрытие: {ok} из {total} аспектов"]
    for item in coverage:
        mark = {"ok": "есть", "empty": "нет", "skipped": "не искалось"}.get(item["state"], "—")
        lines.append(f"  · {item['aspect'] or 'аспект'} — {mark}"
                     + (f", фрагм. {item['found']}" if item["state"] == "ok" else ""))
    return "\n".join(lines)
