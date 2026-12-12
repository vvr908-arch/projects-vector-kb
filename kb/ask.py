"""Ответ на вопрос по найденным фрагментам с обязательными цитатами."""
from __future__ import annotations

import functools
import json
import re
import time

from . import config, embed, project_config, search, store


def _cost(value) -> str:
    """Стоимость вызова в долларах: коротко, без хвоста из float-погрешности."""
    try:
        return f"{float(value):.6f}".rstrip("0").rstrip(".")
    except (TypeError, ValueError):
        return str(value)



def _system_prompt(lang: str | None = None,
                   translate_quotes: bool | None = None) -> str:
    """Системный промпт: проект, язык синтеза и режим цитат — из профиля/запроса."""
    code = (lang or config.synth_language()).strip().lower()
    quotes = config.translate_citations() if translate_quotes is None else bool(translate_quotes)
    return (SYSTEM.replace("{INTRO}", project_config.project_intro())
                  .replace("{NO_ANSWER}", _phrase(REFUSAL, code))
                  .replace("{LANG_RULES}", _lang_rules(code))
                  .replace("{QUOTE_RULES}", _quote_rules(quotes, code)))


def _lang_name(code: str) -> str:
    return str(config.languages().get(code) or code)


def _lang_rules(code: str) -> str:
    """Финальный абзац промпта: на каком языке писать ответ."""
    if code == "auto":
        return ("Пиши на языке вопроса; если он неочевиден — по-русски. Кратко, без "
                "вступлений; до 12 строк, если не просят подробнее.")
    if code == "ru":
        return ("Пиши по-русски, кратко, без вступлений; до 12 строк, если не просят "
                "подробнее.")
    return (f"Пиши ответ на языке: {_lang_name(code)} (код {code}). Коды ФР/ФТ/ЧТЗ, "
            "номера, даты, формулы и точные наименования объектов переписывай как в "
            "источнике и не переводи. Кратко, без вступлений; до 12 строк, если не "
            "просят подробнее.")


def _quote_rules(translate: bool, code: str) -> str:
    """Правило о цитатах: дословно в оригинале или с переводом на язык синтеза."""
    if not translate:
        return ("Цитаты из фрагментов приводи дословно на языке оригинала и не переводи "
                "их; перевод уместен только по прямой просьбе.")
    target = "язык ответа" if code == "auto" else f"язык синтеза ({_lang_name(code)})"
    return (f"Каждую дословную цитату из фрагмента переводи на {target}: сначала перевод "
            "в кавычках, затем оригинал в скобках. Коды ФР/ФТ/ЧТЗ, номера, даты, формулы "
            "и наименования объектов не переводи.")


SYSTEM = """Ты — ассистент по проекту внедрения {INTRO}. Отвечай ТОЛЬКО по приведённым фрагментам.
Правила:
1. Каждое утверждение помечай ссылкой на фрагмент: [S1], [S2].
2. Если в фрагментах нет ответа — скажи прямо: «{NO_ANSWER}» и укажи, каких данных не хватает. Не додумывай.
3. Если фрагменты противоречат друг другу — покажи оба и отметь расхождение.
4. Коды ФР, ФТ, ЧТЗ, номера страниц и наименования объектов переписывай точно, как во фрагменте.
5. При каждом упоминании технического задания пиши его полное имя: «ЧТЗ <код ЧТЗ> <коды ФР>», например «ЧТЗ ШЛГ05 ТПП03», «ЧТЗ КАВ14 ПРД165». Голый код ЧТЗ («ШЛГ05») без слова «ЧТЗ» и без номеров ФР недопустим. Если ФР у задания несколько — перечисли все через запятую.
5а. Если в источнике есть формула или правило расчёта — приводи её дословно, не пересказывая.
6. Если спрашивают «кто», «когда», «сколько» — приводи значение из фрагмента дословно (имя, дату, число), не заменяя обобщением.
7. Пометки «ответственный», «отв.», «задача на» — приводи с именем точно; если имени нет, так и скажи.
8. Ссылайся только на те источники, где действительно есть ответ. Не перечисляй остальные и не пиши, что в них «упоминаний нет».
9. Если в источниках нет ответа — начни ответ ровно со слова NOTFOUND, затем одной строкой объясни, чего не хватает. В этом случае не перечисляй источники и не пересказывай их содержимое.
10. {QUOTE_RULES}

{LANG_RULES}"""


LAST: dict = {}   # последний вызов модели: для учёта расхода в боте и CLI

# Служебные фразы отказа: их пишет код, а не модель, поэтому язык синтеза
# подставляется здесь. Незнакомый язык — английский вариант: он нейтральнее.
REFUSAL = {
    "ru": "В доступных материалах ответа нет.",
    "en": "No answer in the available materials.",
}
REFUSAL_EMPTY = {
    "ru": "В доступных материалах ответа нет: поиск не нашёл релевантных фрагментов.",
    "en": "No answer in the available materials: the search found no relevant fragments.",
}
REFUSAL_DOC = {
    "ru": "В материалах по этому документу описания нет.",
    "en": "The materials for this document do not describe it.",
}


def _phrase(bank: dict[str, str], code: str) -> str:
    return bank.get(code) or bank["en"]


FR_TAIL = (r"(?:\s+[А-ЯЁ]{2,4}\d{2,3}(?:[._]\d+)?"
           r"(?:[.,]\s*[А-ЯЁ]{2,4}\d{2,3}(?:[._]\d+)?)*)?")

CODE_RE = re.compile(r"(?<![\wА-ЯЁа-яё])([А-ЯЁ]{2,4}\d{2,3}(?:[._]\d+)?)" + FR_TAIL
                     + r"(?![\wА-ЯЁа-яё])")


@functools.lru_cache(maxsize=1)
def _chtz_fr() -> dict[str, str]:
    """Карта «код ЧТЗ → коды ФР» из индекса: нужна для полного имени задания."""
    con = store.connect()
    out: dict[str, list[str]] = {}
    try:
        for row in con.execute("SELECT chtz, fr_codes FROM chunks "
                               "WHERE chtz IS NOT NULL AND IFNULL(fr_codes,'') <> ''"):
            code = str(row["chtz"]).strip().upper()
            if not code:
                continue
            bucket = out.setdefault(code, [])
            for fr in (row["fr_codes"] or "").split(","):
                fr = fr.strip()
                if fr and fr not in bucket:
                    bucket.append(fr)
    finally:
        con.close()
    return {code: ",".join(frs) for code, frs in out.items()}


def _expand_chtz(text: str) -> str:
    """Приводит упоминания ЧТЗ к полной форме «ЧТЗ <код> <ФР>».

    Один проход по тексту: уже вставленные имена повторно не обрабатываются,
    коды ФР и прочие коды не затрагиваются. Правило в промпте модель выполняет
    не всегда, поэтому подстановка детерминированная.
    """
    mapping = _chtz_fr()
    if not mapping or not text:
        return text

    def repl(m: re.Match) -> str:
        code = m.group(1).upper()
        frs = mapping.get(code)
        if not frs:
            return m.group(0)
        parts = [c for c in frs.split(",") if c]
        shown = ",".join(parts[:4]) + (f" и ещё {len(parts) - 4}" if len(parts) > 4 else "")
        head = "" if re.search(r"ЧТЗ\s*$", text[:m.start()]) else "ЧТЗ "
        return f"{head}{code} {shown}"

    return CODE_RE.sub(repl, text)


def group_hits(hits: list[dict], limit: int = 1400, question: str = "") -> list[dict]:
    """Склеивает фрагменты одного документа в один источник — чтобы ссылки были различимы."""
    groups: list[dict] = []
    index: dict[tuple, dict] = {}
    for h in hits:
        try:
            meta = json.loads(h.get("meta_json") or "{}")
        except (TypeError, ValueError):
            meta = {}
        key = (h.get("source"), h.get("doc_title") or h.get("doc_id"))
        # приложения ЧТЗ (Excel, выгрузки) показываем как часть самого ЧТЗ
        if h.get("chtz") and h.get("source") not in ("chat", "meeting", "email"):
            key = ("chtz", str(h["chtz"]).upper())
        if h.get("source") in ("chat", "meeting", "email"):
            key += (str(meta.get("date_from") or "")[:10],)
        body = (h.get("text") or "").strip()
        g = index.get(key)
        if g is None:
            g = {"first": h, "pages": [], "texts": [], "ids": [], "n": 0}
            index[key] = g
            groups.append(g)
        if h.get("id") is not None:
            g["ids"].append(h["id"])      # id фрагментов: TUI по ним дочитывает полный текст из БД
        if h.get("page") and h["page"] not in g["pages"]:
            g["pages"].append(h["page"])
        if body:
            g["texts"].append(body[:limit])
        g["n"] += 1

    for g in groups:
        label = re.sub(r",\s*стр\.\s*\d+", "", search.describe(g["first"]))
        if len(g["pages"]) > 1:
            label += ", стр. " + ", ".join(str(p) for p in sorted(g["pages"]))
        elif len(g["pages"]) == 1 and "стр." not in label:
            label += f", стр. {g['pages'][0]}"
        if g["n"] > 1 and g["first"].get("source") not in ("chat", "meeting", "email"):
            label += f" · {g['n']} фрагм."
        g["label"] = label
    _attach_links(groups)
    _expand_context(groups, term=_theme_term(question, hits))
    return groups


def _theme_term(question: str, hits: list[dict]) -> str | None:
    """Тематическое слово вопроса: то, что встречается и в вопросе, и в найденных фрагментах.

    Коды (ПРД165, КАВ14) не годятся: они есть в каждом фрагменте и не описывают предмет.
    """
    from . import textutil
    code_like = re.compile(r"^[а-яё]{2,4}\d{2,3}$")
    words = [w for w in textutil.lemmatize(question or "").split()
             if len(w) >= 5 and not code_like.match(w)]
    best, best_count = None, 0
    for w in words:
        count = sum(1 for h in hits if w in (h.get("text_lemma") or ""))
        if count > best_count:
            best, best_count = w, count
    return best


def _attach_links(groups: list[dict]) -> None:
    """Добавляет ссылку на страницу Confluence, если документ там есть."""
    try:
        from . import links, store
        con = store.connect()
    except Exception:
        return
    try:
        for g in groups:
            g["url"] = links.url_for(con, g["first"])
    except Exception:
        for g in groups:
            g.setdefault("url", None)
    finally:
        con.close()


def _related(groups: list[dict], question: str, limit: int = 3) -> list[dict]:
    """Фрагменты других документов, где тот же термин описан по существу.

    Нужны, когда в документе по коду ответа нет: «здесь не описано, но вот где описано».
    Берутся только документы, где термин стоит рядом со словами о назначении или влиянии.
    """
    from . import store
    term = _theme_term(question, [g["first"] for g in groups])
    if not term:
        return []
    hints = ("влия", "назначен", "участв", "формул", "использует", "рассчит",
             "зависит", "погашени", "плановая дата", "аналитик")
    try:
        con = store.connect()
        rows = con.execute(
            """SELECT * FROM chunks
               WHERE text_lemma LIKE ? AND (source IN ('chtz', 'modeling')
                                            OR source LIKE 'confluence%')
               LIMIT 600""", (f"%{term}%",)).fetchall()
        con.close()
    except Exception:
        return []
    seen = {g["first"].get("doc_id") for g in groups}
    noise = ("дорожная карта", "дорожная_карта", "план сквозного", "реестр замечаний")
    picked = []
    for h in rows:
        h = dict(h)
        if h.get("doc_id") in seen:
            continue
        title = (h.get("doc_title") or "").lower()
        if any(word in title for word in noise):
            continue
        low = (h.get("text") or "").lower().replace("ё", "е")
        pos = low.find(term.lower().replace("ё", "е"))
        if pos < 0:
            continue
        window = low[max(0, pos - 300): pos + 300]
        score = sum(1 for hint in hints if hint in window)
        if not score:
            continue
        picked.append((score, h, pos))
    picked.sort(key=lambda x: -x[0])
    result = []
    from . import links, search
    try:
        con = store.connect()
    except Exception:
        con = None
    for _score, h, pos in picked[:limit]:
        text = (h.get("text") or "").strip()
        quote = text[max(0, pos - 140): pos + 300].replace("\n", " ")
        url = links.url_for(con, h) if con is not None else None
        result.append({"label": search.describe(h), "quote": quote,
                       "doc_id": h.get("doc_id"), "id": h.get("id"), "url": url})
    if con is not None:
        con.close()
    return result


def _expand_context(groups: list[dict], span: int = 2, per_group: int = 2,
                    term: str | None = None) -> None:
    """Добирает соседние фрагменты документа: таблица и пояснение к ней обычно рядом."""
    from . import store
    try:
        con = store.connect()
    except Exception:
        return
    try:
        for g in groups:
            first = g["first"]
            if first.get("source") in ("chat", "meeting", "email") or not first.get("doc_id"):
                continue
            have = set(g["texts"])
            added = 0
            if len(g["texts"]) < per_group + 1:
                base = first.get("chunk_no") or 0
                rows = con.execute(
                    """SELECT text, chunk_no FROM chunks
                       WHERE doc_id = ? AND chunk_no BETWEEN ? AND ? AND id != ?
                       ORDER BY chunk_no""",
                    (first["doc_id"], base - span, base + span, first["id"])).fetchall()
                for r in rows:
                    text = (r["text"] or "").strip()
                    if not text or text in have:
                        continue
                    g["texts"].append(text[:1400])
                    have.add(text)
                    added += 1
                    if added >= per_group:
                        break
            # таблица реквизита и правило расчёта обычно лежат в разных фрагментах документа
            joined = " ".join(g["texts"]).lower()
            if "формул" not in joined and "рассчит" not in joined:
                sql = """SELECT text FROM chunks
                         WHERE doc_id = ? AND id != ?
                           AND (text LIKE '%формул%' OR text LIKE '%Рассчитать%')"""
                params = [first["doc_id"], first["id"]]
                if term:
                    sql += " AND text_lemma LIKE ?"
                    params.append(f"%{term}%")
                sql += " ORDER BY chunk_no LIMIT 1"
                extra = con.execute(sql, params).fetchone()
                if extra and (extra["text"] or "").strip() not in have:
                    g["texts"].append((extra["text"] or "").strip()[:1400])
    except Exception:
        pass
    finally:
        con.close()


def _context(groups: list[dict]) -> str:
    parts = []
    for i, g in enumerate(groups, 1):
        body = "\n…\n".join(g["texts"]).replace("\n", " ") if len(g["texts"]) > 1 else g["texts"][0]
        parts.append(f"[S{i}] ({g['label']})\n{body}")
    return "\n\n".join(parts)


def ask(question: str, k: int = config.TOP_K, *, source=None, chtz=None, bp=None,
        ft=None, fr=None, origin=None, author=None, lemma_like=None, folder=None,
        project=None, threshold: float = config.COS_THRESHOLD,
        model: str | None = None, history: list[dict] | None = None,
        verified: str | None = None, date_from=None, date_to=None,
        under=None, lang: str | None = None,
        translate_quotes: bool | None = None) -> dict:
    started = time.monotonic()
    search_query = question
    # короткий вопрос («а там что?») сам по себе не ищется — опираемся на предыдущий
    if history and len(question) < 45:
        search_query = f"{history[-1]['question']} {question}"
    hits = search.hybrid(search_query, k=k, source=source, chtz=chtz, bp=bp, ft=ft, fr=fr,
                         origin=origin, author=author, lemma_like=lemma_like,
                         folder=folder, project=project, threshold=threshold,
                         date_from=date_from, date_to=date_to, under=under)
    return answer_from_hits(hits, question, model=model, history=history,
                            verified=verified, started=started, lang=lang,
                            translate_quotes=translate_quotes)


def answer_from_hits(hits: list[dict], question: str, *, model: str | None = None,
                     history: list[dict] | None = None, verified: str | None = None,
                     hint: str | None = None, started: float | None = None,
                     lang: str | None = None,
                     translate_quotes: bool | None = None) -> dict:
    """Синтез ответа по уже найденным фрагментам, без нового поиска.

    `lang` — код языка синтеза (из `llm.languages` профиля), `translate_quotes` —
    давать ли цитаты с переводом. Оба параметра приходят из веб-панели и CLI;
    без них берутся настройки проекта.

    Нужен TUI-команде /анализ: она разбирает моделью ту выдачу, которую пользователь
    уже видит, — иначе поиск идёт второй раз и источники не совпадают с номерами.
    """
    started = started if started is not None else time.monotonic()
    code = (lang or config.synth_language()).strip().lower()
    quotes = config.translate_citations() if translate_quotes is None else bool(translate_quotes)
    if not hits:
        return {"answer": _phrase(REFUSAL_EMPTY, code),
                "hits": [], "groups": [], "found": False, "usage": {},
                "lang": code, "translate_citations": quotes,
                "elapsed": time.monotonic() - started}

    groups = group_hits(hits, question=question)
    context = ""
    if history:
        prev = "\n".join(f"— {h.get('question', '')}" for h in history[-2:])
        context = ("Предыдущие вопросы этого диалога (текущий может их уточнять, "
                   f"подставляй смысл оттуда):\n{prev}\n\n")
    # проверенные факты из структурного разбора документа (/where): их нельзя терять
    # из-за того, что нужный чанк не попал в топ-K поиска
    pin = ""
    if verified:
        pin = ("Проверенные данные из самого документа (приоритетнее фрагментов, "
               f"ссылайся на них прямо):\n{verified}\n\n")
    ask_line = ""
    if hint:
        ask_line = f"Дополнительное указание к ответу: {hint}\n\n"
    user = f"{context}{pin}{ask_line}Вопрос: {question}\n\nИсточники:\n\n{_context(groups)}"

    res = embed.chat(
        [{"role": "system", "content": _system_prompt(code, quotes)},
         {"role": "user", "content": user}],
        model=model or config.CHAT_MODEL, max_tokens=4000, temperature=0.2,
    )
    text = res["content"].strip()
    refused = text.upper().startswith("NOTFOUND")
    if refused:
        text = text[len("NOTFOUND"):].lstrip(" :—-\n")
        text = re.sub(r"\s*\[S\d+\]", "", text)  # при отказе ссылки не нужны
        text = re.sub(r"\(\s*S\d+\s*,?\s*\)", "", text)
        text = re.sub(r"\(\s*S\d+\s*\)", "", text)
        text = re.sub(r"\s\bS\d+\b", "", text)
        text = re.sub(r"\((?:[\s,;]*|например[\s,;]*)\)", "", text)  # пустые скобки
        text = re.sub(r"\s+([.,;])", r"\1", text)
        text = re.sub(r",(\s*,)+", ",", text)
        text = _phrase(REFUSAL, code) + (" " + text if text else "")
    text = _expand_chtz(text)
    related = _related(groups, question) if refused else []
    if related:
        text = text.replace(_phrase(REFUSAL, code), _phrase(REFUSAL_DOC, code))
    document = None
    if refused and groups:
        doc_group = (next((g for g in groups
                           if g["first"].get("source") == "chtz" and g["first"].get("chtz")), None)
                     or next((g for g in groups if g["first"].get("chtz")), None))
        if doc_group:
            first = doc_group["first"]
            try:
                meta = json.loads(first.get("meta_json") or "{}")
            except (TypeError, ValueError):
                meta = {}
            doc_file = meta.get("file") or ""
            fr = (first.get("fr_codes") or "").split(",")
            fr_short = ", ".join([c for c in fr if c][:2])
            label = " ".join(filter(None, [
                f"ЧТЗ {first['chtz']}" + (f" (ФР {fr_short})" if fr_short else ""),
                "— приложение:" if first.get("source") != "chtz" else None,
                first.get("doc_title"),
                f"({doc_file})" if doc_file else None,
            ]))
            document = {"label": label, "url": doc_group.get("url")}
    elapsed = time.monotonic() - started
    LAST.clear()
    LAST.update({"usage": res["usage"], "model": res["model"], "elapsed": elapsed,
                 "question": question,
                 "t_embed_ms": search.LAST_TIMINGS.get("embed_ms"),
                 "t_search_ms": search.LAST_TIMINGS.get("search_ms"),
                 "t_llm_ms": round((elapsed * 1000) - (search.LAST_TIMINGS.get("search_ms") or 0), 1)})
    return {"answer": text, "hits": hits, "groups": groups, "found": not refused,
            "related": related, "document": document,
            "code_links": _code_links(groups, text),
            "usage": res["usage"], "model": res["model"], "answer": text,
            "lang": code, "translate_citations": quotes,
            "elapsed": elapsed}


def used_indices(answer: str) -> set[int]:
    """Номера источников, на которые ответ действительно сослался."""
    return {int(m) for m in re.findall(r"\[S(\d+)\]", answer or "")}


def _code_links(groups: list[dict], answer: str) -> list[dict]:
    """Ссылки на страницы ЧТЗ, коды которых названы в ответе, даже если они не попали в выдачу."""
    from . import store
    known = {str(g["first"].get("chtz") or "").upper() for g in groups}
    codes = {c for c in re.findall(r"\b[А-ЯЁ]{2,4}\d{2,3}\b", (answer or "").upper())} - known
    if not codes:
        return []
    out = []
    try:
        con = store.connect()
        for code in sorted(codes)[:5]:
            row = con.execute("SELECT url, title FROM doc_links WHERE key=?",
                              (f"chtz:{code}",)).fetchone()
            if row:
                out.append({"code": code, "title": row["title"], "url": row["url"]})
        con.close()
    except Exception:
        return out
    return out


def format_answer(result: dict, show_sources: bool = True) -> str:
    out = [result["answer"].strip(), ""]
    groups = result.get("groups") or []
    used = used_indices(result.get("answer") or "")
    if show_sources and groups and result.get("found", True):
        out.append("Источники:")
        for i, g in enumerate(groups, 1):
            if used and i not in used:
                continue
            line = f"  [S{i}] {g['label']}"
            if g.get("url"):
                line += f" — {g['url']}"
            out.append(line)
    usage = result.get("usage") or {}
    if usage:
        line = (f"\nтокены: in={usage.get('prompt_tokens')} out={usage.get('completion_tokens')} "
                f"cost=${_cost(usage.get('cost'))}")
        if result.get("elapsed"):
            line += f" · время {result['elapsed']:.1f} с"
        out.append(line)
    related = result.get("related") or []
    if related:
        out.append("\nУпоминается также:")
        for i, r in enumerate(related, 1):
            out.append(f"  [R{i}] {r['label']}")
            out.append(f"       «{(r.get('quote') or '')[:280]}»")
            if r.get("url"):
                out.append(f"       {r['url']}")
    document = result.get("document")
    if document:
        out.append(f"\nДокумент: {document['label']}")
        if document.get("url"):
            out.append(f"     {document['url']}")
    code_links = result.get("code_links") or []
    if code_links:
        out.append("\nСтраницы ЧТЗ:")
        for item in code_links:
            out.append(f"  {item['code']}: {item['title'][:70]}")
            out.append(f"     {item['url']}")
    return "\n".join(out)