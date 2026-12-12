# -*- coding: utf-8 -*-
"""Ингест данных по доработкам проекта в базу знаний.

Источники (скиллы ntz-project-dorabotki и 1c-config-index-search):
1. `chtz_base.json` (профиль: `1c.chtz_base`) — реестр ЧТЗ: код ЧТЗ, связанные ФР, доработанные объекты
   (`objects`), объекты расширения (`ntz_objects`), ссылка на Confluence.
2. `config_index.json` (профиль: `1c.config_index`) — **готовый кэш** состава метаданных:
   `ntz_from_report` (объекты с нетиповыми реквизитами/ТЧ, `attr_src` → код ЧТЗ).

Отчёт сравнения (ОтчетОСравнении.txt) НЕ парсим: кэш `config_index.json` собран из него
скриптами `build_config_index.py` (+ `extract_chtz_attrs.py` для типов из ЧТЗ). Парсить
отчёт каждый раз — лишняя работа и риск расхождений с кэшем.

Коды строго разделяются: `chtz` — код ЧТЗ (МВА06), `fr_codes` — коды ФР (СКЛ03);
у одного ЧТЗ может быть несколько ФР.

Пишет JSONL в kb/data/raw/project/: chtz_base.jsonl, config_objects.jsonl.
Дальше — `kb.make_episodes` (подхватывает каталог) и `kb.cli build`.
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import re
from pathlib import Path

from . import config, project_config

BASE = config.BASE
OUT = config.RAW_DIR / "project"
CHTZ_BASE = project_config.path_of("1c.chtz_base") or (BASE / "chtz_base.json")
CONFIG_INDEX = (project_config.path_of("1c.config_index")
                or (BASE / "config_index" / "config_index.json"))

CODE_RE = re.compile(r"\b([А-ЯЁ]{2,4})[._\s-]?(\d{1,3})(?:_([А-ЯЁ]{2,4})(\d{1,3}))?\b")

# Страница ЧТЗ в Confluence: «ЧТЗ ААБ02 ПРД27 …». Реестр `chtz_base.json` хранит ссылку
# на вложение, а не на страницу, и у двух записей её нет вовсе — тогда ссылка берётся
# из выгрузки Confluence по коду, иначе карточка отдаёт реестр ТЗ или чужой файл.
_PAGE_CODE_RE = re.compile(r"^ЧТЗ\s+([А-ЯЁ]{2,4})\s?(\d{1,3})(?:\.\d{1,2})?\b")


def confluence_pages_by_code() -> dict[str, str]:
    """Код ЧТЗ → URL его страницы в Confluence (из выгрузки пространств)."""
    out: dict[str, str] = {}
    for path in sorted(config.RAW_DIR.glob("confluence/*.jsonl")):
        with path.open(encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                url = str(row.get("url") or "").strip()
                title = str(row.get("title") or "").strip()
                if not url or not title:
                    continue
                m = _PAGE_CODE_RE.match(title)
                if not m:
                    continue
                code = (m.group(1) + m.group(2)).upper()
                # первая (самая верхняя в выгрузке) страница кода — обычно действующая
                out.setdefault(code, url)
    return out

# Типы объектов метаданных 1С: строка списка объектов обязана с них начинаться.
# Всё остальное — обломки нарезки таблиц ЧТЗ («Справочник «Контрагенты) | 2 | Поиск…»,
# «Отчет должен содержать…»), они портили текст фрагмента и вектор.
_OBJ_TYPES = ("Документ", "Справочник", "Перечисление", "Отчет", "Отчёт", "Обработка",
              "Форма", "Регистр", "План", "Бизнес-процесс", "БизнесПроцесс", "Задача",
              "Константа", "Критерий", "Журнал", "Внешний отчет", "Внешняя обработка",
              "Печатная форма", "РМ", "Рабочее место")
_OBJ_TYPE_RE = re.compile(r"^(%s)\b" % "|".join(map(re.escape, _OBJ_TYPES)), re.IGNORECASE)


def clean_objects(raw_list) -> list[str]:
    """Список доработанных объектов: без переносов, обломков таблиц и повторов.

    Один «объект» в реестре ЧТЗ регулярно содержит склейку из нескольких строк
    («Документ «Заказ давальца\\nДокумент «Заказ на перемещение»») — перенос внутри
    значения попадал в текст фрагмента и рвал его посреди названия.
    """
    out: list[str] = []
    seen: set[str] = set()
    for x in raw_list or []:
        for part in re.split(r"[\n\r]+", str(x)):
            s = re.sub(r"\s+", " ", part).strip(" .;,")
            if not s:
                continue
            s = s.split(" | ")[0].strip()      # хвост строки таблицы после обломка
            m = _OBJ_TYPE_RE.match(s)
            if not m:                          # строка без типа объекта — не объект
                continue
            s = m.group(1).capitalize() + s[m.end():]
            if s.count("«") > s.count("»"):     # незакрытая кавычка от обрыва строки
                s += "»"
            key = s.lower().replace("ё", "е")
            if key in seen:                    # «Справочник «Склады»» и «справочник «Склады»»
                continue
            seen.add(key)
            out.append(s)
    # Обрезанное имя от нарезки таблицы: «Справочник «лассы прочности (префикс)»» при
    # наличии «Справочник «Классы прочности (префикс)»». Улика — имя начинается со строчной
    # буквы и целиком входит в хвост другого имени того же типа.
    tails = [o for o in out]
    result = []
    for o in out:
        m = re.match(r"^(\w+)\s+«(.+)$", o)
        truncated = False
        if m and m.group(2)[:1].islower():
            for other in tails:
                if other is o or not other.startswith(m.group(1)):
                    continue
                if other.endswith("«" + m.group(2)):
                    truncated = True
                    break
        if not truncated:
            result.append(o)
    return result


def _names(value) -> str:
    """Аналитик/тестировщик из реестра — список, а не строковое представление списка."""
    if isinstance(value, (list, tuple)):
        items = [str(v).strip() for v in value if str(v).strip()]
    else:
        items = [str(value).strip()] if str(value or "").strip() else []
    return ", ".join(items)


# Код с необязательным разделителем (`ЧТЗ_КАВ_06_РЕГ30`, `ААБ04.1`) и версией.
_FILE_CODE_RE = re.compile(r"(?<![А-ЯЁA-Za-z0-9])([А-ЯЁ]{2,4})[._]?(\d{1,3})(?:\.(\d{1,2}))?(?!\d)")
_VERSION_RE = re.compile(r"^v?\d+([._]\d+)*$", re.IGNORECASE)
_FULL_CODE_RE = re.compile(r"^[А-ЯЁ]{2,4}\d{1,3}(\.\d{1,2})?$")
_FILE_TAIL_RE = re.compile(r"\bЧТЗ_[^\s]*$")          # «… ПРД179 ЧТЗ_КИВ11_ПРД179_РМ_…_v5.1»


def codes_in_filename(name: str) -> list[str]:
    """Коды из имени файла ЧТЗ: `ЧТЗ_ААБ08_СКЛ02_…docx` → ['ААБ08', 'СКЛ02'].

    `CODE_RE` требует границы слова и на именах с подчёркиваниями не срабатывает;
    а реестр ЧТЗ теряет или обрезает код чаще, чем файл — файл и есть запасной источник.
    `ЧТЗ_КАВ_06_РЕГ30` (разделитель подчёркиванием) даёт `КАВ06`, а не `КАВ`.
    """
    out: list[str] = []
    for m in _FILE_CODE_RE.finditer(name or ""):
        code = (m.group(1) + m.group(2) + ("." + m.group(3) if m.group(3) else "")).upper()
        if code not in out and code != "ЧТЗ":
            out.append(code)
    return out


def _clean_topic(topic: str, chtz: str = "") -> str:
    """Убрать из темы хвост-имя файла и обрубок кода в начале.

    «КАВ Отчет по балансу металла» при коде КАВ06: реестр потерял цифры кода,
    и обрубок попал в описание.
    """
    t = re.sub(r"\s+", " ", topic or "").strip()
    t = _FILE_TAIL_RE.sub("", t).strip(" -–.,")
    t = re.sub(r"\s{2,}", " ", t)
    if chtz and _FULL_CODE_RE.match(chtz):
        letters = re.match(r"^[А-ЯЁ]{2,4}", chtz).group(0)
        m = re.match(rf"^{letters}\s+", t)
        if m:                                   # «КАВ Отчет…» → «Отчет…»
            t = t[m.end():]
    return t


def _full_code(value: str, *hints: str) -> str:
    """Полный код ЧТЗ: реестр иногда хранит обрубок («КАВ» вместо «КАВ06») или пусто.

    Приоритет — имя файла: `ЧТЗ_ААБ02_ПРД27_…docx` начинается с кода ЧТЗ, а тема
    начинается с кода ФР («ПРД27 Доработка формы…»), и по теме ЧТЗ получил бы чужой код.
    """
    v = (value or "").strip().upper()
    if _FULL_CODE_RE.match(v):
        return v
    for hint in (*hints, value):
        for code in codes_in_filename(hint or ""):
            if _FULL_CODE_RE.match(code):
                return code
    return v


def _title(chtz: str, topic: str, file: str, frs: list[str]) -> str:
    """Читаемое имя документа вместо склейки кодов «ЧТЗ ААБ04 ААБ04 ПРД29 ПРД30».

    Тема из реестра у части ЧТЗ состоит из одних кодов — тогда описание берётся из
    имени файла (`ЧТЗ_ВАС04_ПРВ28_Описание_показателей_продукции….docx`). Если и файл
    ничего читаемого не даёт (обрывки версий, незакрытые кавычки), в заголовок идут
    коды ФР — это честно, а не «Доработать документы «Коммерческое v11 с раскраской ТА».
    """
    topic = _clean_topic(topic)
    if re.search(r"[а-яё]{3,}", topic):          # тема содержательная — берём как есть
        head = f"ЧТЗ {chtz} " if chtz else ""
        return (head + topic) if not topic.upper().startswith(chtz or "\0") \
            else f"ЧТЗ {topic}"

    stem = re.sub(r"\.(docx?|pdf|txt)$", "", file or "", flags=re.IGNORECASE)
    words = [w for w in re.split(r"[_\s]+", stem) if w]
    keep = [w for w in words
            if not _FILE_CODE_RE.fullmatch(w.upper()) and not _VERSION_RE.match(w)
            and w.upper() != "ЧТЗ"]
    desc = " ".join(keep).strip(" -–.,")
    # обрывки версий и служебные хвосты сборки ЧТЗ — не описание
    desc = re.sub(r"\b(с раскраской|раскраск\w*)\b.*$", "", desc, flags=re.IGNORECASE).strip(" -–.,")
    usable = bool(re.search(r"[а-яё]{4,}", desc)) and desc.count("«") <= desc.count("»")
    base = desc if usable else ", ".join(frs)
    if not base:
        base = topic
    return f"ЧТЗ {chtz} — {base}" if chtz else base


def codes_from(text: str) -> list[str]:
    out: list[str] = []
    for m in CODE_RE.finditer(text or ""):
        for cand in (m.group(1) + m.group(2), (m.group(3) + m.group(4)) if m.group(3) else None):
            if cand and cand not in out:
                out.append(cand)
    return out


def load_chtz_base() -> tuple[list[dict], dict[str, list[str]]]:
    raw = json.loads(CHTZ_BASE.read_text(encoding="utf-8-sig"))
    items = list(raw.values()) if isinstance(raw, dict) else list(raw)
    chtz_to_fr: dict[str, list[str]] = {}
    for it in items:
        chtz = (it.get("chtz") or "").strip().upper()
        frs = it.get("fr_codes") or []
        if isinstance(frs, str):
            frs = [frs]
        frs = [str(x).strip().upper() for x in frs if str(x).strip()]
        if chtz and frs:
            chtz_to_fr.setdefault(chtz, [])
            for fr in frs:
                if fr not in chtz_to_fr[chtz]:
                    chtz_to_fr[chtz].append(fr)
    return items, chtz_to_fr


def ingest_chtz_base(items: list[dict], pages: dict[str, str] | None = None) -> int:
    n = 0
    # Один и тот же ЧТЗ встречается в реестре дважды: с полной темой и обрывком
    # («Разработать справочник плавок» без кода). doc_id совпадал, и в базе лежали
    # две записи на одну доработку — в дереве это два документа с одним именем.
    best: dict[str, dict] = {}
    order: list[str] = []
    for it in items:
        topic = _clean_topic(it.get("topic") or "")
        if not topic:
            continue
        # Код ЧТЗ бывает потерян или обрезан в реестре («КАВ» вместо «КАВ06»), но он есть
        # в имени файла (`ЧТЗ_ААБ08_СКЛ02_…docx`) — оно идёт первым подсказкой: тема
        # начинается с кода ФР («ПРД27 Доработка формы…»), и по ней ЧТЗ получил бы чужой код.
        chtz = _full_code(it.get("chtz") or "", it.get("file") or "", topic)
        frs = _fr_list(it)
        # Ключ — ДОКУМЕНТ, а не только код ЧТЗ: на один код бывает несколько ЧТЗ
        # (КИВ10 — ПРД179 и ПРД71/ПРД77), и «одна карточка на код» выбрасывала
        # второй документ целиком — `health` справедливо писал «документы без своей
        # карточки». Записи без ФР — это версии/обрывки того же документа, они
        # приклеиваются к самой полной карточке своего кода ниже.
        key = f"{chtz}|{','.join(frs)}" if (chtz and frs) else (chtz or topic[:40])
        rec = _chtz_record(it, chtz, topic, pages)
        prev = best.get(key)
        # из двух записей одной доработки берём более полную
        if prev is None or len(rec["text"]) > len(prev["text"]):
            best[key] = rec
        if key not in order:
            order.append(key)
    # Приклеить записи без ФР (ключ = голый код) к самой полной карточке этого кода,
    # если она есть: иначе одна доработка даёт две карточки с почти одним текстом.
    for key in [k for k in order if "|" not in k]:
        sibs = [k for k in order if k.startswith(key + "|")]
        if not sibs:
            continue
        longest = max(sibs, key=lambda k: len(best[k]["text"]))
        if len(best[key]["text"]) > len(best[longest]["text"]):
            best[longest] = best[key]
        best.pop(key, None)
        order.remove(key)
    lines = []
    for key in order:
        lines.append(json.dumps(best[key], ensure_ascii=False))
        n += 1
    config.write_if_changed(OUT / "chtz_base.jsonl", "".join(x + "\n" for x in lines))
    return n


def _fr_list(it: dict) -> list[str]:
    """Коды ФР записи реестра нормализованными: строка или список → список."""
    frs = it.get("fr_codes") or []
    if isinstance(frs, str):
        frs = [frs]
    return [str(x).strip().upper() for x in frs if str(x).strip()]


def _chtz_record(it: dict, chtz: str, topic: str,
                 pages: dict[str, str] | None = None) -> dict:
    objs = clean_objects(it.get("objects"))
    ntz = clean_objects(it.get("ntz_objects"))
    frs = _fr_list(it)
    title = _title(chtz, topic, it.get("file") or "", frs)
    # Ссылка: сначала реестр ЧТЗ (ссылка на вложение нужного документа), затем страница
    # ЧТЗ в Confluence по коду. Без второго шага две записи без `confluence_url`
    # отдавали «Реестр ТЗ» или чужое видео вместо своего документа.
    url = (it.get("confluence_url") or "").strip() or (pages or {}).get(chtz, "")
    # Текст фрагмента — по строке на смысловой блок. Раньше всё склеивалось
    # в один абзац через пробел, и карточка показывала «одну строку» на 1,5 тыс.
    # знаков: список объектов нечитаем, а переносы внутри названий терялись.
    parts = [f"ЧТЗ {chtz} — {topic}." if chtz else f"{topic}."]
    if objs:
        parts.append("Доработанные объекты:\n" +
                     "\n".join(f"· {o}" for o in objs))
    if ntz:
        parts.append(f"Объекты расширения {project_config.extension_label()}:\n" +
                     "\n".join(f"· {o}" for o in ntz))
    if frs:
        parts.append("Связанные ФР: " + ", ".join(frs) + ".")
    who = _names(it.get("author"))
    if who:
        parts.append(f"Аналитик: {who}.")
    return {
        # doc_id уникален по ДОКУМЕНТУ (код + ФР), а не по коду ЧТЗ: на КИВ10 два
        # ЧТЗ (ПРД179 и ПРД71/ПРД77), и общий doc_id заставлял их вытеснять друг
        # друга. `fr_card`/`health` ищут карточки по полю chtz, а не по doc_id,
        # поэтому суффикс им не мешает.
        "doc_id": (f"chtz_base:{chtz}:{','.join(frs)}" if (chtz and frs)
                   else f"chtz_base:{chtz or topic[:40]}"),
        "doc_title": title[:150],
        "subject": topic[:200],
        "text": "\n\n".join(parts),
        "origin": "База ЧТЗ (доработки)",
        "source": "project",
        "chtz": chtz or None,
        "codes": ([chtz] if chtz else []) + frs,
        "fr_codes": frs,
        "objects": objs,
        "ntz_objects": ntz,
        "file": it.get("file"),
        "url": url or None,
    }


def ingest_config_index(chtz_to_fr: dict[str, list[str]],
                        pages: dict[str, str] | None = None,
                        pf_by_doc: dict[str, list[str]] | None = None,
                        texts: list[tuple[str, str]] | None = None) -> int:
    """Объекты из кэша метаданных: реквизиты/ТЧ, макеты печатных форм, формы, команды."""
    if not CONFIG_INDEX.exists():
        return 0
    data = json.loads(CONFIG_INDEX.read_text(encoding="utf-8"))
    ntz = data.get("ntz_from_report") or {}
    pages = pages or {}
    pf_by_doc = pf_by_doc or {}
    texts = texts or []
    n = 0
    n_mention = 0
    with contextlib.nullcontext(io.StringIO()) as f:
        for category, objs in ntz.items():
            for name, v in objs.items():
                if not isinstance(v, dict):
                    continue
                attrs = [str(x) for x in (v.get("attrs") or [])]
                types = v.get("attr_types") or {}
                src = v.get("attr_src") or {}
                tabular = v.get("tabular") or {}
                # `others` — макеты и команды, `forms` — формы. Без них из корпуса
                # выпадали ПЕЧАТНЫЕ ФОРМЫ: у документа «Коммерческое предложение
                # клиенту» макет ПФ лежит именно в `others`, а реквизиты есть, поэтому
                # объект попадал в базу, но без единого упоминания печатной формы.
                # Объекты, у которых нет реквизитов, но есть макет/форма (например
                # Обработки.ПечатьМ11), раньше отбрасывались целиком.
                others = [str(x) for x in (v.get("others") or [])]
                forms = [str(x) for x in (v.get("forms") or [])]
                if not (attrs or tabular or others or forms or v.get("tz_marks")):
                    continue
                attr_codes = sorted({str(c).upper() for c in src.values() if c})
                # Метки «#ТЗ_…» в коде отчёта сравнения прямо называют, какими ЧТЗ
                # внесена доработка (см. scripts/bind_chtz_from_report.py). Берём их
                # ОБЪЕДИНЕНИЕМ с `attr_src`: attr_src даёт 52% реквизитов, а метки
                # ловят то, чего в нём нет (у «Коммерческое предложение клиенту»
                # attr_src знает ААБ04/ВАС26, метки добавляют ААБ03). Без этого
                # у объекта с шестью доработками строка «Источник:» выходила пустой.
                mark_codes = sorted({str(c).upper()
                                     for c in (v.get("tz_marks") or []) if c})
                src_codes = sorted(set(attr_codes) | set(mark_codes))
                mentioned = False
                if not src_codes:
                    # Резервный канал: объект доработан ТОЛЬКО макетом/формой — ни
                    # `attr_src` (он собирается по реквизитам), ни метки в отчёте
                    # сравнения не срабатывают, и карточка выходила без кода ЧТЗ и без
                    # ссылки на страницу (фрагмент «Документы.ОтборРазмещениеТоваров»,
                    # id 44016). Текст ЧТЗ такие макеты называет прямо
                    # («Документ.ОтборРазмещениеТоваров.Макеты.ПФ_MXL_…», ЧТЗ ШЛГ01),
                    # поэтому код берётся по упоминанию. Привязка помечается в тексте
                    # карточки: это догадка по совпадению имени, а не объявленный код.
                    src_codes = codes_by_terms(texts, terms_of(name, v))
                    mentioned = bool(src_codes)
                    if mentioned:
                        n_mention += 1
                fr_codes = sorted({fr for c in src_codes for fr in chtz_to_fr.get(c, [])})
                parts = [f"Объект {category}.{name} — доработан в проекте "
                         f"{project_config.project_name()}."]
                if attrs:
                    named = []
                    for a in attrs:
                        t = types.get(a)
                        s = src.get(a)
                        named.append(a + (f" [{t}]" if t else "") + (f" (ЧТЗ {s})" if s else ""))
                    parts.append("Нетиповые реквизиты:\n"
                                 + "\n".join(f"· {a}" for a in named))
                if isinstance(tabular, dict) and tabular:
                    # Реквизиты ТЧ раньше схлопывались в голый список имён ТЧ
                    # («Изменённые табличные части: ВыходныеИзделия, ПобочныеИзделия»),
                    # и 129 доработанных реквизитов по 17 объектам в карточку не попадали.
                    tab_block = []
                    for ts_name, fields in tabular.items():
                        flag = (v.get("ts_flags") or {}).get(ts_name)
                        head = f"· {ts_name}" + (" (доработана)" if flag == "dorabot" else "")
                        if not fields:
                            tab_block.append(head)
                            continue
                        # вложенность — символом «–», а не отступом: textutil.normalize()
                        # схлопывает 2+ пробела в один, и отступ в карточке исчезал
                        sub = "\n".join(f"   – {f}" for f in fields)
                        tab_block.append(head + ":\n" + sub)
                    parts.append("Изменённые табличные части:\n" + "\n".join(tab_block))
                layouts = _layouts(others)
                pf_here = pf_by_doc.get(_doc_key(name), [])
                if layouts or pf_here:
                    block = []
                    if pf_here:
                        block += [f"· «{x}»" for x in pf_here]
                    block += [f"· {x}" for x in layouts]
                    parts.append("Печатные формы и макеты:\n" + "\n".join(block))
                if forms:
                    parts.append("Формы и команды:\n"
                                 + "\n".join(f"· {x}" for x in _plain(forms)))
                if src_codes:
                    parts.append("Источник: ЧТЗ " + ", ".join(src_codes)
                                 + (f" (ФР {', '.join(fr_codes)})" if fr_codes else "")
                                 + (" (привязка по упоминанию в тексте ЧТЗ)"
                                    if mentioned else "") + ".")
                rec = {
                    "doc_id": f"config:{category}.{name}",
                    "doc_title": f"{category}.{name} (доработка)"[:150],
                    "text": "\n\n".join(parts),
                    "origin": "Кэш метаданных (доработки)",
                    "source": "project",
                    "object": f"{category}.{name}",
                    "chtz": src_codes[0] if src_codes else None,
                    "codes": src_codes + fr_codes,
                    "fr_codes": fr_codes,
                    # макеты/формы — отдельным полем: по ним ищут «печатная форма»
                    "layouts": layouts,
                    "print_forms": pf_here,
                    "forms": _plain(forms),
                    # ссылка на ЧТЗ, которым доработка обоснована: без неё карточка
                    # объекта отдавала случайное вложение по совпадению кода в имени файла
                    "url": pages.get(src_codes[0]) if src_codes else None,
                }
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                n += 1
    config.write_if_changed(OUT / "config_objects.jsonl", f.getvalue())
    if n_mention:
        print(f"[привязка по упоминанию] карточек без объявленного кода ЧТЗ, "
              f"код найден в тексте ЧТЗ: {n_mention}")
    return n


def _plain(items: list[str]) -> list[str]:
    """`Команда.ОткрытьФормуСписка` → «Команда «ОткрытьФормуСписка»»."""
    out = []
    for raw in items:
        kind, _, name = raw.partition(".")
        if name:
            out.append(f"{kind.capitalize()} «{name}»")
        elif raw:
            out.append(raw)
    return out


def _layouts(others: list[str]) -> list[str]:
    """Макеты из `others` — человекочитаемо, с признаком печатной формы.

    Имена макетов проекта: `ПФ_…` / `Префикс_ПФ_…` — печатная форма, `…СхемаКомпоновкиДанных`
    — макет отчёта. Имя макета не всегда говорит, ПФ это или нет
    (`Префикс_СпецификацияИДополнительноеСоглашениеКДоговору`), поэтому настоящий признак
    берётся из текстов ЧТЗ — см. `print_forms_by_document()`.
    """
    out = []
    for raw in others:
        kind, _, name = raw.partition(".")
        if kind != "Макет" or not name:
            if raw:
                out.append(raw)
            continue
        low = name.lower()
        if "_пф_" in low or low.startswith("пф_"):
            label = "печатная форма"
        elif "схемакомпоновкиданных" in low or low == "макетотчета":
            label = "макет отчёта"
        else:
            label = "макет"
        out.append(f"{label} — макет «{name}»")
    return out


# «макет «Спецификация к Договору (префикс)» документа «Коммерческое предложение»» — так
# печатная форма описана в тексте ЧТЗ. В отчёте сравнения макет есть, а связи с
# документом-источником нет, поэтому пара берётся из текста.
_PF_DOC_RE = re.compile(
    r"(?i)(?:макет|печатн[а-яё]*\s+форм[а-яё]*)\s*[«\"]([^»\"]{4,90})[»\"]"
    r"[^.\n]{0,90}?документ[а-яё]*\s*[«\"]([^»\"]{3,70})[»\"]")


def _key(name: str) -> str:
    return re.sub(r"[^а-яёa-z0-9]", "", (name or "").lower().replace("ё", "е"))


# Служебные слова в названии документа: «Реализация товаров и услуг» в ЧТЗ и
# `РеализацияТоваровУслуг` в метаданных — один документ, а посимвольный ключ их
# разводил («…товаровуслуг» ≠ «…товаровиуслуг»), и печатная форма не привязывалась.
_DOC_STOP = {"и", "в", "во", "на", "для", "по", "с", "со", "к", "о", "об", "из",
             "от", "до", "при", "под", "над", "за", "у"}


def _doc_key(name: str) -> str:
    """Ключ имени документа без служебных слов — только для сопоставления ПФ.

    Ключи самих форм (`_key`) не трогаем: там регистр и пробелы значимы для вывода.
    """
    s = re.sub(r"[^а-яёa-z0-9\s]", " ", (name or "").lower().replace("ё", "е"))
    return "".join(t for t in s.split() if t and t not in _DOC_STOP)


def print_forms_by_document(items: list[dict],
                            known: set[str] | None = None) -> dict[str, list[str]]:
    """Документ-источник печати (нормализованное имя) → его печатные формы.

    Источник — тексты ЧТЗ (`txt_path`): «макет «Спецификация к Договору (префикс)»
    документа «Коммерческое предложение»». Именно там указано, из КАКОГО документа
    печатается форма — в отчёте сравнения макет есть, а связи с документом нет.
    Привязка по коду ЧТЗ для этого не годится: один ЧТЗ описывает десятки объектов,
    и справочники получали чужие печатные формы.

    `known` — нормализованные имена объектов корпуса: имя документа в ЧТЗ бывает
    сокращённым («Коммерческое предложение» вместо «… клиенту»), поэтому ключ
    доводится до объекта, только если такое имя — единственное начало.
    """
    out: dict[str, dict[str, str]] = {}
    for it in items:
        path = it.get("txt_path") or ""
        if not path or not Path(path).exists():
            continue
        try:
            body = Path(path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for form, doc in _PF_DOC_RE.findall(body):
            form, doc = form.strip(), doc.strip()
            if len(form) < 5 or not doc:
                continue
            forms = out.setdefault(_doc_key(doc), {})
            k = _key(form)
            # «Спецификация к договору (префикс)» и «… к Договору (префикс)» — одна форма;
            # оставляем вариант с заглавной в названии (он из подписи, не из текста)
            if k not in forms or form[:1].isupper():
                forms[k] = form
    result = {doc: sorted(v.values()) for doc, v in out.items()}
    if known:
        for key, forms in list(result.items()):
            if key in known:
                continue
            # сокращённое имя: «коммерческоепредложение» → «коммерческоепредложениеклиенту»,
            # но только при единственном кандидате — иначе привязка станет гаданием
            cands = [n for n in known if n.startswith(key)]
            if len(cands) == 1:
                result.setdefault(cands[0], []).extend(forms)
    return {doc: _dedupe_forms(forms) for doc, forms in result.items()}


def _dedupe_forms(forms: list[str]) -> list[str]:
    """Схлопнуть формы, различающиеся регистром или обрезкой имени.

    В ЧТЗ одна и та же форма подписана по-разному: «…к Договору (префикс)» и
    «…к договору (префикс)», «Спецификация» и «Спецификация к Договору (префикс)».
    Оставляем самое полное написание; короткое выкидываем, только если оно целиком
    входит в более длинное (иначе это другая форма).
    """
    uniq: dict[str, str] = {}
    for f in forms:
        k = _key(f)
        prev = uniq.get(k)
        if prev is None or (f[:1].isupper() and not prev[:1].isupper()) or len(f) > len(prev):
            uniq[k] = f
    names = list(uniq.values())
    keep = []
    for f in names:
        kf = _key(f)
        if any(kf != _key(o) and kf in _key(o) for o in names):
            continue
        keep.append(f)
    return sorted(keep)


def _config_object_keys() -> set[str]:
    """Имена объектов из кэша метаданных — цели для привязки ПФ (ключ `_doc_key`)."""
    if not CONFIG_INDEX.exists():
        return set()
    try:
        data = json.loads(CONFIG_INDEX.read_text(encoding="utf-8"))
    except ValueError:
        return set()
    out: set[str] = set()
    for objs in (data.get("ntz_from_report") or {}).values():
        for name in (objs or {}):
            out.add(_doc_key(name))
    return out


_TERM_MIN = 10   # короче («Форма», «Отчет», «Номенклатура-обрубок») — уже догадка на общих словах


def chtz_texts(items: list[dict]) -> list[tuple[str, str]]:
    """(код ЧТЗ, текст выгрузки docx) — источник резервной привязки, как у печатных форм.

    Читаем только `txt_path` реестра: тот же материал, что у `print_forms_by_document`,
    поэтому привязка не зависит от состояния индекса и воспроизводима в ночном прогоне.
    """
    out: list[tuple[str, str]] = []
    for it in items:
        code = (it.get("chtz") or "").strip().upper()   # без кода привязка бессмысленна
        path = it.get("txt_path") or ""
        if not code or not path or not Path(path).exists():
            continue
        try:
            out.append((code, Path(path).read_text(encoding="utf-8", errors="replace")))
        except OSError:
            continue
    return out


def terms_of(name: str, v: dict) -> list[str]:
    """Термины объекта для привязки по упоминанию: кодовое имя, имена макетов и форм.

    Регистр значим: тексты ЧТЗ пишут метаданные кодовыми именами
    (`Документ.ОтборРазмещениеТоваров.Макеты.ПФ_MXL_…`), и приведение к нижнему
    регистру добавило бы совпадений на обычных словах. Без категории и типа
    (`Документы.`/`Макет.`) — в тексте ЧТЗ они стоят в другой форме.
    """
    out: list[str] = []
    code_name = (name or "").split(".")[-1]
    if len(code_name) >= _TERM_MIN:
        out.append(code_name)
    for raw in list(v.get("others") or []) + list(v.get("forms") or []):
        _, _, tail = str(raw).partition(".")
        tail = tail.strip()
        if len(tail) >= _TERM_MIN and tail not in out:
            out.append(tail)
    return out


def codes_by_terms(texts: list[tuple[str, str]], terms: list[str]) -> list[str]:
    """Коды ЧТЗ, в текстах которых встречается хотя бы один термин объекта.

    Один объект законно упомянут в нескольких ЧТЗ — берём все коды: карточка
    показывает объединение, а `chtz` остаётся первым по алфавиту (как и для
    объявленных кодов), чтобы не выдумывать приоритет.

    Совпадение проверяется по границам имени: иначе `ВозвратТоваровОтКлиента`
    находится внутри чужого `ЗаявкаНаВозвратТоваровОтКлиента` и карточка получает
    код ЧТЗ, к доработке не относящийся.
    """
    codes: set[str] = set()
    for term in terms:
        rx = re.compile(r"(?<![0-9A-Za-zА-Яа-яЁё_])"
                        + re.escape(term) + r"(?![0-9A-Za-zА-Яа-яЁё_])")
        for code, body in texts:
            if rx.search(body):
                codes.add(code)
    return sorted(codes)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="ingest_project_dor")
    ap.parse_args(argv)
    OUT.mkdir(parents=True, exist_ok=True)
    items, chtz_to_fr = load_chtz_base()
    pages = confluence_pages_by_code()
    texts = chtz_texts(items)
    pf_by_doc = print_forms_by_document(items, _config_object_keys())
    a = ingest_chtz_base(items, pages)
    b = ingest_config_index(chtz_to_fr, pages, pf_by_doc, texts)
    print(f"chtz_base: {a} записей; объекты из кэша метаданных: {b}; "
          f"страниц ЧТЗ в Confluence: {len(pages)}; "
          f"текстов ЧТЗ для привязки по упоминанию: {len(texts)}; "
          f"документов с печатными формами: {len(pf_by_doc)} -> {OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
