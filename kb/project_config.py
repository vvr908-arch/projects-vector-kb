# -*- coding: utf-8 -*-
"""Профиль проекта — единственная точка проектной настройки базы знаний.

Зачем: механизм `kb` не должен знать про конкретный проект. Всё проектное
(корень данных, метка проекта, домены заказчика, чаты, пространство Confluence,
модели и провайдер, пороги поиска) лежит в одном файле `project.yaml`.

Где ищется профиль (первое найденное):
    1. переменная окружения `KB_PROJECT_CONFIG` — путь к файлу;
    2. `$KB_HOME/project.yaml` (или .yml/.json);
    3. `<корень пакета>/kb/project.yaml` — рядом с кодом.

Корень данных (`KB_HOME`) — переменная окружения, иначе родительский каталог
пакета (`.../kb/__init__.py` → `...`). Из него выводится каталог данных
`kb/data` (переопределяется `KB_DATA`).

Секреты (токены, ключи) в профиль НЕ пишутся: только имена переменных.
Значения берутся из окружения, `$KB_HOME/.env` или `~/.kb/secrets.env`.
"""
from __future__ import annotations

import functools
import json
import os
import pathlib
import re
from typing import Any

CONFIG_NAMES = ("project.yaml", "project.yml", "project.json")

# пустой профиль: механизм работает и без конфига (только без проектной специфики)
DEFAULTS: dict = {
    "project": {
        "key": "",
        "name": "",
        "default": "не определено",
        "email_fallback": "другое",
        "source_defaults": {},
        "projects": [],
    },
    "provider": {
        "api_base": "https://api.1bitai.ru/v1",
        "api_key_env": "KB_API_KEY",
        "api_key_fallback_env": "CORP_KEY",
        "api_key_file": "",
    },
    "embeddings": {"model": "bge-m3", "dim": 1024, "backend": "auto", "batch": 32},
    "llm": {
        "chat_model": "deepseek-v4-flash-thinking",
        "answer_model": "deepseek-v4-flash",
        "cheap_model": "gemma-4-26b-a4b-it",
        # язык синтеза и перевод цитат: настройка проекта, а не кода. Коды языков
        # и их названия — из `languages`; значение `auto` — язык вопроса.
        "answer_language": "ru",
        "translate_citations": False,
        "languages": {
            "ru": "русский",
            "en": "английский",
            "auto": "как в вопросе",
        },
        # Текст правил — тоже настройка, а не константа кода: формулировки языка
        # ответа и цитат правятся в панели. Плейсхолдеры: {language}, {code}, {target}.
        "prompt": {
            "language": ("Пиши ответ на языке: {language} ({code}). Коды ФР/ФТ/ЧТЗ, номера, "
                         "даты, формулы и точные наименования объектов переписывай как в "
                         "источнике и не переводи. Кратко, без вступлений; до 12 строк, "
                         "если не просят подробнее."),
            "language_auto": ("Пиши на языке вопроса; если он неочевиден — по-русски. Кратко, "
                              "без вступлений; до 12 строк, если не просят подробнее."),
            "quote_on": ("Каждую дословную цитату из фрагмента переводи на {target}: сначала "
                         "перевод в кавычках, затем оригинал в скобках. Если язык цитаты — "
                         "{target_lang}, приводи её ОДИН раз в кавычках, без повтора того же "
                         "текста в скобках. Коды ФР/ФТ/ЧТЗ, номера, даты, формулы и "
                         "наименования объектов не переводи."),
            "quote_off": ("Цитаты из фрагментов приводи дословно на языке оригинала и не "
                          "переводи их; перевод уместен только по прямой просьбе."),
        },
        # Служебные фразы отказа пишет код, а не модель: язык берётся по коду синтеза,
        # неизвестный язык — `en` (нейтральнее), затем ru.
        "refusal": {
            "ru": {
                "no_answer": "В доступных материалах ответа нет.",
                "no_answer_empty": "В доступных материалах ответа нет: поиск не нашёл релевантных фрагментов.",
                "no_answer_document": "В материалах по этому документу описания нет.",
            },
            "en": {
                "no_answer": "No answer in the available materials.",
                "no_answer_empty": "No answer in the available materials: the search found no relevant fragments.",
                "no_answer_document": "The materials for this document do not describe it.",
            },
        },
    },
    "search": {
        "rrf_k": 60,
        "top_k": 8,
        "cos_threshold": 0.45,
        "cos_threshold_code": 0.35,
        # Режим «определение»: служебные слова вопроса («определение», «definition»)
        # снимаются, поиск идёт по термину, а фрагменты с маркером определения рядом
        # с термином получают буст. Паттерны, маркеры и веса — настройка проекта.
        "cos_threshold_definition": 0.36,
        "definition_intent": {
            "enabled": True,
            # Порядок важен: первая подошедшая обёртка даёт термин. Группа `term`
            # обязательна — из неё берётся сам термин.
            "patterns": [
                r"^\s*(?:что\s+такое|что\s+значит|что\s+означает|определение|"
                r"дай\s+определение|определи|смысл)\s+(?:термина\s+|понятия\s+)?(?P<term>.+)$",
                r"^\s*(?:what\s+(?:is|are)|what\s+does|define|definition\s+of|"
                r"meaning\s+of|explain)\s+(?P<term>.+)$",
                r"^\s*(?P<term>.+?)\s*[—:–-]\s*(?:определение|definition|meaning)\s*[.?]?$",
                r"^\s*(?P<term>.+?)\s+(?:определение|definition|meaning)\s*[.?]?$",
                r"^\s*(?:definition|определение)\s+(?:of|для)?\s*(?P<term>.+)$",
            ],
            # слова-обёртки по краям термина («what is A theory of change» → «theory of change»)
            "term_stopwords": ["a", "an", "the", "это", "определение", "определения",
                               "термин", "термина", "понятие", "понятия", "значение",
                               "of", "для", "смысл"],
            # если паттерн не сработал, но в вопросе есть такое слово — считаем интентом
            "intent_words": ["определение", "определения", "определении", "дефиниция",
                             "definition", "definitions", "define", "defined",
                             "meaning", "значение", "смысл"],
            # маркеры определения рядом с термином (окно `window` символов)
            "markers": [
                r"(?:is|are|was|were)\s+(?:defined|described|understood|referred\s+to)\s+(?:as|to)",
                r"\brefers?\s+to\b",
                r"\bmeans\b",
                r"\bdefined\s+as\b",
                r"—\s*это\b", r"–\s*это\b",
                r"\bопределя\w*\s+как\b",
                r"\bпонима\w*\s+(?:как|под)\b",
                r"\bознача\w*\b",
                r"\bпредставля\w*\s+собой\b",
                r"\bназыва\w*\b",
            ],
            # слабые маркеры: «X is a …» — определение по конструкции, но так же
            # выглядит обычное упоминание, поэтому вклад вдвое меньше
            "markers_weak": [
                r"\bis\s+(?:a|an)\s+\S",
                r"\bare\s+(?:a|an)\s+\S",
                r"\([A-Za-zА-Яа-я0-9]{2,6}\)\s*,?\s*(?:is|are)\b",
            ],
            "window": 320,
            "section_hint": r"glossar|глоссари|terminolog|термины|словарь\s+термин|dictionary",
            "boost": 0.05,
        },
        # Кросс-язык: запрос на другом языке переводится на язык корпуса и ищется
        # двумя проходами, результаты сливаются по RRF.
        "cross_language": {
            "enabled": True,
            "languages": ["en", "ru"],  # языки корпуса: переводим на каждый, кроме языка запроса
            "apply_to": "all",          # all | definition
            "target_lang": "en",        # основной язык корпуса (первый в списке)
            "model": "",                # пусто → llm.chat_model
            # канонические соответствия терминов: перевод берётся отсюда, а не от модели
            "term_map": {},
            "prompt": ("Переведи поисковый запрос на {target_language}. "
                       "Не рассуждай и не объясняй: верни только перевод в одну строку, "
                       "без кавычек, без пояснений и без транслитерации. Если запрос — "
                       "термин, верни его общепринятый перевод.\n\n{text}"),
        },
    },
    # Режим «исследование»: вопрос → план из нескольких запросов → слияние выдачи
    # → синтез по разделам. Лимиты и промпты — настройка проекта, а не кода.
    "research": {
        "enabled": True,
        # отдельный выключатель именно для Telegram-бота: команда платная
        # (2–3 вызова модели), в группе её включают осознанно
        "bot": True,
        "max_subqueries": 5,
        "k_per_query": 4,
        "max_fragments": 20,
        "max_per_doc": 2,
        "refine_rounds": 1,
        "max_tokens": 6000,
        "time_budget_s": 150,
        # пусто → llm.cheap_model для плана и llm.chat_model для синтеза
        "plan_model": "",
        "synth_model": "",
        "facets": ["определение", "механизм и как работает", "участники и сроки",
                   "цифры и факты", "ограничения и риски", "примеры"],
        "prompt": {
            # Флаг «ИИ-поиск»: аспекты не берутся из списка `facets`, модель
            # определяет их сама по смыслу вопроса — поэтому в шаблоне нет {facets}.
            "plan_ai": (
                "Ты планируешь поиск по локальной базе знаний проекта внедрения "
                "{INTRO}. Вопрос задан живым человеком и может быть сформулирован "
                "криво, с лишними словами и подразумеваемыми частями.\n"
                "Шаг 1. Пойми, что именно спрашивают: какой предмет и какой факт или "
                "решение нужны на самом деле, какие части вопроса подразумеваются "
                "(например, «сколько времени» требует замеров, трудозатрат и оценок, "
                "«почему так» — причин, истории и договорённостей, «кто отвечает» — "
                "ролей и границ ответственности).\n"
                "Шаг 2. Сам определи аспекты — по СМЫСЛУ вопроса, а не по шаблону. "
                "Аспект — сторона темы, по которой в материалах может быть отдельный "
                "ответ. Не дроби вопрос механически, не повторяй его целиком. "
                "Аспектов должно быть не больше {max}; если по смыслу их меньше — "
                "верни меньше.\n"
                "Шаг 2.1. Отбрось аспекты, которые не отвечают на вопрос. Аспект "
                "обязан содержать ИСКОМЫЙ ПРИЗНАК, а не только предмет разговора. "
                "Если спрашивают «сколько времени», «какие трудозатраты», «сколько "
                "стоит», «как часто», то и в аспекте, и в его запросе обязан быть "
                "признак измерения: время, трудозатраты, норматив, оценка, "
                "длительность, стоимость, ручной ввод. Аспект из одного наименования "
                "объекта («объекты учёта», «ресурсная спецификация 1С ERP», «версии "
                "платформы») — брак: ответа на вопрос в таких материалах нет, а поиск "
                "вернёт фрагменты, где объект просто упомянут. Два точных аспекта "
                "лучше трёх, где третий — про соседнюю тему.\n"
                "Шаг 3. На каждый аспект дай короткий поисковый запрос из 2–8 слов "
                "терминами проекта (коды ЧТЗ и ФР, наименования объектов 1С, имена "
                "документов), без слов «найди», «расскажи», «что известно», без "
                "кавычек и нумерации. Запрос обязан соединять предмет с искомым "
                "признаком: «трудозатраты технолога ресурсная спецификация», а не "
                "«ресурсная спецификация 1С ERP». Запросы не должны повторять друг "
                "друга.\n"
                "Шаг 3.1. Не пиши в запросе названия конфигураций и версий («1С ERP», "
                "«Управление предприятием 2», «8.3.27.1688»), если вопрос не о них: "
                "такие слова тянут фрагменты, где версия просто перечислена, и "
                "вытесняют ответ по существу.\n"
                "Вопрос: {question}\n"
                "Верни ТОЛЬКО JSON без пояснений:\n"
                '{"shape": "из каких разделов должен состоять ответ, одной строкой", '
                '"aspects": ["аспект", "…"], '
                '"subqueries": [{"q": "поисковый запрос", "aspect": "аспект"}]}'),
            "plan": (
                "Ты готовишь поиск по локальной базе знаний проекта. Разбей "
                "исследовательский вопрос на {max} поисковых запросов — по одному на "
                "аспект темы: {facets}. Каждый запрос — короткая фраза из 2–8 слов, "
                "без слов «найди», «расскажи», «что известно», без кавычек и нумерации. "
                "Запросы не должны повторять друг друга и сам вопрос целиком: нужны "
                "разные стороны темы, чтобы поиск не вернул одно и то же.\n"
                "Вопрос: {question}\n"
                "Верни ТОЛЬКО JSON без пояснений:\n"
                '{"shape": "из каких разделов должен состоять ответ, одной строкой", '
                '"subqueries": [{"q": "поисковый запрос", "aspect": "аспект"}]}'),
            "synth": (
                "Ты — аналитик по проекту внедрения {INTRO}. Отвечай ТОЛЬКО по "
                "приведённым фрагментам.\n"
                "Правила:\n"
                "1. Ответ строится по аспектам исследования из плана: раздел на аспект, "
                "в разделе 1–4 предложения по существу.\n"
                "2. Каждое утверждение помечай ссылкой на фрагмент: [S1], [S2].\n"
                "3. Если по аспекту во фрагментах ответа нет — напиши это прямо в его "
                "разделе и не додумывай.\n"
                "4. Если фрагменты противоречат друг другу — покажи оба и отметь расхождение.\n"
                "5. Коды, номера, даты, формулы и наименования объектов переписывай точно, "
                "как во фрагменте.\n"
                "6. Заверши коротким разделом «Чего в материалах нет» по аспектам, где "
                "ответа не нашлось.\n"
                "7. Ссылайся только на те источники, где действительно есть ответ; не "
                "перечисляй остальные и не пиши, что в них «упоминаний нет».\n"
                "8. Если материалов не хватило ни по одному аспекту — начни ответ ровно "
                "со слова NOTFOUND, затем одной строкой скажи, чего не хватает.\n"
                "9. {QUOTE_RULES}\n\n{LANG_RULES}"),
        },
    },
    # Режим «Анализ»: скрининг по источникам → параллельный анализ каждого документа
    # → единый отчёт по аспектам. Дороже «исследования» на порядок: это осознанный
    # инструмент исследователя, а не ответ на каждый вопрос.
    "analysis": {
        "enabled": True,
        "top_docs": 30,              # сколько документов уходит в анализ
        "max_sources": 0,            # 0 — все источники под фильтрами (потолка нет)
        "search_parallel": 6,        # сколько источников скрининга искать одновременно
        "per_source_k": 8,           # фрагментов на запрос в каждом источнике
        "threshold": 0.42,           # порог косинуса: ниже — документ отбрасывается на скрининге
        "multilingual": True,        # искать запрос и его переводы на языки корпуса
        "languages": ["en", "ru"],
        "max_langs": 2,
        "sections_for_full_doc": 2,  # ≥ N релевантных разделов → в модель идёт документ целиком
        "full_doc_sources": [],      # пусто — умолчания кода: только документные источники
                                     # (confluence/pdf/xlsx/мастер); у чата doc_id — весь чат
        "doc_max_chars": 60000,      # потолок текста документа (глава PDF бывает огромной)
        "summary_sentences": 3,      # сколько предложений в summary на документ (1–12)
        "parallelism": 4,            # одновременных субагентов
        "max_tokens": 1400,          # на анализ одного документа
        "synth_max_tokens": 8000,    # на сводный отчёт (reasoning ест запас)
        "seconds_per_doc": 10,       # для оценки времени (замер: 3–7 с на документ)
        "cache_max_docs": 3000,      # потолок кэша разборов (файл на документ)
        "model": "",                 # пусто → llm.answer_model
        "synth_model": "",           # пусто → llm.answer_model (сборка, не рассуждение)
        "aspects": [],               # пусто → аспекты берутся из находок субагентов
        # Таблица цен для оценки стоимости ($ за 1M токенов). Пусто — умолчания кода
        # (тариф bit-hosted на 02.12.2026); в проекте можно переопределить.
        "prices": {},
        "prompt": {
            "doc": (
                "Ты анализируешь ОДИН документ корпуса на соответствие вопросу исследователя.\n"
                "Вопрос: {question}\nАспекты, которые интересуют: {aspects}\n"
                "Язык ответа: {language}\n\n"
                "Документ: {title} (источник: {source}, раздел(ы): {sections}, режим: {mode})\n"
                "---\n{document}\n---\n\n"
                "Правила:\n"
                "1. Оценивай только по тексту документа. Внешние знания не используй.\n"
                "2. Релевантен документ или нет — решай по вопросу, а не по отдельным словам: "
                "«слово встретилось» ещё не значит «есть ответ».\n"
                "3. Каждое содержательное утверждение подкрепляй короткой дословной цитатой (до 300 знаков).\n"
                "4. Язык ответа — {language}: на нём пиши summary, finding, aspect и reason, "
                "даже если документ на другом языке.\n"
                "5. {QUOTE_RULES}\n"
                "6. Развёрнутость summary — до {summary_sentences} предложений на документ: "
                "что именно даёт документ по вопросу, без пересказа всего текста.\n"
                "7. Если ответа нет — так и напиши: это ценный результат, а не ошибка.\n\n"
                "Верни ТОЛЬКО JSON без пояснений:\n"
                '{"relevant": true|false, "summary": "до {summary_sentences} предложений о том, что даёт документ по вопросу", '
                '"findings": [{"aspect": "аспект", "finding": "что нашлось", "quote": "цитата"}], '
                '"reason": "почему нерелевантен (только если relevant=false)"}'),
            "synth": (
                "Ты — аналитик проекта внедрения. Ниже результаты анализа ОТДЕЛЬНЫХ документов "
                "по одному вопросу. Собери единый отчёт.\n"
                "Вопрос: {question}\nАспекты: {aspects}\nЯзык ответа: {language}\n\n"
                "Правила:\n"
                "1. Структура — по аспектам: раздел на аспект. В каждом разделе — что удалось "
                "найти и в каких документах (имя документа в квадратных скобках).\n"
                "2. Опирайся ТОЛЬКО на результаты анализа ниже; ничего не додумывай.\n"
                "3. Если по аспекту ничего нет — скажи это прямо в его разделе.\n"
                "4. Не упоминай документы, которых нет в результатах, и не пиши про них "
                "«нерелевантен»: список рассмотренных и отклонённых документов добавит "
                "программа.\n"
                "5. Не пересказывай документы по одному: отчёт нужен по аспектам.\n"
                "6. Цитаты из результатов приводи дословно на языке оригинала и НЕ переводи "
                "их на язык ответа: переводится только твой текст отчёта, сами цитаты "
                "остаются как в документе (коды ФР/ФТ/ЧТЗ, номера и даты — всегда как есть).\n\n"
                "РЕЗУЛЬТАТЫ:\n{results}\n"),
        },
    },
    "sources": {},
    "scopes": [],
    "chunking": {},
}


def _read_yaml_or_json(path: pathlib.Path) -> dict:
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() in (".yaml", ".yml"):
        try:
            import yaml
        except ImportError as e:  # профиль в YAML требует pyyaml
            raise RuntimeError(
                f"для {path.name} нужен pyyaml (pip install pyyaml) "
                f"либо profile.json вместо yaml") from e
        data = yaml.safe_load(text) or {}
    else:
        data = json.loads(text or "{}")
    if not isinstance(data, dict):
        raise RuntimeError(f"{path}: ожидался объект на верхнем уровне")
    return data


def home() -> pathlib.Path:
    """Корень проекта (где лежат исходники и данные). `KB_HOME` перебивает."""
    env = os.environ.get("KB_HOME")
    if env:
        return pathlib.Path(env).expanduser().resolve()
    return pathlib.Path(__file__).resolve().parents[1]


def data_dir() -> pathlib.Path:
    """Каталог данных базы (`kb.sqlite`, `vectors.npy`, `raw/`). `KB_DATA` перебивает."""
    env = os.environ.get("KB_DATA")
    if env:
        return pathlib.Path(env).expanduser().resolve()
    return home() / "kb" / "data"


def config_path() -> pathlib.Path | None:
    """Путь к действующему профилю проекта (None — профиля нет)."""
    env = os.environ.get("KB_PROJECT_CONFIG")
    if env:
        path = pathlib.Path(env).expanduser()
        if path.exists():
            return path.resolve()
        raise RuntimeError(f"KB_PROJECT_CONFIG указывает на отсутствующий файл: {path}")
    for base in (home(), home() / "kb"):
        for name in CONFIG_NAMES:
            path = base / name
            if path.exists():
                return path
    return None


def _merge(base: dict, extra: dict) -> dict:
    """Глубокое слияние: профиль дополняет умолчания, не теряя отсутствующие ключи."""
    out = dict(base)
    for key, val in (extra or {}).items():
        if isinstance(val, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], val)
        else:
            out[key] = val
    return out


@functools.lru_cache(maxsize=8)
def _load_cached(_stamp: tuple) -> dict:
    path = config_path()
    if path is None:
        return dict(DEFAULTS)
    return _merge(DEFAULTS, _read_yaml_or_json(path))


def load() -> dict:
    """Профиль проекта (кэш сбрасывается при изменении файла)."""
    path = config_path()
    stamp = (str(path), path.stat().st_mtime if path and path.exists() else 0.0)
    return _load_cached(stamp)


def reload() -> dict:
    """Перечитать профиль (нужно после правки файла в живом процессе)."""
    _load_cached.cache_clear()
    return load()


def get(dotted: str, default: Any = None) -> Any:
    """Значение по пути через точку: `sources.confluence.space`."""
    node: Any = load()
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            return default
        node = node[part]
    return node if node is not None else default


def set_value(dotted: str, value: Any) -> dict:
    """Записать `секция.ключ` в профиль, сохранив комментарии и формат файла.

    `yaml.safe_dump` убил бы комментарии — а профиль документирован построчно,
    поэтому правим только нужную строку. Комментарий в конце строки остаётся
    на месте, отступ и порядок ключей не меняются. Новый ключ дописывается
    последним в своей секции, новая секция — в конец файла.

    Нужен живой панели: язык синтеза и перевод цитат меняются из интерфейса,
    и значение должно лечь в `project.yaml`, а не в память процесса.
    """
    path = config_path()
    if path is None:
        raise RuntimeError("профиль проекта не найден: нет project.yaml")
    if path.suffix.lower() == ".json":
        data = _read_yaml_or_json(path)
        node = data
        parts = dotted.split(".")
        for part in parts[:-1]:
            node = node.setdefault(part, {})
            if not isinstance(node, dict):
                raise RuntimeError(f"{path.name}: «{part}» — не словарь")
        node[parts[-1]] = value
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8")
        _load_cached.cache_clear()
        return load()

    parts = dotted.split(".")
    if len(parts) != 2:
        raise ValueError("ожидается путь вида «секция.ключ»")
    section, key = parts

    raw = path.read_bytes()
    crlf = b"\r\n" in raw
    lines = raw.decode("utf-8").splitlines()

    def scalar(val: Any) -> str:
        def one(text: Any) -> str:
            text = str(text)
            plain = re.fullmatch(r"[A-Za-z0-9_./:-]+", text) is not None
            if plain and text.lower() not in ("true", "false", "null", "yes", "no",
                                              "on", "off", "~"):
                return text
            return json.dumps(text, ensure_ascii=False)

        if isinstance(val, bool):
            return "true" if val else "false"
        if isinstance(val, (int, float)):
            return str(val)
        if isinstance(val, (list, tuple)):
            # список — потоком в одну строку: `str(list)` дал бы python-представление
            # («['a', 'b']») и в YAML это оказалось бы СТРОКОЙ, а не списком
            return "[" + ", ".join(one(x) for x in val) + "]"
        return one(val)

    head = re.compile(rf"^{re.escape(section)}\s*:\s*(#.*)?$")
    item = re.compile(rf"^(\s+){re.escape(key)}\s*:\s*(.*)$")
    sec_start = next((i for i, line in enumerate(lines) if head.match(line)), None)
    if sec_start is None:
        while lines and not lines[-1].strip():
            lines.pop()
        lines += ["", f"{section}:", f"  {key}: {scalar(value)}"]
    else:
        # границы секции: до первой строки без отступа, которая не пустая и не комментарий
        sec_end = len(lines)
        for i in range(sec_start + 1, len(lines)):
            line = lines[i]
            if line.strip() and not line[:1].isspace() and not line.lstrip().startswith("#"):
                sec_end = i
                break
        target = None
        for i in range(sec_start + 1, sec_end):
            if item.match(lines[i]):
                target = i
                break
        if target is not None:
            m = item.match(lines[target])
            tail = re.match(r"^(\S*)(\s+#.*)?$", m.group(2) or "")
            comment = (tail.group(2) or "") if tail else ""
            lines[target] = f"{m.group(1)}{key}: {scalar(value)}{comment}"
        else:
            # вставка в конец секции: после последней непустой строки с отступом
            last = sec_start
            for i in range(sec_start + 1, sec_end):
                if lines[i].strip() and lines[i][:1].isspace():
                    last = i
            indent = "  "
            for i in range(sec_start + 1, sec_end):
                m = re.match(r"^(\s+)\S", lines[i])
                if m:
                    indent = m.group(1)
                    break
            lines.insert(last + 1, f"{indent}{key}: {scalar(value)}")

    body = "\r\n".join(lines) + ("\r\n" if crlf else "\n")
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(body, encoding="utf-8", newline="")
    os.replace(tmp, path)
    _load_cached.cache_clear()
    return load()


def _block_lines(key: str, value: dict) -> list[str]:
    """YAML-строки подблока: ключ на уровне секции (2), содержимое — глубже (4+)."""
    if not value:
        return [f"  {key}: {{}}"]
    import yaml

    class _Dumper(yaml.SafeDumper):
        """Списки скаляров — в потоке (`[en, ru]`), словари — блоками.

        `safe_dump` умеет либо всё блоком (список уезжает на отдельные строки
        без отступа), либо всё потоком (весь блок одной длинной строкой).
        Профиль читают люди, поэтому нужен ровно этот компромисс.
        """

    def _represent_list(dumper, data):
        flow = all(not isinstance(x, (dict, list)) for x in data) and len(data) <= 8
        return dumper.represent_sequence("tag:yaml.org,2002:seq", data,
                                         flow_style=bool(flow))

    def _represent_str(dumper, data):
        """Многострочные тексты — литеральным блоком (`|`), а не свёрнутой строкой.

        Промпты и правила читает человек: дамп по умолчанию растягивает их на
        десятки строк с пустыми строками между ними, и править такое в профиле
        невозможно. Значение при этом разбирается обратно байт в байт.
        """
        style = "|" if "\n" in data else None
        return dumper.represent_scalar("tag:yaml.org,2002:str", data, style=style)

    _Dumper.add_representer(list, _represent_list)
    _Dumper.add_representer(str, _represent_str)
    dumped = yaml.dump(value, Dumper=_Dumper, allow_unicode=True, sort_keys=False,
                       default_flow_style=False, width=10 ** 6)
    # дамп даёт корневые пары без отступа: сдвигаем их на 4, чтобы они оказались
    # вложенными в ключ на уровне 2, а более глубокие уровни сохранили структуру
    body = [("    " + line) if line.strip() else "" for line in dumped.rstrip("\n").splitlines()]
    return [f"  {key}:"] + body


def _replace_block(lines: list[str], section: str, key: str, value: dict) -> None:
    """Заменить (или дописать) подблок `section → key` в списке строк файла."""
    block = _block_lines(key, value)
    head = re.compile(rf"^{re.escape(section)}\s*:\s*(#.*)?$")
    sec_start = next((i for i, line in enumerate(lines) if head.match(line)), None)
    if sec_start is None:
        while lines and not lines[-1].strip():
            lines.pop()
        lines += ["", f"{section}:"] + block
        return

    # границы секции: до первой строки без отступа, кроме пустых и комментариев
    sec_end = len(lines)
    for i in range(sec_start + 1, len(lines)):
        line = lines[i]
        if line.strip() and not line[:1].isspace() and not line.lstrip().startswith("#"):
            sec_end = i
            break

    item = re.compile(rf"^(\s+){re.escape(key)}\s*:")
    start = next((i for i in range(sec_start + 1, sec_end) if item.match(lines[i])), None)
    if start is None:
        # дописать последним в секции: после последней непустой строки с отступом
        last = sec_start
        for i in range(sec_start + 1, sec_end):
            if lines[i].strip() and lines[i][:1].isspace():
                last = i
        lines[last + 1:last + 1] = block
        return

    indent = len(item.match(lines[start]).group(1))
    end, last = start + 1, start
    while end < sec_end:
        line = lines[end]
        if line.strip():
            cur = len(line) - len(line.lstrip())
            if cur <= indent:
                break
            last = end
        end += 1
    # пустые строки в хвосте блока — уже разделитель, их не съедаем
    lines[start:last + 1] = block


def set_blocks(items: list[tuple[str, str, dict]]) -> dict:
    """Записать несколько подблоков профиля одной записью файла.

    `set_value` правит одну строку, а здесь нужны целые подблоки: список языков,
    шаблоны промпта, фразы отказа, настройки кросс-языка. Комментарии вне блоков
    остаются на месте — профиль документирован построчно, и `yaml.safe_dump`
    всего файла их бы стёр.
    """
    path = config_path()
    if path is None:
        raise RuntimeError("профиль проекта не найден: нет project.yaml")
    for section, key, value in items:
        if not isinstance(value, dict):
            raise ValueError(f"{section}.{key}: ожидается словарь")

    if path.suffix.lower() == ".json":
        data = _read_yaml_or_json(path)
        for section, key, value in items:
            node = data
            for part in section.split("."):
                node = node.setdefault(part, {})
                if not isinstance(node, dict):
                    raise RuntimeError(f"{path.name}: «{part}» — не словарь")
            node[key] = value
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8")
        _load_cached.cache_clear()
        return load()

    raw = path.read_bytes()
    crlf = b"\r\n" in raw
    lines = raw.decode("utf-8").splitlines()
    for section, key, value in items:
        _replace_block(lines, section, key, value)
    text = "\r\n".join(lines) + ("\r\n" if crlf else "\n")
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="")
    os.replace(tmp, path)
    _load_cached.cache_clear()
    return load()


def set_block(section: str, key: str, value: dict) -> dict:
    """Один подблок: обёртка над `set_blocks`."""
    return set_blocks([(section, key, value)])


def source(name: str) -> dict:
    """Настройки одного источника (`sources.<name>`), всегда словарь."""
    val = get(f"sources.{name}", {}) or {}
    return val if isinstance(val, dict) else {}


def path_of(dotted: str, default: Any = None) -> pathlib.Path | None:
    """Путь из профиля: относительный считается от корня проекта, `~` раскрывается."""
    val = get(dotted, default)
    if not val:
        return None
    path = pathlib.Path(str(val)).expanduser()
    return path if path.is_absolute() else home() / path


# --- секреты -----------------------------------------------------------------

_SECRET_FILES = ("{home}/.env", "{home}/kb/.env", "~/.kb/secrets.env")

# Переменные, которые мастер первого запуска пишет в kb/.env: без загрузки в
# окружение они действовали бы только для секретов, а модельные настройки
# читались бы мимо файла — «настроил в интерфейсе, а CLI не видит».
ENV_EXPORT_KEYS = ("KB_API_BASE", "KB_API_KEY", "KB_EMBED_MODEL", "KB_EMBED",
                   "KB_EMBED_BUILD", "KB_CHAT_MODEL", "KB_ANSWER_MODEL", "KB_CHEAP_MODEL",
                   "KB_PROJECT", "KB_HOME", "KB_DATA", "KB_PROJECT_CONFIG")


def load_env() -> dict:
    """Экспортировать настройки из .env проекта в окружение процесса.

    Приоритет у уже заданных переменных окружения: .env — значения по умолчанию,
    а не перебивка (`set KB_EMBED=local` в консоли должно работать).
    """
    exported: dict = {}
    seen = set()
    for pattern in _SECRET_FILES:
        path = pathlib.Path(pattern.format(home=home())).expanduser()
        if not path.exists() or path in seen:
            continue
        seen.add(path)
        for key, val in _parse_env_file(path).items():
            if key not in ENV_EXPORT_KEYS or not val:
                continue
            if os.environ.get(key):
                continue
            os.environ[key] = val
            exported[key] = val
    return exported



def _parse_env_file(path: pathlib.Path) -> dict:
    out: dict = {}
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        out[key.strip()] = val.strip().strip('"').strip("'")
    return out


def secret(name: str, default: str = "") -> str:
    """Значение секрета: окружение → файлы .env проекта → файл из профиля.

    В профиле хранится только ИМЯ переменной, не значение.
    """
    if not name:
        return default
    if os.environ.get(name):
        return os.environ[name].strip()
    seen = set()
    for pattern in _SECRET_FILES:
        path = pathlib.Path(pattern.format(home=home())).expanduser()
        if not path.exists() or path in seen:
            continue
        seen.add(path)
        val = _parse_env_file(path).get(name)
        if val:
            return val
    explicit = get("provider.api_key_file", "") or source("secrets").get("file", "")
    if explicit:
        val = _parse_env_file(pathlib.Path(explicit).expanduser()).get(name)
        if val:
            return val
    return default


def redact(value: str, keep: int = 4) -> str:
    """Секрет для логов: `abcd…wxyz` вместо полного значения."""
    if not value:
        return ""
    if len(value) <= keep * 2:
        return "***"
    return f"{value[:keep]}…{value[-keep:]}"


def summary() -> dict:
    """Что загружено — для `kb doctor` и диагностики."""
    path = config_path()
    conf = load()
    return {
        "home": str(home()),
        "data": str(data_dir()),
        "config": str(path) if path else None,
        "project_key": (conf.get("project") or {}).get("key") or "",
        "embed_model": (conf.get("embeddings") or {}).get("model"),
        "api_base": (conf.get("provider") or {}).get("api_base"),
    }


# --- подписи проекта для промптов, справки и заголовков ----------------------

def project_key() -> str:
    """Короткая метка проекта («ПроектХ»). Пустая строка, если профиль не задан."""
    return str((load().get("project") or {}).get("key") or "")


def project_name() -> str:
    """Полное название проекта для интерфейса и промптов."""
    conf = load().get("project") or {}
    return str(conf.get("name") or conf.get("key") or "проект")


def project_customer() -> str:
    """Заказчик — как называть его в промптах."""
    return str((load().get("project") or {}).get("customer") or "")


def product() -> str:
    """Внедряемый продукт («1С:ERP» и т. п.)."""
    return str((load().get("project") or {}).get("product") or "учётная система")


def extension_label() -> str:
    """Как называть доработки/расширение в карточках объектов."""
    return str((load().get("1c") or {}).get("extension_label") or "доработка")


def project_intro() -> str:
    """«1С:ERP (ПроектХ, заказчик ООО «Заказчик»)» — подстановка в промпты."""
    conf = load().get("project") or {}
    inner: list[str] = []
    if conf.get("key") or conf.get("name"):
        inner.append(project_name())
    cust = project_customer()
    if cust:
        inner.append(f"заказчик {cust}")
    head = product()
    return f"{head} ({', '.join(inner)})" if inner else head


__all__ = ["home", "data_dir", "config_path", "load", "reload", "get", "source",
           "secret", "redact", "summary", "DEFAULTS", "CONFIG_NAMES"]
