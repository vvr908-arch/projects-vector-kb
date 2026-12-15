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



def _fmt(template: str, **kw) -> str:
    """Подстановка в шаблон из профиля: сломанный шаблон не должен ронять синтез."""
    try:
        return template.format(**kw)
    except (KeyError, IndexError, ValueError):
        return template


def _system_prompt(lang: str | None = None,
                   translate_quotes: bool | None = None) -> str:
    """Системный промпт: проект, язык синтеза и режим цитат — из профиля/запроса."""
    code = (lang or config.synth_language()).strip().lower()
    quotes = config.translate_citations() if translate_quotes is None else bool(translate_quotes)
    phrases = config.refusal_phrases(code)
    return (SYSTEM.replace("{INTRO}", project_config.project_intro())
                  .replace("{NO_ANSWER}", phrases.get("no_answer") or "")
                  .replace("{LANG_RULES}", _lang_rules(code))
                  .replace("{QUOTE_RULES}", _quote_rules(quotes, code,
                                                         config.citations_language())))


def _lang_name(code: str) -> str:
    return str(config.languages().get(code) or code)


def _lang_rules(code: str) -> str:
    """Финальный абзац промпта: на каком языке писать ответ (шаблон из профиля)."""
    tpl = config.prompt_templates()
    if code == "auto":
        return tpl.get("language_auto") or ""
    return _fmt(tpl.get("language") or "", language=_lang_name(code), code=code)


def _quote_rules(translate: bool, code: str, target_code: str | None = None) -> str:
    """Правило о цитатах из профиля: в оригинале или с переводом на язык цитат.

    `target_code` — `llm.citations_language`: конкретный код или `synth` (как ответ).
    """
    tpl = config.prompt_templates()
    if not translate:
        return _fmt(tpl.get("quote_off") or "", target="", language=_lang_name(code),
                    code=code)
    target_code = (target_code or config.citations_language()).strip().lower()
    if target_code in ("", "synth"):
        target = "язык ответа" if code == "auto" else f"язык синтеза ({_lang_name(code)})"
        target_lang = _lang_name(code)
    elif target_code == "original":
        # профиль говорит original, а флаг включён через окружение — переводить некуда
        return _fmt(tpl.get("quote_off") or "", target="", language=_lang_name(code),
                    code=code)
    else:
        target = f"язык {_lang_name(target_code)} ({target_code})"
        target_lang = _lang_name(target_code)
    return _fmt(tpl.get("quote_on") or "", target=target, target_lang=target_lang,
                language=_lang_name(code), code=code)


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
    _expand_context(groups, term=_theme_term(question, hits), limit=limit)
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


def _section_keys(con, ids: list[int]) -> list[tuple[str, str]]:
    """Разделы найденных фрагментов: [(поле, значение)] — `section`, иначе `sheet`.

    Ключ раздела, а не «соседние ±2 фрагмента»: таблица, пояснение к ней и следующий
    шаг методики лежат в одном разделе, и для анализа нужен он целиком.
    """
    clean = [int(i) for i in ids if i is not None]
    if not clean:
        return []
    marks = ",".join("?" * len(clean))
    rows = con.execute(
        f"""SELECT DISTINCT IFNULL(json_extract(meta_json,'$.section'),'') section,
                           IFNULL(json_extract(meta_json,'$.sheet'),'') sheet
              FROM chunks WHERE id IN ({marks})""", clean).fetchall()
    out: list[tuple[str, str]] = []
    for r in rows:
        section = (r["section"] or "").strip()
        sheet = (r["sheet"] or "").strip()
        if section and ("section", section) not in out:
            out.append(("section", section))
        elif not section and sheet and ("sheet", sheet) not in out:
            out.append(("sheet", sheet))
    return out


def _expand_sections(con, g: dict, have: set, limit: int,
                     budget: int | None = None) -> int:
    """Добрать все фрагменты разделов, в которых нашлись фрагменты группы.

    Возвращает число добавленных кусков. Потолки — из профиля (`search.expand_section`,
    `section_max_chunks`, `section_max_chars`): у главы PDF бывает 400 фрагментов,
    и без предела контекст модели переполняется. `budget` — остаток общего контекста
    синтеза (`search.synth_context_max_chars`): разделов в выдаче несколько.
    """
    first = g["first"]
    doc_id = first.get("doc_id")
    if not doc_id or first.get("source") in ("chat", "meeting", "email"):
        return 0
    keys = _section_keys(con, list(g.get("ids") or []))
    added = 0
    budget = int(config.SECTION_MAX_CHARS) if budget is None else int(budget)
    if budget <= 0:
        return 0
    if not keys:
        # раздела нет (плоский текст, чат-выгрузка): берём документ целиком, но только
        # если он небольшой — иначе это книга на сотни фрагментов
        total = con.execute("SELECT COUNT(*) FROM chunks WHERE source = ? AND doc_id = ?",
                            (first.get("source"), doc_id)).fetchone()[0]
        if total and total <= int(config.SECTION_MAX_CHUNKS):
            keys = [(None, "")]
    for field, value in keys:
        if field:
            where = ("source = ? AND doc_id = ? AND id != ?"
                     f" AND IFNULL(json_extract(meta_json,'$.{field}'),'') = ?")
            params = [first.get("source"), doc_id, first.get("id"), value]
        else:
            where = "source = ? AND doc_id = ? AND id != ?"
            params = [first.get("source"), doc_id, first.get("id")]
        rows = con.execute(
            f"SELECT text FROM chunks WHERE {where} ORDER BY chunk_no, id",
            params).fetchall()
        total = len(rows)
        for r in rows[:int(config.SECTION_MAX_CHUNKS)]:
            text = (r["text"] or "").strip()
            if not text or text in have:
                continue
            if len(text) > budget:
                if budget < 200:
                    break
                text = text[:budget]
            g["texts"].append(text[:limit])
            have.add(text)
            budget -= len(text)
            added += 1
            if budget <= 0:
                break
        if field and total > int(config.SECTION_MAX_CHUNKS):
            # честно сказать в подписи, что раздел показан не целиком
            note = (f" · раздел «{value}»: {min(total, int(config.SECTION_MAX_CHUNKS))}"
                    f" из {total} фрагм.")
            if note not in (g.get("label") or ""):
                g["label"] = (g.get("label") or "") + note
    if added:
        # видно, что в контекст ушёл весь раздел, а не два соседних куска
        g["label"] = (g.get("label") or "") + f" · в контексте {len(g['texts'])} фрагм."
    return added


def _expand_context(groups: list[dict], span: int = 2, per_group: int = 2,
                    term: str | None = None, limit: int = 1400) -> None:
    """Добирает соседние фрагменты документа: таблица и пояснение к ней обычно рядом.

    Сначала — раздел целиком (`config.EXPAND_SECTION`): при анализе двух соседних
    кусков не хватало. Если раздела нет и документ небольшой, берётся весь документ;
    дальше — прежнее поведение (окно ±`span` и поиск формулы).
    """
    from . import store
    try:
        con = store.connect()
    except Exception:
        return
    try:
        # остаток общего контекста: раздел целиком нужен, но не за счёт остальных
        # документов выдачи — иначе один «жирный» раздел съедает промпт целиком
        used = sum(len(t) for g in groups for t in g.get("texts") or [])
        left = max(0, int(config.SECTION_TOTAL_CHARS) - used)
        for g in groups:
            first = g["first"]
            if first.get("source") in ("chat", "meeting", "email") or not first.get("doc_id"):
                continue
            have = set(g["texts"])
            added = 0
            if config.EXPAND_SECTION and left > 0:
                before = sum(len(t) for t in g["texts"])
                _expand_sections(con, g, have, limit, budget=left)
                left -= sum(len(t) for t in g["texts"]) - before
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
    phrases = config.refusal_phrases(code)
    if not hits:
        return {"answer": phrases.get("no_answer_empty") or "",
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
        text = (phrases.get("no_answer") or "") + (" " + text if text else "")
    text = _expand_chtz(text)
    related = _related(groups, question) if refused else []
    if related:
        old, new = phrases.get("no_answer") or "", phrases.get("no_answer_document") or ""
        if old and new:
            text = text.replace(old, new)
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