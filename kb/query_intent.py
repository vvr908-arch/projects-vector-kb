# -*- coding: utf-8 -*-
"""Интент «определение» и кросс-языковая переформулировка запроса.

Зачем отдельный модуль: поиск по вопросу «что такое теория изменений» проигрывает
поиску по одному термину. Служебные слова («определение», «definition», «что такое»)
в англоязычном корпусе почти не встречаются рядом с самим определением — в текстах
пишут «a theory of change is a structured thinking process…». Вектор уезжает в
документы «про тему», косинус падает ниже порога, и нужный абзац приходит `weak`.

Что делает модуль:

1. `plan()` — один раз на запрос решает:
   - это вопрос об определении (паттерны-обёртки из профиля) или обычный поиск;
   - какой термин остаётся после снятия обёртки;
   - на каком языке запрос и на каком языке корпус;
   - нужен ли перевод запроса (кросс-язык) и какой именно.
2. `definition_score()` — насколько фрагмент похож на определение термина: маркер
   («is defined as», «— это», «refers to») в окне рядом с термином, термин в начале
   фрагмента, глоссарный раздел. Используется как буст в ранжировании.
3. `translate()` — перевод запроса на язык корпуса через LLM с кэшем на диске.

Всё проектное (паттерны, маркеры, веса, промпт перевода, целевой язык) живёт в
`project.yaml` → `search.definition_intent` и `search.cross_language`. Код читает
профиль и не содержит ни одного термина конкретного проекта.
"""
from __future__ import annotations

import json
import re
import threading
import time

from . import config, embed, project_config, textutil

# --- кэш планов и переводов ---------------------------------------------------
_PLAN_CACHE: dict[tuple[str, bool], dict] = {}
_TRANSLATE_CACHE: dict[tuple[str, str, str], tuple[str, float]] = {}
_LOCK = threading.Lock()
_CACHE_TTL = 7 * 24 * 3600.0       # план/перевод считаем свежими неделю
_CACHE_MAX = 4000


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def detect_lang(text: str) -> str:
    """`ru` / `en` / `other` по доле букв, а не по первому символу.

    Смешанные запросы («SROI оценка») встречаются постоянно: считаем, каких букв
    больше, и только при явном перевесе одной письменности называем язык.
    """
    text = text or ""
    lat = sum(1 for ch in text if ch.isascii() and ch.isalpha())
    cyr = sum(1 for ch in text if "а" <= ch.lower() <= "я" or ch.lower() == "ё")
    total = lat + cyr
    if not total:
        return "other"
    if cyr >= max(1, total * 0.7):
        return "ru"
    if lat >= total * 0.7:
        return "en"
    return "other"


# --- паттерны из профиля ------------------------------------------------------

def _settings() -> dict:
    return config.definition_intent()


def _compiled(key: str) -> list[re.Pattern]:
    """Скомпилированные регулярки профиля (кэш на процесс)."""
    cache_key = ("re", key)
    with _LOCK:
        hit = _PLAN_CACHE.get(cache_key)
    if hit is not None:
        return hit
    raw = _settings().get(key) or []
    if isinstance(raw, str):
        raw = [raw]
    out = []
    for item in raw:
        try:
            out.append(re.compile(str(item), re.IGNORECASE))
        except re.error:
            continue
    with _LOCK:
        _PLAN_CACHE[cache_key] = out
    return out


def _strip_wrapping(term: str) -> str:
    """Убрать кавычки, «термин», «понятие», лишние слова по краям."""
    t = (term or "").strip()
    t = t.strip("«»\"'“”„‘’ .?!,;:")
    t = re.sub(r"\s+", " ", t)
    stop = _settings().get("term_stopwords") or []
    words = t.split()
    changed = True
    while changed and words:
        changed = False
        low = words[0].lower()
        if low in [str(x).lower() for x in stop]:
            words.pop(0)
            changed = True
    changed = True
    while changed and words:
        changed = False
        low = words[-1].lower()
        if low in [str(x).lower() for x in stop]:
            words.pop()
            changed = True
    return " ".join(words).strip()


def detect_definition(query: str) -> dict:
    """Распознать интент «определение» и вернуть термин.

    Порядок: сначала снимаем обёртку паттерном профиля (он даёт самую чистую
    формулировку термина), затем — по маркеру «определение» внутри запроса.
    """
    q = (query or "").strip()
    out = {"intent": "search", "term": "", "wrapped": "", "reason": ""}
    if not q:
        return out
    for pat in _compiled("patterns"):
        m = pat.search(q)
        if not m:
            continue
        term = ""
        if m.groupdict().get("term"):
            term = m.group("term")
        elif m.groups():
            term = m.group(1)
        term = _strip_wrapping(term)
        if term and len(term) >= 2:
            out.update({"intent": "definition", "term": term,
                        "wrapped": m.group(0).strip(),
                        "reason": f"паттерн «{pat.pattern[:40]}…»" if len(pat.pattern) > 40
                                  else f"паттерн «{pat.pattern}»"})
            return out
    words = q.lower().split()
    marker_words = {str(x).lower() for x in (_settings().get("intent_words") or [])}
    if any(w.strip(".,:;!?") in marker_words for w in words):
        term = _strip_wrapping(" ".join(w for w in words
                                       if w.strip(".,:;!?") not in marker_words))
        if len(term) >= 2:
            out.update({"intent": "definition", "term": term,
                        "wrapped": q, "reason": "слово-маркер в запросе"})
    return out


# --- кросс-язык ---------------------------------------------------------------

def _translation_prompt(text: str, target: str, lang: str) -> list[dict]:
    cfg = config.cross_language()
    names = {"en": "английский", "ru": "русский"}
    tmpl = cfg.get("prompt") or ""
    if not tmpl:
        tmpl = ("Переведи поисковый запрос на {target_language}. "
                "Верни только перевод, без кавычек и пояснений.\n\n{text}")
    if "{text}" not in str(tmpl):
        # промпт из профиля могли отредактировать и потерять плейсхолдер: без него
        # модель получает задание без самого запроса и возвращает пустую строку
        tmpl = str(tmpl) + "\n\n{text}"
    user = (str(tmpl).replace("{target_language}", names.get(target, target))
            .replace("{target_lang}", target).replace("{text}", text))
    return [{"role": "user", "content": user}]


def _clean_translation(raw: str) -> str:
    t = (raw or "").strip()
    t = re.sub(r"^(?:перевод|translation|переведённый запрос)\s*[:\-—]\s*", "",
               t, flags=re.IGNORECASE)
    lines = [ln.strip() for ln in t.splitlines() if ln.strip()]
    t = lines[0] if lines else ""
    t = t.strip("«»\"'“”„‘’ .")
    # модель иногда добавляет пояснение в скобках — оставляем только сам перевод
    t = re.sub(r"\s*\((?:[^)]{25,})\)\s*$", "", t).strip()
    return t[:200]


# --- словарь терминов и обратные пары ----------------------------------------

def _singular(text: str) -> str:
    """Грубое единственное число для ключа словаря (не для запроса!).

    Нужно только чтобы «theories of change» и «theory of change», «impact assessments»
    и «impact evaluation» склеивались в один ключ канонического соответствия. Для
    английского лемматизатора в проекте нет, поэтому правило простое и осторожное.
    """
    out = []
    for w in (text or "").split():
        low = w
        if len(low) > 4 and low.endswith("ies"):
            low = low[:-3] + "y"
        elif len(low) > 5 and low.endswith("sses"):
            low = low[:-2]
        elif len(low) > 3 and low.endswith("s") and not low.endswith(("ss", "us", "is", "os")):
            low = low[:-1]
        out.append(low)
    return " ".join(out)


def _pair_key(text: str) -> str:
    return _singular(_norm(textutil.lemmatize(text or "")))


def _term_map() -> dict:
    raw = config.cross_language().get("term_map") or {}
    return {str(k).strip().lower(): str(v).strip() for k, v in raw.items()
            if str(k).strip() and str(v).strip()}


def _term_map_lookup(text: str, target: str) -> str | None:
    """Ручной канон из профиля: «logframe» ↔ «логико-структурная матрица»."""
    t = _norm(text)
    for key, value in _term_map().items():
        if detect_lang(key) == target and _norm(value) == t:
            return key
        if detect_lang(value) == target and _norm(key) == t:
            return value
    return None


def _pairs_path():
    return project_config.data_dir() / "cache" / "query_pairs.json"


def _pairs_read() -> dict:
    try:
        return json.loads(_pairs_path().read_text(encoding="utf-8")) or {}
    except (OSError, ValueError):
        return {}


def _pair_lookup(text: str, lang: str, target: str) -> str | None:
    """Обратная пара: перевод, уже принятый однажды, важнее нового перевода модели.

    Это и даёт воспроизводимость: «theory of change» → «теория изменений» запоминается,
    и русский вопрос вернёт именно «theory of change», а не «theories of change».
    """
    rec = _pairs_read().get(f"{lang}|{_pair_key(text)}")
    if isinstance(rec, dict):
        val = rec.get(target)
        if val:
            return str(val)
    return None


def _pair_store(src: str, src_lang: str, dst: str, dst_lang: str) -> None:
    path = _pairs_path()
    data = _pairs_read()
    rec = {src_lang: src, dst_lang: dst, "ts": time.time()}
    data[f"{src_lang}|{_pair_key(src)}"] = rec
    data[f"{dst_lang}|{_pair_key(dst)}"] = rec
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=0), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass


def _canonical(text: str) -> str:
    """Каноническая форма термина из словаря (по леммам, а не по точному тексту).

    «теории изменений» → «теория изменений», «логико-структурной матрицы» →
    «логико-структурная матрица». Без этого один и тот же вопрос в разных падежах
    уходил в векторный поиск разными строками, и выдача расходилась.
    """
    key = _pair_key(text)
    for k, v in _term_map().items():
        if _pair_key(v) == key:
            return v
        if _pair_key(k) == key:
            return k
    return text


def translate(text: str, target: str, source_lang: str) -> str | None:
    """Перевести запрос на язык корпуса. Кэш на диске + в памяти; None при сбое.

    Порядок источников перевода: ручной словарь профиля → принятая ранее пара →
    модель. Сбой перевода не должен ломать поиск: возвращаем None, вызывающий код
    ищет только по исходной формулировке.
    """
    cfg = config.cross_language()
    mapped = _term_map_lookup(text, target)
    if mapped and _norm(mapped) != _norm(text):
        _pair_store(text, source_lang, mapped, target)
        return mapped
    paired = _pair_lookup(text, source_lang, target)
    if paired and _norm(paired) != _norm(text):
        return paired
    key = (_norm(text), target, str(cfg.get("model") or ""))
    now = time.time()
    with _LOCK:
        hit = _TRANSLATE_CACHE.get(key)
    if hit and now - hit[1] < _CACHE_TTL:
        return hit[0]
    disk = _cache_read()
    if key_in := f"{key[0]}|{target}|{key[2]}":
        if key_in in disk and now - float(disk[key_in].get("ts") or 0) < _CACHE_TTL:
            val = disk[key_in].get("translation") or ""
            with _LOCK:
                _TRANSLATE_CACHE[key] = (val, float(disk[key_in]["ts"]))
            return val or None
    try:
        model = cfg.get("model") or config.CHAT_MODEL
        # запас по токенам: у моделей с рассуждением они уходят в reasoning, и при
        # малом лимите content приходит пустым (finish_reason=length)
        val = ""
        for attempt in range(3):
            # 2000 токенов: у reasoning-моделей рассуждение нестабильно и иногда съедает
            # весь лимит (finish=length, content=None) — тогда перевода просто нет
            res = embed.chat(_translation_prompt(text, target, source_lang),
                             model=model, max_tokens=2000,
                             temperature=0.0 if attempt == 0 else 0.3)
            val = _clean_translation(res.get("content") or "")
            if val:
                break
    except Exception as exc:                       # noqa: BLE001 — сеть/ключ/модель
        print(f"кросс-язык: перевод недоступен ({type(exc).__name__}: {exc})",
              flush=True)
        return None
    if not val or _norm(val) == _norm(text):
        return None
    _pair_store(text, source_lang, val, target)
    with _LOCK:
        _TRANSLATE_CACHE[key] = (val, now)
        if len(_TRANSLATE_CACHE) > _CACHE_MAX:
            _TRANSLATE_CACHE.pop(next(iter(_TRANSLATE_CACHE)))
    _cache_write(key_in, {"translation": val, "ts": now, "model": model,
                          "source": text, "target": target})
    return val


def _cache_path():
    return project_config.data_dir() / "cache" / "query_translate.json"


def _cache_read() -> dict:
    path = _cache_path()
    try:
        return json.loads(path.read_text(encoding="utf-8")) or {}
    except (OSError, ValueError):
        return {}


def _cache_write(key: str, value: dict) -> None:
    path = _cache_path()
    data = _cache_read()
    data[key] = value
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=0), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass


# --- план поиска --------------------------------------------------------------

def _confirm_definition(q: str, lang: str, langs: list[str], target: str) -> bool:
    """Подтвердить режим «определение» переводом самого вопроса.

    Зачем: паттерны определений двуязычные, но английские шире — «what are the … requirements»
    срабатывает как определение, а русская формулировка той же мысли («какие требования …») —
    нет. Тогда один смысл даёт разный режим и разную выдачу в зависимости от языка запроса.
    Правило: определение подтверждено, если перевод вопроса — полноценная фраза (≥3 слов) и
    хотя бы один паттерн в нём срабатывает. Короткий перевод (термин, аббревиатура вроде «SROI»)
    ничего не опровергает: у «что такое SROI» перевод может прийти просто как «SROI».
    """
    other = next((x for x in langs if x != lang), target)
    if not other or other == lang:
        return True
    try:
        probe = translate(q, other, lang)
    except Exception:                            # noqa: BLE001 — нет перевода: доверяем паттерну
        return True
    if not probe:
        return True
    if len(probe.split()) < 3:                   # термин/аббревиатура — не опровержение
        return True
    return detect_definition(probe).get("intent") == "definition"


def plan(query: str, *, force: bool | None = None) -> dict:
    """Как искать этот запрос: интент, термин, язык, перевод.

    `force=True` — включить режим определения принудительно (кнопка в панели),
    `force=False` — выключить. `None` — решает паттерн из профиля.
    """
    q = (query or "").strip()
    key = (_norm(q), bool(force))
    with _LOCK:
        hit = _PLAN_CACHE.get(key)
    if hit is not None:
        return dict(hit)

    di = _settings()
    cl = config.cross_language()
    det = {"intent": "search", "term": "", "wrapped": "", "reason": ""}
    if di.get("enabled", True) and force is not False:
        det = detect_definition(q)
    if force:
        det["intent"] = "definition"
        det["term"] = det.get("term") or _strip_wrapping(q)
        det["reason"] = det.get("reason") or "включено принудительно"
    if det["intent"] != "definition":
        det["term"] = ""
    if det["term"]:
        # падежную форму приводим к канону словаря: «теории изменений» → «теория изменений»
        det["term"] = _canonical(det["term"])

    lang = detect_lang(q)
    # Языки корпуса: запрос переводится на каждый, кроме своего. Режим симметричный
    # (A): и русский запрос получает английский проход, и английский — русский, поэтому
    # структура поиска одинакова для любого языка, а источники не отбрасываются.
    langs = [str(x).strip().lower() for x in (cl.get("languages") or []) if str(x).strip()]
    if not langs:
        langs = [str(cl.get("target_lang") or "en").lower()]
    target = langs[0] if langs else "en"
    # Интент обязан не зависеть от языка формулировки: «что такое SROI» и «what is SROI» —
    # один и тот же запрос. Паттерны определений двуязычные и на английском шире
    # («what are …» ловит и «what are the requirements for …»), поэтому режим подтверждается
    # переводом самого вопроса: если перевод — фраза и паттерны в нём не срабатывают,
    # значит поймали формулировку, а не смысл → обычный поиск.
    if det["intent"] == "definition" and not _confirm_definition(q, lang, langs, target):
        det = {**det, "intent": "search", "term": "",
               "reason": "перевод вопроса не подтвердил определение"} | {
                   "unconfirmed": det.get("reason") or ""}
    apply_to = str(cl.get("apply_to") or "all").lower()
    base = det["term"] if det["intent"] == "definition" and det["term"] else q
    alts: list[dict] = []
    if bool(cl.get("enabled", True)) and not (
            apply_to == "definition" and det["intent"] != "definition"):
        for tgt in dict.fromkeys(langs):          # порядок как в профиле, без дублей
            if tgt == lang:
                continue                          # запрос уже на этом языке
            tr = translate(base, tgt, lang)
            if tr and _norm(tr) != _norm(base):
                alts.append({"lang": tgt, "query": tr})
    alt = alts[0]["query"] if alts else None

    search_query = det["term"] if det["intent"] == "definition" and det["term"] else _canonical(q)
    out = {"intent": det["intent"],
           "term": det["term"],
           "query": search_query,
           "original": q,
           "lang": lang,
           "target_lang": target,
           "alt_query": alt,
           "alt_queries": alts,
           "translated": bool(alts),
           "reason": det.get("reason") or "",
           "unconfirmed": det.get("unconfirmed", ""),
           "wrapped": det.get("wrapped") or ""}
    with _LOCK:
        _PLAN_CACHE[key] = dict(out)
        if len(_PLAN_CACHE) > _CACHE_MAX:
            _PLAN_CACHE.pop(next(iter(_PLAN_CACHE)))
    return out


# --- сигнал «здесь определение» ----------------------------------------------

def _term_regex(term: str) -> re.Pattern | None:
    """Регулярка по термину с допуском на словоформы (по основе 5–6 букв)."""
    words = [w for w in re.split(r"[\s\-–—/]+", (term or "").lower()) if len(w) >= 2]
    if not words:
        return None
    parts = []
    for w in words:
        stem = w[:6] if len(w) >= 6 else w
        parts.append(re.escape(stem) + r"[а-яёa-z]{0,6}")
    body = r"[\s\-–—]+".join(parts)
    try:
        return re.compile(r"\b" + body + r"\b", re.IGNORECASE)
    except re.error:
        return None


def definition_score(text: str, term: str) -> float:
    """0…1: насколько фрагмент похож на определение термина.

    Сигналы складываются, но с потолком: маркер рядом с термином — главный (0.6),
    термин в начале фрагмента — 0.2, глоссарный раздел — 0.2. Отсутствие термина
    в тексте даёт 0: буст не должен поднимать фрагменты «про тему».
    """
    if not text or not term:
        return 0.0
    low = text.lower()
    rx = _term_regex(term)
    if rx is None:
        return 0.0
    m = rx.search(low)
    if not m:
        return 0.0
    cfg = _settings()
    window = int(cfg.get("window") or 320)
    ctx = low[max(0, m.start() - window): m.end() + window]
    score = 0.0
    for pat in _compiled("markers"):
        if pat.search(ctx):
            score += 0.6
            break
    else:
        # слабые маркеры: «SROI, is a holistic approach…» — определение по конструкции
        # «X is a …», но так же выглядит обычное упоминание, поэтому вес вдвое меньше
        for pat in _compiled("markers_weak"):
            if pat.search(ctx):
                score += 0.3
                break
    if m.start() <= 120:
        score += 0.2
    head = low[:160]
    if re.match(rf"^\W{{0,4}}{re.escape(term.lower())}\W{{0,6}}[—:–-]", head):
        score += 0.15
    section_hint = cfg.get("section_hint")
    if section_hint:
        try:
            if re.search(str(section_hint), low[:400], re.IGNORECASE):
                score += 0.2
        except re.error:
            pass
    return min(score, 1.0)
