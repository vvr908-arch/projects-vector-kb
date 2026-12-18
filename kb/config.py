# -*- coding: utf-8 -*-
"""Конфигурация базы знаний — вычисляется из профиля проекта (`project.yaml`).

Здесь НЕТ ни одного проектного значения: корень данных выводится из расположения
пакета (или `KB_HOME`), модели, провайдер, пороги поиска и метка проекта — из
`kb/project.yaml`. Менять проектную настройку нужно там, а не в этом файле.

Переменные окружения, перебивающие профиль:
    KB_HOME            корень проекта (данные, исходники)
    KB_DATA            каталог данных (по умолчанию $KB_HOME/kb/data)
    KB_PROJECT_CONFIG  путь к профилю проекта
    KB_API_BASE        базовый URL OpenAI-совместимого API
    KB_API_KEY         ключ API
    KB_EMBED_MODEL     модель эмбеддингов
    KB_EMBED           auto|local|api — движок обычной работы (поиск, бот, TUI)
    KB_EMBED_BUILD     api|local — движок сборки индекса (по умолчанию api)
"""
from __future__ import annotations

import os
import pathlib
import re

from . import project_config as _pc

# Настройки из .env проекта (kb/.env) — в окружение, до чтения любых KB_*-переменных:
# мастер первого запуска пишет туда модель, провайдера и ключ, и они должны
# действовать одинаково в вебе, CLI и ночном прогоне.
_pc.load_env()

BASE: pathlib.Path = _pc.home()
SCRIPTS: pathlib.Path = BASE / "scripts"
KB_DIR: pathlib.Path = _pc.data_dir()
DB_PATH: pathlib.Path = KB_DIR / "kb.sqlite"
VEC_PATH: pathlib.Path = KB_DIR / "vectors.npy"
META_PATH: pathlib.Path = KB_DIR / "build_meta.json"
RAW_DIR: pathlib.Path = KB_DIR / "raw"

_PROFILE = _pc.load()

# --- модели и провайдер ------------------------------------------------------

_emb = _PROFILE.get("embeddings") or {}
_llm = _PROFILE.get("llm") or {}
_prov = _PROFILE.get("provider") or {}

EMBED_MODEL: str = os.environ.get("KB_EMBED_MODEL") or _emb.get("model") or "bge-m3"
EMBED_DIM: int = int(_emb.get("dim") or 1024)
EMBED_BATCH: int = int(_emb.get("batch") or 32)
EMBED_BACKEND: str = os.environ.get("KB_EMBED") or _emb.get("backend") or "auto"
# Движок сборки индекса: массовая операция, поэтому по умолчанию провайдер
# (~30 текстов/с против ~0.25 у локальной ONNX). Локальная остаётся фолбэком.
EMBED_BUILD_BACKEND: str = (os.environ.get("KB_EMBED_BUILD")
                            or _emb.get("build_backend") or "api")

CHAT_MODEL: str = os.environ.get("KB_CHAT_MODEL") or _llm.get("chat_model") or ""
ANSWER_MODEL: str = os.environ.get("KB_ANSWER_MODEL") or _llm.get("answer_model") or CHAT_MODEL
CHEAP_MODEL: str = os.environ.get("KB_CHEAP_MODEL") or _llm.get("cheap_model") or ANSWER_MODEL

# --- язык синтеза и перевод цитат --------------------------------------------
# Значения читаются из профиля при каждом вызове (а не один раз при импорте):
# панель меняет их на лету, и следующий вопрос должен идти уже с новым языком.
DEFAULT_LANGUAGE = "ru"
FALLBACK_LANGUAGES = {"ru": "русский", "en": "английский", "auto": "как в вопросе"}


def languages() -> dict[str, str]:
    """Варианты языка синтеза: код → название (профиль: `llm.languages`)."""
    conf = _pc.get("llm.languages", None)
    out: dict[str, str] = {}
    if isinstance(conf, dict):
        for code, label in conf.items():
            code = str(code).strip().lower()
            if code and label is not None and str(label).strip():
                out[code] = str(label).strip()
    langs = out or dict(FALLBACK_LANGUAGES)
    # «как в вопросе» — не язык, а режим: в селекте он всегда последний
    if "auto" in langs:
        langs["auto"] = langs.pop("auto")
    return langs


def synth_language() -> str:
    """Действующий язык синтеза: окружение → профиль → `ru`; неизвестный код — дефолт."""
    code = (os.environ.get("KB_SYNTH_LANG")
            or _pc.get("llm.answer_language") or DEFAULT_LANGUAGE)
    code = str(code).strip().lower()
    langs = languages()
    if code in langs:
        return code
    return DEFAULT_LANGUAGE if DEFAULT_LANGUAGE in langs else next(iter(langs))


def translate_citations() -> bool:
    """Переводить ли цитаты источников на язык цитат (флаг профиля)."""
    raw_env = os.environ.get("KB_TRANSLATE_QUOTES")
    if raw_env is not None:
        return str(raw_env).strip().lower() in ("1", "true", "yes", "on", "да")
    # отдельный язык цитат старше старого булева флага: он и решает, нужен ли перевод
    if _pc.get("llm.citations_language") not in (None, ""):
        return citations_language() != "original"
    raw = _pc.get("llm.translate_citations", False)
    if isinstance(raw, str):
        return raw.strip().lower() in ("1", "true", "yes", "on", "да")
    return bool(raw)


def citations_language() -> str:
    """Язык, на который переводятся цитаты: код, `synth` (как язык ответа) или `original`.

    Нужен, когда ответ даётся на одном языке, а цитаты удобнее видеть на другом:
    до этого ключа перевод всегда шёл на язык синтеза.
    """
    raw = os.environ.get("KB_CITATIONS_LANG")
    if raw is None:
        raw = _pc.get("llm.citations_language", "")
    if not str(raw or "").strip():
        # ключа нет — держим прежнее поведение по старому флагу translate_citations
        legacy = _pc.get("llm.translate_citations", False)
        if isinstance(legacy, str):
            legacy = legacy.strip().lower() in ("1", "true", "yes", "on", "да")
        return "synth" if legacy else "original"
    code = str(raw).strip().lower()
    if code in ("original", "origin", "оригинал", "off", "none", "нет"):
        return "original"
    if code in ("", "synth", "auto", "answer", "синтез", "как-в-ответе"):
        return "synth"
    return code if code in languages() else "synth"


def prompt_templates() -> dict[str, str]:
    """Шаблоны правил синтеза (профиль: `llm.prompt`).

    Плейсхолдеры: {language} — название языка, {code} — код, {target} — на что
    переводить цитату. Пустой шаблон в профиле не затирает умолчание.
    """
    conf = _pc.get("llm.prompt") or {}
    defaults = (_pc.DEFAULTS.get("llm") or {}).get("prompt") or {}
    out = {str(k): str(v) for k, v in defaults.items()}
    if isinstance(conf, dict):
        for key, value in conf.items():
            if value is not None and str(value).strip():
                out[str(key)] = str(value)
    return out


def refusal_phrases(code: str) -> dict[str, str]:
    """Служебные фразы отказа для языка синтеза (профиль: `llm.refusal`).

    Незнакомый язык получает `en`, затем `ru`: фразу пишет код, и она не должна
    оставаться на чужом языке.
    """
    conf = _pc.get("llm.refusal") or {}
    defaults = (_pc.DEFAULTS.get("llm") or {}).get("refusal") or {}
    merged: dict[str, dict] = {}
    for source in (defaults, conf if isinstance(conf, dict) else {}):
        for lang, values in source.items():
            if isinstance(values, dict):
                merged.setdefault(str(lang).lower(), {}).update(
                    {str(k): str(v) for k, v in values.items() if v is not None})
    base = merged.get("en") or merged.get("ru") or {}
    out = dict(base)
    out.update(merged.get(str(code).lower()) or {})
    return out


def cross_language_settings() -> dict:
    """Настройки кросс-языкового поиска в нормализованном виде (для панели)."""
    defaults = (_pc.DEFAULTS.get("search") or {}).get("cross_language") or {}
    conf = _pc.get("search.cross_language") or {}
    out = {**defaults, **(conf if isinstance(conf, dict) else {})}

    languages = out.get("languages") or []
    if isinstance(languages, str):
        languages = re.split(r"[,;\s]+", languages)
    langs = [str(x).strip().lower() for x in languages if str(x).strip()]

    apply_to = "definition" if str(out.get("apply_to") or "") == "definition" else "all"
    target = str(out.get("target_lang") or "").strip().lower() or (langs[0] if langs else "ru")
    term_map = out.get("term_map") or {}
    if isinstance(term_map, str):
        term_map = dict(
            (line.split("=", 1)[0].strip(), line.split("=", 1)[1].strip())
            for line in term_map.splitlines() if "=" in line)
    terms = ({str(k).strip(): str(v).strip() for k, v in term_map.items()}
             if isinstance(term_map, dict) else {})

    return {"enabled": bool(out.get("enabled")),
            "languages": langs,
            "apply_to": apply_to,
            "target_lang": target,
            "model": str(out.get("model") or ""),
            "prompt": str(out.get("prompt") or defaults.get("prompt") or ""),
            "term_map": terms}


def synth_settings() -> dict:
    """Текущие настройки синтеза для веб-панели (и значения по умолчанию)."""
    langs = languages()
    return {"language": synth_language(),
            "citations_language": citations_language(),
            "translate_citations": translate_citations(),
            "languages": [{"code": code, "label": label} for code, label in langs.items()],
            "config": str(_pc.config_path() or "")}


def language_settings() -> dict:
    """Все языковые настройки одной структурой — для формы в панели."""
    langs = languages()
    refusals = _pc.get("llm.refusal") or {}
    defaults = (_pc.DEFAULTS.get("llm") or {}).get("refusal") or {}
    phrases: dict[str, dict] = {}
    for source in (defaults, refusals if isinstance(refusals, dict) else {}):
        for code, values in source.items():
            if isinstance(values, dict):
                phrases.setdefault(str(code).lower(), {}).update(
                    {str(k): str(v) for k, v in values.items() if v is not None})
    return {**synth_settings(),
            "prompt": prompt_templates(),
            "refusal": phrases,
            "cross_language": cross_language_settings()}


def _clean_languages(raw) -> dict[str, str]:
    """Проверить и нормализовать список языков: код → название."""
    if isinstance(raw, dict):
        pairs = list(raw.items())
    elif isinstance(raw, list):
        pairs = [(str(x.get("code") or ""), str(x.get("label") or ""))
                 for x in raw if isinstance(x, dict)]
    else:
        raise ValueError("languages: ожидается список {code, label} или словарь")
    out: dict[str, str] = {}
    for code, label in pairs:
        code = str(code).strip().lower()
        label = str(label).strip()
        if not code and not label:
            continue
        if code != "auto" and not re.fullmatch(r"[a-z]{2,8}", code):
            raise ValueError(f"код языка «{code}»: 2–8 латинских букв или auto")
        if not label:
            raise ValueError(f"язык «{code}»: пустое название")
        out[code] = label
    if not out:
        raise ValueError("список языков пуст")
    if "auto" in out:
        out["auto"] = out.pop("auto")
    return out


def save_language_settings(payload: dict) -> dict:
    """Сохранить языковые настройки в `project.yaml` и вернуть новое состояние.

    Пишутся блоки: список языков, шаблоны промпта, фразы отказа, кросс-язык —
    одной записью файла. Язык ответа и флаг цитат — отдельными строками, чтобы
    их можно было менять из быстрых контролов панели.
    """
    items: list[tuple[str, str, dict]] = []

    langs = _clean_languages(payload["languages"]) if payload.get("languages") is not None else None
    if langs is not None:
        items.append(("llm", "languages", langs))

    prompts = payload.get("prompt")
    if prompts is not None:
        if not isinstance(prompts, dict):
            raise ValueError("prompt: ожидается словарь шаблонов")
        merged = prompt_templates()
        for key, value in prompts.items():
            key = str(key)
            if key not in ("language", "language_auto", "quote_on", "quote_off"):
                raise ValueError(f"prompt: неизвестный шаблон «{key}»")
            text = str(value or "").strip()
            if not text:
                raise ValueError(f"prompt.{key}: пустой шаблон")
            merged[key] = text
        items.append(("llm", "prompt", merged))

    refusal = payload.get("refusal")
    if refusal is not None:
        if not isinstance(refusal, dict):
            raise ValueError("refusal: ожидается словарь по языкам")
        merged = {code: dict(values) for code, values in
                  (_pc.get("llm.refusal") or {}).items() if isinstance(values, dict)}
        for code, values in refusal.items():
            code = str(code).strip().lower()
            if code != "auto" and not re.fullmatch(r"[a-z]{2,8}", code):
                raise ValueError(f"refusal: код языка «{code}»")
            if not isinstance(values, dict):
                raise ValueError(f"refusal.{code}: ожидается словарь фраз")
            bucket = merged.setdefault(code, {})
            for key, text in values.items():
                key = str(key)
                if key not in ("no_answer", "no_answer_empty", "no_answer_document"):
                    raise ValueError(f"refusal.{code}: неизвестная фраза «{key}»")
                text = str(text or "").strip()
                if not text:
                    raise ValueError(f"refusal.{code}.{key}: пустая фраза")
                bucket[key] = text
        # фразы удалённых языков не должны оставаться сиротами в профиле
        allowed = set(langs) if langs is not None else set(languages())
        merged = {code: values for code, values in merged.items() if code in allowed}
        items.append(("llm", "refusal", merged))

    cross = payload.get("cross_language")
    if cross is not None:
        if not isinstance(cross, dict):
            raise ValueError("cross_language: ожидается словарь")
        merged = cross_language_settings()
        merged.update({k: v for k, v in cross.items() if v is not None})
        lines_in = merged.get("languages")
        if isinstance(lines_in, str):
            lines_in = re.split(r"[,;\s]+", lines_in)
        codes = [str(x).strip().lower() for x in (lines_in or []) if str(x).strip()]
        for code in codes:
            if code != "auto" and not re.fullmatch(r"[a-z]{2,8}", code):
                raise ValueError(f"cross_language: код языка «{code}»")
        apply_to = "definition" if str(merged.get("apply_to")) == "definition" else "all"
        target = str(merged.get("target_lang") or "").strip().lower()
        if not target:
            raise ValueError("cross_language.target_lang: пусто")
        term_map = merged.get("term_map") or {}
        if isinstance(term_map, list):
            term_map = dict((str(x).split("=", 1) + [""])[:2] for x in term_map if "=" in str(x))
        if not isinstance(term_map, dict):
            raise ValueError("cross_language.term_map: ожидается словарь")
        merged.update({
            "enabled": bool(merged.get("enabled")),
            "languages": codes,
            "apply_to": apply_to,
            "target_lang": target,
            "model": str(merged.get("model") or "").strip(),
            "prompt": str(merged.get("prompt") or "").strip(),
            "term_map": {str(k).strip(): str(v).strip() for k, v in term_map.items()},
        })
        items.append(("search", "cross_language", merged))

    if items:
        _pc.set_blocks(items)

    language = payload.get("language")
    if language is not None and str(language).strip():
        code = str(language).strip().lower()
        if code not in languages():
            raise ValueError(f"неизвестный язык синтеза: {language}")
        _pc.set_value("llm.answer_language", code)

    tq = payload.get("translate_citations")
    if tq is not None:
        _pc.set_value("llm.translate_citations", bool(tq))

    _pc.reload()
    return language_settings()


def save_synth_settings(language: str | None = None, translate_citations=None,
                        citations_language: str | None = None) -> dict:
    """Сохранить язык синтеза и язык цитат в `project.yaml`.

    Пишем в профиль, а не в память процесса: настройка должна действовать и в CLI,
    и в боте после перезапуска. `set_value` правит одну строку, комментарии целы.
    """
    if language is not None:
        code = str(language).strip().lower()
        if code not in languages():
            raise ValueError(f"неизвестный язык синтеза: {language}")
        _pc.set_value("llm.answer_language", code)
    if citations_language is not None:
        code = str(citations_language).strip().lower()
        if code not in ("synth", "original") and code not in languages():
            raise ValueError(f"неизвестный язык цитат: {citations_language}")
        if code == "auto":           # «как в вопросе» — это тот же synth для цитат
            code = "synth"
        _pc.set_value("llm.citations_language", code)
        # старый булев флаг держим в согласии: его читают сборки без нового ключа
        _pc.set_value("llm.translate_citations", code != "original")
    elif translate_citations is not None:
        _pc.set_value("llm.translate_citations", bool(translate_citations))
        _pc.set_value("llm.citations_language",
                      "synth" if translate_citations else "original")
    _pc.reload()
    return synth_settings()

API_BASE: str = (os.environ.get("KB_API_BASE") or _prov.get("api_base")
                 or "https://api.1bitai.ru/v1").rstrip("/")

# Метка проекта: выдача по умолчанию фильтруется по ней. Пусто — фильтра нет.
DEFAULT_PROJECT: str = os.environ.get("KB_PROJECT") or (_PROFILE.get("project") or {}).get("key") or ""

# --- поиск -------------------------------------------------------------------

_search = _PROFILE.get("search") or {}
RRF_K: int = int(_search.get("rrf_k") or 60)
TOP_K: int = int(_search.get("top_k") or 8)
# глубина ленты для «искать далее»: сколько фрагментов ранжируется за один проход.
# Фиксирована и не зависит от размера страницы — иначе «следующая страница» пересчитывала бы
# голову выдачи и страницы не стыковались бы (замер: провал поиска из-за k*6 в пуле терминов).
DEEP_POOL: int = int(_search.get("deep_pool") or 120)
COS_THRESHOLD: float = float(_search.get("cos_threshold") or 0.45)
COS_THRESHOLD_CODE: float = float(_search.get("cos_threshold_code") or 0.35)
# порог для режима «шире»: ниже основной планки, чтобы добрать хвост и соседние фрагменты
COS_THRESHOLD_WIDE: float = float(_search.get("cos_threshold_wide") or 0.35)
COS_THRESHOLD_NEIGHBOUR: float = float(_search.get("cos_threshold_neighbour") or 0.30)
# порог в режиме «определение»: запрос там — один термин, и его косинус честно ниже,
# чем у длинного вопроса (замер: «social impact definition» 0.38 против «social impact»
# 0.55). Общий порог 0.45 отправлял такие фрагменты в weak и в хвост выдачи.
COS_THRESHOLD_DEFINITION: float = float(_search.get("cos_threshold_definition") or 0.36)
# Синтез/анализ: добирать найденный раздел документа ЦЕЛИКОМ, а не двумя соседними
# фрагментами. Для анализа этого не хватало: таблица, её пояснение и следующий шаг
# методики лежат в одном разделе, а в контекст попадали 2–3 куска.
EXPAND_SECTION: bool = bool(_search.get("expand_section", True))
# Потолки на раздел: раздел бывает размером с книгу (глава PDF на 400 фрагментов),
# и без предела промпт перестаёт влезать в контекст модели.
SECTION_MAX_CHUNKS: int = int(_search.get("section_max_chunks") or 40)
SECTION_MAX_CHARS: int = int(_search.get("section_max_chars") or 60000)
# Общий потолок контекста синтеза: разделов в выдаче до k штук, и по 60 тыс. знаков
# на каждый промпт не влезает в контекст модели.
SECTION_TOTAL_CHARS: int = int(_search.get("synth_context_max_chars") or 120000)


def definition_intent() -> dict:
    """Настройки распознавания интента «определение» (профиль → умолчания)."""
    return dict(_pc.get("search.definition_intent") or {})


def cross_language() -> dict:
    """Настройки кросс-языкового поиска (перевод запроса на язык корпуса)."""
    return dict(_pc.get("search.cross_language") or {})


# --- режим «исследование» -----------------------------------------------------

def _as_bool(value, default: bool = False) -> bool:
    """Булево из YAML/JSON/строки: «false» из формы не должно стать True."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in ("1", "true", "yes", "on", "да", "вкл")


def research_settings() -> dict:
    """Настройки режима «исследование» в нормализованном виде.

    Профиль → умолчания (`project_config.DEFAULTS["research"]`). Числа
    приводятся к int, промпты достраиваются умолчаниями: панель сохраняет
    только изменённые ключи, остальные должны остаться рабочими.
    """
    defaults = _pc.DEFAULTS.get("research") or {}
    conf = _pc.get("research") or {}
    out = {**defaults, **(conf if isinstance(conf, dict) else {})}

    prompts = dict(defaults.get("prompt") or {})
    if isinstance(out.get("prompt"), dict):
        for key, value in out["prompt"].items():
            if str(value or "").strip():
                prompts[str(key)] = str(value)

    facets = out.get("facets")
    if isinstance(facets, str):
        facets = re.split(r"[,;\n]+", facets)
    if not isinstance(facets, (list, tuple)):
        facets = defaults.get("facets") or []

    def num(key: str, default):
        raw = out.get(key)
        if raw is None or str(raw).strip() == "":
            return default
        try:
            return type(default)(raw)
        except (TypeError, ValueError):
            return default

    return {"enabled": _as_bool(out.get("enabled"), True),
            "bot": _as_bool(out.get("bot"), True),
            "max_subqueries": max(2, num("max_subqueries", 5)),
            "k_per_query": max(1, num("k_per_query", 4)),
            "max_fragments": max(2, num("max_fragments", 20)),
            "max_per_doc": max(1, num("max_per_doc", 2)),
            "refine_rounds": max(0, num("refine_rounds", 1)),
            "max_tokens": max(500, num("max_tokens", 6000)),
            "time_budget_s": max(5.0, float(num("time_budget_s", 150.0))),
            "plan_model": str(out.get("plan_model") or "").strip(),
            "synth_model": str(out.get("synth_model") or "").strip(),
            "facets": [str(x).strip() for x in facets if str(x).strip()],
            "prompt": prompts}


def save_research_settings(payload: dict) -> dict:
    """Сохранить настройки исследования в `project.yaml` и вернуть новое состояние.

    Скаляры правятся построчно (`set_value`), промпты и список аспектов — подблоками:
    так комментарии профиля остаются на месте.
    """
    if not isinstance(payload, dict):
        raise ValueError("ожидается объект с настройками исследования")
    current = research_settings()
    merged = dict(current)

    for key in ("enabled", "bot"):
        if payload.get(key) is not None:
            merged[key] = _as_bool(payload[key])
            _pc.set_value(f"research.{key}", merged[key])
    for key, cast in (("max_subqueries", int), ("k_per_query", int),
                      ("max_fragments", int), ("max_per_doc", int),
                      ("refine_rounds", int), ("max_tokens", int),
                      ("time_budget_s", float)):
        raw = payload.get(key)
        if raw is None or str(raw).strip() == "":
            continue
        try:
            value = cast(raw)
        except (TypeError, ValueError):
            raise ValueError(f"research.{key}: ожидается число, получено {raw!r}")
        if value < 0:
            raise ValueError(f"research.{key}: отрицательное значение")
        if isinstance(value, float) and value.is_integer():
            value = int(value)          # 150.0 в профиле читается хуже, чем 150
        _pc.set_value(f"research.{key}", value)
        merged[key] = value
    for key in ("plan_model", "synth_model"):
        if payload.get(key) is not None:
            value = str(payload[key]).strip()
            _pc.set_value(f"research.{key}", value)
            merged[key] = value

    facets = payload.get("facets")
    if facets is not None:
        if isinstance(facets, str):
            facets = re.split(r"[,;\n]+", facets)
        clean = [str(x).strip() for x in facets if str(x).strip()]
        if not clean:
            raise ValueError("research.facets: список аспектов пуст")
        _pc.set_value("research.facets", clean)
        merged["facets"] = clean

    prompts = payload.get("prompt")
    if isinstance(prompts, dict) and prompts:
        block = dict(merged.get("prompt") or {})
        for key in ("plan", "synth", "plan_ai"):
            if prompts.get(key) is None:
                continue
            text = str(prompts[key]).strip()
            if not text:
                raise ValueError(f"research.prompt.{key}: пустой шаблон")
            block[key] = text
        _pc.set_blocks([("research", "prompt", block)])
        merged["prompt"] = block

    _pc.reload()
    return research_settings()


def analysis_settings() -> dict:
    """Настройки режима «анализ» в нормализованном виде (профиль → умолчания).

    Числа приводятся к int/float, списки — к спискам строк, промпты и таблица цен
    достраиваются умолчаниями: панель может сохранить только изменённые ключи.
    """
    defaults = _pc.DEFAULTS.get("analysis") or {}
    conf = _pc.get("analysis") or {}
    out = {**defaults, **(conf if isinstance(conf, dict) else {})}

    prompts = dict(defaults.get("prompt") or {})
    if isinstance(out.get("prompt"), dict):
        for key, value in out["prompt"].items():
            if str(value or "").strip():
                prompts[str(key)] = str(value)

    prices = dict(defaults.get("prices") or {})
    if isinstance(out.get("prices"), dict):
        for model, row in out["prices"].items():
            if isinstance(row, dict):
                prices[str(model)] = dict(row)

    def as_list(key: str) -> list[str]:
        raw = out.get(key)
        if isinstance(raw, str):
            raw = re.split(r"[,;\n]+", raw)
        if not isinstance(raw, (list, tuple)):
            raw = defaults.get(key) or []
        return [str(x).strip() for x in raw if str(x).strip()]

    def num(key: str, default):
        raw = out.get(key)
        if raw is None or str(raw).strip() == "":
            return default
        try:
            return type(default)(raw)
        except (TypeError, ValueError):
            return default

    return {
        "enabled": _as_bool(out.get("enabled"), True),
        "top_docs": max(1, num("top_docs", 30)),
        "max_sources": max(0, num("max_sources", 0)),
        "search_parallel": min(16, max(1, num("search_parallel", 6))),
        "per_source_k": max(1, num("per_source_k", 8)),
        "threshold": min(0.95, max(0.0, float(num("threshold", 0.42)))),
        "multilingual": _as_bool(out.get("multilingual"), True),
        "languages": as_list("languages") or ["en", "ru"],
        "max_langs": max(0, num("max_langs", 2)),
        "sections_for_full_doc": max(1, num("sections_for_full_doc", 2)),
        "full_doc_sources": as_list("full_doc_sources"),
        "doc_max_chars": max(2000, num("doc_max_chars", 60000)),
        "summary_sentences": min(12, max(1, num("summary_sentences", 3))),
        "parallelism": min(8, max(1, num("parallelism", 4))),
        "max_tokens": max(300, num("max_tokens", 1400)),
        "synth_max_tokens": max(500, num("synth_max_tokens", 8000)),
        "seconds_per_doc": max(3.0, float(num("seconds_per_doc", 10.0))),
        "cache_max_docs": max(50, num("cache_max_docs", 3000)),
        "model": str(out.get("model") or "").strip(),
        "synth_model": str(out.get("synth_model") or "").strip(),
        "aspects": as_list("aspects"),
        "prices": prices,
        "prompt": prompts,
    }


def save_analysis_settings(payload: dict) -> dict:
    """Сохранить настройки анализа в `project.yaml` (скаляры построчно, блоки — подблоками)."""
    if not isinstance(payload, dict):
        raise ValueError("ожидается объект с настройками анализа")
    current = analysis_settings()
    merged = dict(current)

    for key in ("enabled", "multilingual"):
        if payload.get(key) is not None:
            merged[key] = _as_bool(payload[key])
            _pc.set_value(f"analysis.{key}", merged[key])
    for key, cast in (("top_docs", int), ("max_sources", int), ("per_source_k", int),
                      ("search_parallel", int),
                      ("max_langs", int), ("sections_for_full_doc", int),
                      ("doc_max_chars", int), ("summary_sentences", int),
                      ("parallelism", int), ("max_tokens", int),
                      ("synth_max_tokens", int)):
        raw = payload.get(key)
        if raw is None or str(raw).strip() == "":
            continue
        try:
            value = cast(raw)
        except (TypeError, ValueError):
            raise ValueError(f"analysis.{key}: ожидается целое число, получено {raw!r}")
        low = 0 if key == "max_sources" else 1      # 0 источников = без потолка
        if value < low:
            raise ValueError(f"analysis.{key}: значение должно быть "
                             + ("неотрицательным" if low == 0 else "положительным"))
        if key == "summary_sentences" and value > 12:
            raise ValueError("analysis.summary_sentences: максимум 12 предложений")
        _pc.set_value(f"analysis.{key}", value)
        merged[key] = value
    for key in ("threshold", "seconds_per_doc"):
        raw = payload.get(key)
        if raw is None or str(raw).strip() == "":
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            raise ValueError(f"analysis.{key}: ожидается число, получено {raw!r}")
        if value <= 0:
            raise ValueError(f"analysis.{key}: значение должно быть положительным")
        if value.is_integer():
            value = int(value)
        _pc.set_value(f"analysis.{key}", value)
        merged[key] = value
    for key in ("model", "synth_model"):
        if payload.get(key) is not None:
            value = str(payload[key]).strip()
            _pc.set_value(f"analysis.{key}", value)
            merged[key] = value
    for key in ("languages", "aspects"):
        if payload.get(key) is None:
            continue
        raw = payload[key]
        if isinstance(raw, str):
            raw = re.split(r"[,;\n]+", raw)
        clean = [str(x).strip() for x in raw if str(x).strip()]
        if key == "languages" and not clean:
            raise ValueError("analysis.languages: список языков пуст")
        _pc.set_value(f"analysis.{key}", clean)
        merged[key] = clean

    prompts = payload.get("prompt")
    if isinstance(prompts, dict) and prompts:
        block = dict(merged.get("prompt") or {})
        for key in ("doc", "synth"):
            if prompts.get(key) is None:
                continue
            text = str(prompts[key]).strip()
            if not text:
                raise ValueError(f"analysis.prompt.{key}: пустой шаблон")
            block[key] = text
        _pc.set_blocks([("analysis", "prompt", block)])
        merged["prompt"] = block

    prices = payload.get("prices")
    if isinstance(prices, dict) and prices:
        block = dict(merged.get("prices") or {})
        for model, row in prices.items():
            if not isinstance(row, dict):
                raise ValueError(f"analysis.prices.{model}: ожидается объект in/out/cache")
            clean = {}
            for field in ("in", "out", "cache"):
                if row.get(field) is None:
                    continue
                try:
                    clean[field] = float(row[field])
                except (TypeError, ValueError):
                    raise ValueError(f"analysis.prices.{model}.{field}: ожидается число")
            if not clean:
                continue
            block[str(model)] = {**(block.get(str(model)) or {}), **clean}
        _pc.set_blocks([("analysis", "prices", block)])
        merged["prices"] = block

    _pc.reload()
    return analysis_settings()



def api_key() -> str:
    """Ключ провайдера: окружение → .env проекта → резервное имя (совместимость)."""
    primary = (_prov.get("api_key_env") or "KB_API_KEY").strip()
    key = _pc.secret(primary)
    if key:
        return key
    backup = (_prov.get("api_key_fallback_env") or "").strip()
    if backup:
        key = _pc.secret(backup)
        if key:
            return key
    raise RuntimeError(
        f"не найден ключ API: задайте переменную окружения {primary} "
        f"(или {backup or 'KB_API_KEY'}) либо строку {primary}=... в {BASE}/.env")


def write_if_changed(path, text: str, encoding: str = "utf-8") -> bool:
    """Записать файл, только если содержимое реально изменилось.

    mtime выгрузки — это признак свежести (`kb.health`) и сигнал «надо пересобирать
    эпизоды». Ингест, который ничего не изменил, не должен касаться файла: иначе
    ночная сборка запускается по изменению, которого не было. Возвращает True, если
    файл перезаписан.
    """
    import pathlib as _pl

    p = _pl.Path(path)
    data = text.encode(encoding)
    try:
        if p.exists() and p.read_bytes() == data:
            return False
    except OSError:
        pass
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, p)
    return True


def reload() -> None:
    """Перечитать профиль в живом процессе (после правки project.yaml)."""
    global _PROFILE, DEFAULT_PROJECT
    _PROFILE = _pc.reload()
    DEFAULT_PROJECT = os.environ.get("KB_PROJECT") or (_PROFILE.get("project") or {}).get("key") or ""
