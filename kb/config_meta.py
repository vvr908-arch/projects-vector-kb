# -*- coding: utf-8 -*-
"""Состав метаданных конфигурации для TUI: реквизиты, ТЧ, измерения, ресурсы, значения.

Источник — готовый кэш `config_index/config_index.json` (путь в профиле: `1c.config_index`), собранный
`scripts/build_config_index.py` из XML-выгрузки типовой ERP 2.5, отчёта сравнения
конфигураций (`ОтчетОСравнении.txt`) и типов реквизитов из ЧТЗ:
  • `erp_typical`     — 8040 типовых объектов с типами реквизитов;
  • `ntz_from_report` — объекты доработок: состав + `attr_flags` (что добавлено,
                        что доработано), `attr_src` (какое ЧТЗ добавило), `attr_types`
                        (тип из таблицы ЧТЗ).

Индекс 9.5 МБ читается ~0.4 с, поэтому грузится лениво и один раз на процесс
(через `code_objects.config_index()` — общий кэш с командой `/obj`).
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from . import code_objects, project_config

# значения перечислений в кэш индекса не попадают — берём их из XML-выгрузки ERP
# (путь задаётся профилем проекта: 1c.erp_xml)
ERP_XML = project_config.path_of("1c.erp_xml") or (project_config.home() / "_no_1c_export")
ERP_ENUMS = ERP_XML / "Enums"

# категория индекса → папка XML-выгрузки: оттуда берём стандартные реквизиты
ERP_STD_DIRS = {
    "Справочники": "Catalogs",
    "Документы": "Documents",
    "РегистрыСведений": "InformationRegisters",
    "РегистрыНакопления": "AccumulationRegisters",
    "РегистрыБухгалтерии": "AccountingRegisters",
    "РегистрыРасчета": "CalculationRegisters",
    "Перечисления": "Enums",
    "Константы": "Constants",
    "ПланыВидовХарактеристик": "ChartsOfCharacteristicTypes",
    "Обработки": "DataProcessors",
    "Отчеты": "Reports",
}

# префикс типа ссылки для стандартного реквизита «Ссылка»
REF_TYPE = {
    "Справочники": "СправочникСсылка",
    "Документы": "ДокументСсылка",
    "ПланыВидовХарактеристик": "ПланВидовХарактеристикСсылка",
    "Обработки": "ОбработкаСсылка",
    "Отчеты": "ОтчетСсылка",
}

# английские имена стандартных реквизитов в XML → русские (как в конфигураторе)
STD_LABELS = {
    "Number": "Номер",
    "Code": "Код",
    "Date": "Дата",
    "Description": "Наименование",
    "Ref": "Ссылка",
    "DeletionMark": "Пометка удаления",
    "IsFolder": "Это группа",
    "Parent": "Родитель",
    "Owner": "Владелец",
    "Posted": "Проведён",
    "Period": "Период",
    "Recorder": "Регистратор",
    "Active": "Активность",
    "LineNumber": "Номер строки",
    "RecordType": "Вид движения",
    "Version": "Версия данных",
}

# в конфигураторе порядок привычный: сначала номер/код, дата, наименование, потом служебные
STD_SORT = ["Код", "Номер", "Дата", "Наименование", "Период", "Регистратор", "ВидДвижения",
            "Активность", "НомерСтроки", "Ссылка", "Родитель", "Владелец", "Порядок",
            "Проведен", "ПометкаУдаления", "ЭтоГруппа"]
STD_ORDER = ["Number", "Code", "Date", "Description", "Ref", "Parent", "Owner",
             "Period", "Recorder", "RecordType", "Active", "LineNumber", "Posted",
             "DeletionMark", "IsFolder", "Version"]

# тип стандартного реквизита при разборе XML-выгрузки (там английские имена)
STD_TYPE_XML = {"DeletionMark": "Булево", "IsFolder": "Булево", "Posted": "Булево",
                "Active": "Булево", "Date": "Дата", "Period": "Дата",
                "Ref": "Ссылка", "Parent": "Ссылка", "Owner": "Ссылка",
                "Recorder": "ДокументСсылка", "LineNumber": "Число(9,0)",
                "RecordType": "Приход / Расход", "Version": "Строка"}

_CODE_SERIES = {"WholeCatalog": "серия кодов: в пределах справочника",
                "WithinSubordination": "серия кодов: в пределах подчинения",
                "WithinOwnerSubordination": "серия кодов: в пределах владельца"}
_NUMBER_PERIOD = {"Year": "период: год", "Quarter": "период: квартал",
                  "Month": "период: месяц", "Day": "период: день"}

CATEGORIES = ["Справочники", "Документы", "РегистрыСведений", "РегистрыНакопления",
              "РегистрыБухгалтерии", "РегистрыРасчета", "Перечисления", "Константы",
              "ПланыВидовХарактеристик", "Обработки", "Отчеты"]

CAT_LABELS = {
    "Справочники": "справочник",
    "Документы": "документ",
    "РегистрыСведений": "регистр сведений",
    "РегистрыНакопления": "регистр накопления",
    "РегистрыБухгалтерии": "регистр бухгалтерии",
    "РегистрыРасчета": "регистр расчёта",
    "Перечисления": "перечисление",
    "Константы": "константа",
    "ПланыВидовХарактеристик": "план видов характеристик",
    "Обработки": "обработка",
    "Отчеты": "отчёт",
    "ОпределяемыеТипы": "определяемый тип",
}

# как пользователь может назвать категорию в запросе: «Документ.РеализацияТоваровУслуг»
_CAT_ALIASES = {
    "справочник": "Справочники", "справочники": "Справочники", "catalog": "Справочники",
    "документ": "Документы", "документы": "Документы", "document": "Документы",
    "регистрсведений": "РегистрыСведений", "рс": "РегистрыСведений",
    "регистрнакопления": "РегистрыНакопления", "рн": "РегистрыНакопления",
    "регистрбухгалтерии": "РегистрыБухгалтерии", "рб": "РегистрыБухгалтерии",
    "регистррасчета": "РегистрыРасчета", "рр": "РегистрыРасчета",
    "перечисление": "Перечисления", "перечисления": "Перечисления",
    "константа": "Константы", "константы": "Константы",
    "планвидовхарактеристик": "ПланыВидовХарактеристик", "пвх": "ПланыВидовХарактеристик",
    "определяемыйтип": "ОпределяемыеТипы", "определяемый": "ОпределяемыеТипы",
    "definedtype": "ОпределяемыеТипы",
    "обработка": "Обработки", "обработки": "Обработки",
    "отчет": "Отчеты", "отчёт": "Отчеты", "отчеты": "Отчеты",
}

ORIGIN_LABELS = {"ntz": "нетиповой", "dorabot": "доработан типовой"}


def _norm(value: str) -> str:
    return "".join(ch for ch in (value or "").lower().replace("ё", "е")
                   if ch.isalnum())


def split_category(query: str) -> tuple[str | None, str]:
    """`Документ.РеализацияТоваровУслуг` → («Документы», «РеализацияТоваровУслуг»)."""
    q = (query or "").strip()
    for sep in (".", " ", "/", ":"):
        if sep in q:
            head, _, tail = q.partition(sep)
            cat = _CAT_ALIASES.get(_norm(head))
            if cat and tail.strip():
                return cat, tail.strip()
            break
    return None, q


def index() -> dict:
    """Кэш состава метаданных (общий с `/obj`, грузится один раз)."""
    return code_objects.config_index()


def _entries(cat: str | None = None):
    """Все объекты индекс-кэша: (src, категория, имя, запись)."""
    idx = index()
    for src in ("erp_typical", "ntz_from_report"):
        for c, objs in (idx.get(src) or {}).items():
            if cat and c != cat:
                continue
            for name, obj in objs.items():
                if isinstance(obj, dict):
                    yield src, c, name, obj


def resolve(query: str, cat: str | None = None, limit: int = 15) -> list[dict]:
    """Найти объекты по имени: точные совпадения, затем вхождения подстроки.

    Один объект может быть и в ERP-выгрузке, и в отчёте сравнения — склеиваем в одну
    запись (src = «ERP+доработки»): иначе пользователь видит два «одинаковых» объекта.
    """
    cat_q, name_q = split_category(query)
    cat = cat or cat_q
    low = (name_q or "").strip().lower()
    if not low:
        return []
    exact: dict[tuple, dict] = {}
    partial: dict[tuple, dict] = {}
    for src, c, name, obj in _entries(cat):
        if name.lower() == low:
            bucket = exact
        elif low in name.lower():
            bucket = partial
        else:
            continue
        key = (c, name)
        rec = bucket.get(key)
        if rec is None:
            bucket[key] = {"cat": c, "name": name, "_erp": None, "_ntz": None, "src": ""}
            rec = bucket[key]
        rec["_" + ("erp" if src == "erp_typical" else "ntz")] = obj
    # короткие имена ближе к запросу: «ЗаказКлиента» раньше «ЗаказКлиентаПрисоединенныеФайлы»
    out = list(exact.values()) + sorted(partial.values(), key=lambda r: (len(r["name"]), r["name"]))
    # объекты, которых нет в отчёте сравнения, но которые есть в базе (новые объекты
    # доработок):
    # без этого /мета по ним отвечал «не найдено», хотя конфигурация их знает
    seen = {(r["cat"], r["name"]) for r in out}
    extra_hits: list[dict] = []
    for c, objs in (_meta_com() or {}).items():
        if cat and c != cat:
            continue
        for nm in objs:
            if (c, nm) in seen:
                continue
            low_name = nm.lower()
            if low_name == low:
                extra_hits.insert(0, {"cat": c, "name": nm, "_erp": None, "_ntz": None})
            elif low in low_name:
                extra_hits.append({"cat": c, "name": nm, "_erp": None, "_ntz": None})
    out += extra_hits
    meta_all = _meta_com() or {}
    for rec in out:
        if not rec.get("src"):
            ext = project_config.extension_label()
            rec["src"] = (f"ERP+{ext}" if (rec["_erp"] and rec["_ntz"])
                          else ("ERP" if rec["_erp"] else ext))
        meta = (meta_all.get(rec["cat"]) or {}).get(rec["name"]) or {}
        rec["attrs"] = (len((rec["_erp"] or {}).get("attrs") or (rec["_ntz"] or {}).get("attrs") or [])
                        or len(meta.get("attrs") or {}))
        rec["tabular"] = (len((rec["_erp"] or {}).get("tabular") or (rec["_ntz"] or {}).get("tabular") or [])
                          or len(meta.get("tabular") or {}))
    return out[:limit]


STD_JSON = (project_config.path_of("1c.std_attrs")
            or (project_config.home() / "_no_std_attrs.json"))
META_COM = (project_config.path_of("1c.meta_com")
            or (project_config.home() / "_no_meta_com.json"))
_std_json_cache: dict = {}
_meta_com_cache: dict = {}


def _meta_com() -> dict:
    """Полный состав из базы (реквизиты, ТЧ, измерения — с точными типами).

    Снимается `scripts/dump_meta_com.py` через COM. Это единственный источник, где есть
    типы НЕТИПОВЫХ реквизитов: в отчёте сравнения у них часто есть только имя.
    """
    if "data" not in _meta_com_cache:
        try:
            _meta_com_cache["data"] = json.loads(META_COM.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _meta_com_cache["data"] = {}
    return _meta_com_cache["data"]


def _std_json() -> dict:
    """Стандартные реквизиты всех объектов, снятые из базы: `scripts/dump_std_com.py`."""
    if "data" not in _std_json_cache:
        try:
            _std_json_cache["data"] = json.loads(STD_JSON.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _std_json_cache["data"] = {}
    return _std_json_cache["data"]


def defined_types() -> dict:
    """Определяемые типы конфигурации: имя → {"syn", "types": [допустимые типы]}.

    Псевдоним типа через COM не отдаётся, поэтому в карточке показывается раскрытый состав.
    """
    return _meta_com().get("ОпределяемыеТипы") or {}


def _prop(text: str, tag: str) -> str:
    m = re.search(rf"<{tag}>([^<]*)</{tag}>", text)
    return m.group(1) if m else ""


def _std_from_xml(name: str, cat: str) -> list[dict]:
    """Резерв, если std_attrs.json не собран: разбор XML типовой ERP (без объектов доработок)."""
    folder = ERP_STD_DIRS.get(cat)
    if not folder:
        return []
    try:
        text = (ERP_XML / folder / f"{name}.xml").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    block = re.search(r"<StandardAttributes>(.*?)</StandardAttributes>", text, re.S)
    names = re.findall(r'<xr:StandardAttribute name="([^"]+)"', block.group(1)) if block else []
    code_len = _prop(text, "CodeLength") or _prop(text, "Length")
    code_num = _prop(text, "CodeType").lower() == "number"
    num_len = _prop(text, "NumberLength")
    num_num = _prop(text, "NumberType").lower() == "number"
    desc_len = _prop(text, "DescriptionLength")
    period = _NUMBER_PERIOD.get(_prop(text, "NumberPeriodicity"), "")
    auto = _prop(text, "Autonumbering") == "true"
    unique = _prop(text, "CheckUnique") == "true"
    series = _CODE_SERIES.get(_prop(text, "CodeSeries"), "")
    out: list[dict] = []
    for raw in names:
        if raw in ("Predefined", "PredefinedDataName"):
            continue
        label = STD_LABELS.get(raw, raw)
        typ = STD_TYPE_XML.get(raw, "")
        note = ""
        if raw == "Code":
            typ = f"Число({code_len},0)" if code_num else f"Строка({code_len})"
            note = ", ".join(x for x in (
                "автонумерация" if auto else "",
                "контроль уникальности" if unique else "",
                series) if x)
        elif raw == "Number":
            typ = f"Число({num_len},0)" if num_num else f"Строка({num_len})"
            note = ", ".join(x for x in (
                "автонумерация" if auto else "",
                "контроль уникальности" if unique else "",
                f"периодичность: {period}" if period else "") if x)
        elif raw == "Description":
            typ = f"Строка({desc_len})" if desc_len else "Строка неограниченной длины"
        out.append({"name": label, "type": typ or "—", "note": note})
    return out


# имена, которые платформа считает стандартными у любого объекта: в «собственные»
# реквизиты они не должны попадать даже если объект их не содержит (в отчёте сравнения
# и в таблицах ЧТЗ они всплывают с типом вида «Строка(0)»)
STD_RESERVED = {"Код", "Наименование", "НаименованиеПолное", "Номер", "Дата", "Ссылка",
                "Родитель", "Владелец", "ПометкаУдаления", "ЭтоГруппа", "Проведен",
                "Период", "Регистратор", "Активность", "НомерСтроки", "ВидДвижения",
                "Порядок", "ВерсияДанных", "ИмяПредопределенныхДанных", "Предопределенный"}


def _clean_type(typ: str) -> str:
    """Тип из ЧТЗ бывает мусорным («Строка(0)» — длина не распознана): показывать нечего."""
    return "" if (typ or "").endswith("(0)") else (typ or "")


def standard_attributes(name: str, cat: str) -> list[dict]:
    """Стандартные реквизиты объекта: Код/Наименование/Номер/Дата с длиной и типом.

    Источник — `std_attrs.json`, снятый из базы через COM (`scripts/dump_std_com.py`):
    только там есть и типовые, и НЕТИПОВЫЕ объекты, и фактические длины (в базе проекта
    Наименование Номенклатуры 150, в типовой ERP — 100). XML-выгрузка — резерв.
    """
    rec = (_std_json().get(cat) or {}).get(name)
    if rec:
        rows = [dict(a) for a in rec.get("std") or []]
        # порядок как в конфигураторе: Код/Номер и Дата — до Наименования и служебных
        rows.sort(key=lambda a: (STD_SORT.index(a["name"])
                                 if a.get("name") in STD_SORT else len(STD_SORT)))
        return rows
    return _std_from_xml(name, cat)


_enum_cache: dict[str, list[str]] = {}

def enum_values(name: str) -> list[str]:
    """Значения перечисления из XML-выгрузки ERP: в кэше индекса `values` пустой.

    В формате выгрузки (MDClasses 2.x) значения лежат не в `<EnumValues>`, а в дочерних
    объектах `<EnumValue>` внутри `<ChildObjects>`.
    """
    if name in _enum_cache:
        return _enum_cache[name]
    out: list[str] = []
    try:
        text = (ERP_ENUMS / f"{name}.xml").read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    for block in re.findall(r"<EnumValue\b.*?</EnumValue>", text, re.S):
        m = re.search(r"<Name>([^<]+)</Name>", block)
        if m and m.group(1) != name:
            out.append(m.group(1))
    _enum_cache[name] = out
    return out


def card(query: str, cat: str | None = None) -> dict | None:
    """Карточка одного объекта: типовые и доработанные реквизиты единым составом.

    Возвращает None, если объект не найден однозначно: вызывающий сам решает,
    показать список кандидатов (resolve) или сообщить «не найдено».
    """
    hits = resolve(query, cat=cat, limit=2)
    if not hits:
        return None
    rec = hits[0]
    erp = rec["_erp"] or {}
    ntz = rec["_ntz"] or {}
    erp_attrs = erp.get("attrs") or {}
    ntz_attrs = ntz.get("attrs") or []
    attr_flags = dict(ntz.get("attr_flags") or erp.get("attr_flags") or {})
    attr_src = ntz.get("attr_src") or {}
    attr_types = ntz.get("attr_types") or {}
    meta = (_meta_com().get(rec["cat"]) or {}).get(rec["name"]) or {}
    typed = dict(meta.get("attrs") or {})      # {имя: тип} из базы — точные типы реквизитов

    attrs: list[dict] = []
    std_rows = ([dict(a) for a in meta.get("std") or []]
                or standard_attributes(rec["name"], rec["cat"]))
    # стандартные реквизиты (Код, Наименование, Номер, Дата…) идут отдельной таблицей:
    # в отчёте сравнения они иногда попадают в собственные — дублировать их нельзя
    std_rows.sort(key=lambda a: (STD_SORT.index(a["name"]) if a.get("name") in STD_SORT
                                 else len(STD_SORT)))
    std_names = {a["name"] for a in std_rows} | STD_RESERVED

    def _origin(field: str) -> str:
        """типовой / доработан типовой / нетиповой: из отчёта сравнения, иначе по наличию в ERP."""
        label = ORIGIN_LABELS.get(attr_flags.get(field, ""), "")
        if label:
            return label
        return "" if field in erp_attrs else "нетиповой"

    used: set[str] = set()
    if typed:
        # состав и типы из базы: единственный источник, где у доработанных реквизитов
        # есть тип
        for name, typ in typed.items():
            if name in std_names:
                continue
            attrs.append({"name": name, "type": typ, "origin": _origin(name),
                          "chtz": attr_src.get(name) or "", "known": True})
            used.add(name)
    for name, typ in erp_attrs.items():
        if name in std_names or name in used:
            continue
        attrs.append({"name": name, "type": typ,
                      "origin": ORIGIN_LABELS.get(attr_flags.get(name, ""), ""),
                      "chtz": attr_src.get(name) or "", "known": True})
        used.add(name)
    for name in ntz_attrs:
        if name in std_names or name in used:
            continue
        attrs.append({"name": str(name), "type": _clean_type(attr_types.get(name) or ""),
                      "origin": "нетиповой", "chtz": attr_src.get(name) or "", "known": True})
        used.add(str(name))
    for name, typ in attr_types.items():        # типы из ЧТЗ для реквизитов вне отчёта
        if name and name not in used and name not in std_names and " " not in name:
            attrs.append({"name": str(name), "type": _clean_type(typ or ""), "origin": "нетиповой",
                          "chtz": attr_src.get(name) or "", "known": False})
            used.add(str(name))

    ts_flags = dict(ntz.get("ts_flags") or erp.get("ts_flags") or {})
    erp_ts = erp.get("tabular") or {}
    ntz_ts = ntz.get("tabular") or {}
    tabular: list[dict] = []
    meta_ts = meta.get("tabular") or {}
    if meta_ts:
        for ts, fields in meta_ts.items():
            origin = ORIGIN_LABELS.get(ts_flags.get(ts, ""), "")
            if not origin and ts not in erp_ts:
                origin = "нетиповой"
            tabular.append({"name": ts, "fields": dict(fields or {}), "origin": origin})
    else:
        for ts, fields in erp_ts.items():
            tabular.append({"name": ts, "fields": dict(fields or {}),
                            "origin": ORIGIN_LABELS.get(ts_flags.get(ts, ""), "")})
        for ts, fields in ntz_ts.items():
            if ts in erp_ts:
                continue
            flds = {}
            for f in (fields or []):
                flds[str(f)] = attr_types.get(str(f)) or ""
            tabular.append({"name": ts, "fields": flds, "origin": "нетиповой"})

    values = _fields(erp, "values")
    if not values and rec["cat"] == "Перечисления":
        values = {v: "" for v in enum_values(rec["name"])}

    return {
        "cat": rec["cat"],
        "cat_label": CAT_LABELS.get(rec["cat"], rec["cat"]),
        "name": rec["name"],
        "src": rec["src"],
        "attrs": attrs,
        "standard": std_rows,
        "syn": (meta.get("syn")
                or ((_std_json().get(rec["cat"]) or {}).get(rec["name"]) or {}).get("syn") or ""),
        "dims": (meta.get("dims") or _fields(erp, "dims")),
        "res": (meta.get("res") or _fields(erp, "res")),
        "values": values,
        "tabular": tabular,
        "hierarchy": erp.get("hierarchy"),
        "forms": list(ntz.get("forms") or []),
        "others": list(ntz.get("others") or []),
        "is_new": bool(ntz.get("full")),
        "ntz_src": sorted({str(v) for v in attr_src.values() if v}),
        "ntz_attrs": len([a for a in attrs if a["origin"] == "нетиповой"]),
        "ntz_ts": len([t for t in tabular if t["origin"] == "нетиповой"]),
    }


def _fields(obj: dict, key: str) -> dict:
    """Поля объекта как {имя: тип}: в ERP-записях словарь, в записях доработок — список имён."""
    val = obj.get(key) or {}
    if isinstance(val, dict):
        return dict(val)
    types = obj.get("attr_types") or {}
    return {str(x): (types.get(str(x)) or "") for x in val}


def attr_search(query: str, cat: str | None = None, limit: int = 60) -> list[dict]:
    """Где встречается реквизит: объекты, у которых есть поле с этой подстрокой."""
    cat_q, name_q = split_category(query)
    cat = cat or cat_q
    low = (name_q or "").strip().lower()
    if not low:
        return []
    out: list[dict] = []
    for src, c, name, obj in _entries(cat):
        found: list[str] = []
        for a, t in _fields(obj, "attrs").items():
            if low in str(a).lower():
                found.append(f"реквизит {a}" + (f" ({t})" if t else ""))
        for d, t in _fields(obj, "dims").items():
            if low in str(d).lower():
                found.append(f"измерение {d}" + (f" ({t})" if t else ""))
        for r, t in _fields(obj, "res").items():
            if low in str(r).lower():
                found.append(f"ресурс {r}" + (f" ({t})" if t else ""))
        for ts, flds in _fields(obj, "tabular").items():
            if low in str(ts).lower():
                found.append(f"ТЧ {ts}")
            inner = flds if isinstance(flds, dict) else {str(x): "" for x in (flds or [])}
            for a, t in inner.items():
                if low in str(a).lower():
                    found.append(f"ТЧ {ts} / {a}" + (f" ({t})" if t else ""))
        values = obj.get("values") or {}
        for v in (values if not isinstance(values, dict) else values.keys()):
            if low in str(v).lower():
                found.append(f"значение {v}")
        if found:
            out.append({"src": "ERP" if src == "erp_typical"
                        else project_config.extension_label(),
                        "cat": c, "name": name, "found": found})
        if len(out) >= limit:
            break
    return out
