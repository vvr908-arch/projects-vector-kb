"""Справочники проекта: бизнес-процессы, ФТ, ФР и извлечение кодов из текста."""
from __future__ import annotations

import functools
import json
import re
from pathlib import Path

from . import config

CODE_RE = re.compile(r"\b([А-ЯЁ]{2,4})[.\-]?(\d{2,3}(?:\.\d{1,2})?)\b")
# «СКЛ.13.1/13.2/13.3»: префикс 1, первый номер 2, хвост серии 3
_CODE_SERIES_RE = re.compile(
    r"\b([А-ЯЁ]{2,4})[.\-]?\d{2,3}(?:\.\d{1,2})?((?:/\d{2,3}(?:\.\d{1,2})?)+)")

EMPTY_REFS: dict = {"fr": {}, "ft": {}, "bp": {}, "fr_count": 0, "ft_count": 0}


def ref_paths() -> tuple[Path | None, Path | None]:
    """Пути справочников ФР/ФТ: профиль проекта (`1c.fr_ref`, `1c.ft_ref`)."""
    from . import project_config
    fr = (project_config.path_of("1c.fr_ref")
          or (config.BASE / "modeling_reports" / "_svodny_fr.json"))
    ft = (project_config.path_of("1c.ft_ref")
          or (config.BASE / "modeling_reports" / "_obsl_ft.json"))
    return fr, ft


def _read_list(path: Path | None) -> list[dict]:
    if not path or not Path(path).exists():
        return []
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return data if isinstance(data, list) else []


@functools.lru_cache(maxsize=1)
def _refs_cached(_stamp: tuple) -> dict:
    fr_path, ft_path = ref_paths()
    fr_list = _read_list(fr_path)
    ft_list = _read_list(ft_path)
    if not fr_list and not ft_list:
        return dict(EMPTY_REFS)

    fr_by_code: dict[str, dict] = {}
    bp_by_prefix: dict[str, str] = {}
    for x in fr_list:
        code = (x.get("code") or "").upper()
        if not code:
            continue
        section = (x.get("section") or "").strip()
        desc = re.sub(r"\s+", " ", x.get("desc") or "").strip()
        title = desc[:90] + ("…" if len(desc) > 90 else "")
        fr_by_code[code] = {"section": section, "title": title, "desc": desc,
                            "crit": x.get("crit") or ""}
        m = re.match(r"([А-ЯЁ]{2,4})\d+", code)
        if m and section:
            bp_by_prefix.setdefault(m.group(1), section)

    ft_by_code: dict[str, dict] = {}
    for x in ft_list:
        code = (x.get("code") or "").upper()
        if not code:
            continue
        ft_by_code[code] = {"name": (x.get("name") or "").strip(),
                            "dept": (x.get("dept") or "").strip(),
                            "desc": re.sub(r"\s+", " ", x.get("desc") or "").strip()[:200],
                            "crit": x.get("crit") or "",
                            "decision": x.get("decision") or ""}

    return {"fr": fr_by_code, "ft": ft_by_code, "bp": bp_by_prefix,
            "fr_count": len(fr_by_code), "ft_count": len(ft_by_code)}


def refs() -> dict:
    """Справочники ФР/ФТ (кэш сбрасывается при правке файлов).

    Если справочников нет (проект без 1С-реестра), возвращаются пустые словари:
    механика поиска работает, просто коды не распознаются.
    """
    fr_path, ft_path = ref_paths()
    stamp = tuple(Path(p).stat().st_mtime if p and Path(p).exists() else 0.0
                  for p in (fr_path, ft_path))
    return _refs_cached(stamp)


def codes_in_text(text: str) -> list[str]:
    """Все упоминания кодов вида ПЛА07, ФТ-ПЛА.07, ЗКП37, ААБ04.1 (нормализованные).

    Код с точкой — самостоятельный код (ААБ04.1, ПРД173.1), на него пишется отдельная
    документация, а не подпункт базового. Поэтому версия сохраняется в строке, но при
    сопоставлении со справочниками используется и базовый код, и полный.

    Серии через слэш («СКЛ.13.1/13.2/13.3», «ПРВ.09/11») — это несколько разных кодов
    одного префикса: в ПМИ так перечисляют замечания по нескольким требованиям сразу.
    Без отдельного прохода находился только первый, и фрагмент выглядел «без кодов».
    """
    up = (text or "").upper()
    out: set[str] = set()
    for m in CODE_RE.finditer(up):
        out.add(m.group(1) + m.group(2))
    for m in _CODE_SERIES_RE.finditer(up):
        prefix, tail = m.group(1), m.group(2)
        for num in tail.split("/"):
            if num.strip():
                out.add(prefix + num.strip())
    return sorted(out)


def codes_in_query(text: str) -> list[str]:
    """Коды запроса: для каждого найденного — и полный вид, и базовый (если есть версия).

    «ааб04.1» → ['ААБ04.1', 'ААБ04']: точное совпадение ищется первым, базовый нужен,
    чтобы находились записи, размеченные без версии.
    """
    out = set()
    for code in codes_in_text(text):
        out.add(code)
        if "." in code:
            out.add(code.split(".")[0])
    return sorted(out)


def base_code(code: str) -> str:
    """Базовый код без версии: ААБ04.1 → ААБ04 (для сверки со справочниками).

    Справочники ФР/ФТ версий не содержат, поэтому связь с реестром ищется по базовому
    коду, а в тексте и в разметке остаётся полный.
    """
    return (code or "").split(".")[0]


# --- разметка кода по МЕСТУ в тексте, а не по справочнику -------------------------
# В моделировании один и тот же код может быть БП, ФР или ФТ — зависит от того, где он
# стоит: в строке «Процесс СКЛ.01 …» это процесс, в колонке «Код ФР» таблицы разрывов —
# требование, рядом с пометкой «ФТ» — функциональное требование. Справочник такой
# контекст не передаёт: ПРД01.07 обрезается до ПРД01, который есть в реестре ФТ, и код
# процесса уходил в ft_codes.
_COL_FR = re.compile(r"код\s*фр|№\s*фр|фр\s*/\s*фт", re.I)
_COL_FT = re.compile(r"код\s*фт|№\s*фт", re.I)
_COL_BP = re.compile(r"код\s*шага|код\s*процесса|код\s*бп|код\s*подпроцесса", re.I)
_NEAR_FT = re.compile(r"(?<![А-ЯЁA-Za-z])ФТ(?![А-ЯЁA-Za-z])|"
                      r"(?<![А-ЯЁA-Za-z])требовани[еяй]\s+к(?![-А-ЯЁ])", re.I)
_NEAR_FR = re.compile(r"(?<![А-ЯЁA-Za-z])ФР(?![А-ЯЁA-Za-z])|функциональн\w*\s+разрыв", re.I)
_NEAR_BP = re.compile(r"процесс|шаг", re.I)
_PROC_CODE = re.compile(r"^[А-ЯЁ]{2,4}\.\d{2}(?:\.\d{1,2})+$")


def _cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def classify_in_text(text: str) -> tuple[list[str], list[str], list[str]]:
    """Разметить коды по контексту: (ФР, ФТ, коды процессов).

    Приоритет — местонахождение: колонка таблицы («Код ФР», «Код ФТ», «Код шага»), затем
    явная пометка рядом («ФТ ЗКП02», «ФР ПРД34»), затем форма кода: `ПРЕФИКС.NN(.NN)` —
    это шаг процесса. Код без метки и без формы процесса в ФР/ФТ не попадает: лучше не
    разметить, чем разметить неверно (поиск по --fr/--ft тогда честно пуст).
    """
    fr: set[str] = set()
    ft: set[str] = set()
    bp: set[str] = set()
    r = refs()["bp"]
    cols: dict[str, int] = {}          # какой столбец текущей таблицы что значит
    for line in (text or "").splitlines():
        stripped = line.strip()
        if not stripped.startswith("|"):
            cols = {}                  # таблица кончилась
            for m in CODE_RE.finditer(stripped.upper()):
                code = m.group(0)
                around = stripped[max(0, m.start() - 60): m.end() + 30]
                if _NEAR_FT.search(around):
                    ft.add(code)
                elif _NEAR_FR.search(around):
                    fr.add(code)
                elif _PROC_CODE.match(code) and m.group(1) in r:
                    bp.add(code)
                elif _NEAR_BP.search(around) and m.group(1) in r:
                    bp.add(code)
                elif m.group(1) in r:
                    bp.add(m.group(0))     # голое упоминание кода процесса
            continue
        cells = _cells(stripped)
        if not cols:
            # шапка таблицы: запоминаем, что в каком столбце
            for i, cell in enumerate(cells):
                if _COL_FR.search(cell):
                    cols["fr"] = i
                elif _COL_FT.search(cell):
                    cols["ft"] = i
                elif _COL_BP.search(cell):
                    cols["bp"] = i
            if cols:
                continue
        # строка данных таблицы: код берём из столбца, если шапка известна
        for i, cell in enumerate(cells):
            for m in CODE_RE.finditer(cell.upper()):
                code = m.group(0)
                kind = next((k for k, idx in cols.items() if idx == i), None)
                if kind == "fr":
                    fr.add(code)
                elif kind == "ft":
                    ft.add(code)
                elif kind == "bp":
                    bp.add(code)
                elif _PROC_CODE.match(code) and m.group(1) in r:
                    bp.add(code)
                elif _NEAR_FT.search(cell):
                    ft.add(code)
                elif _NEAR_FR.search(cell):
                    fr.add(code)
    return sorted(fr), sorted(ft), sorted(bp)


def classify(codes: list[str]) -> tuple[list[str], list[str]]:
    """Разделяет коды на ФР и ФТ по справочникам. Неизвестные коды не теряются.

    Справочники версий не содержат, поэтому код ААБ04.1 сопоставляется и как есть,
    и по базовому ААБ04: в реестре запись одна, а ЧТЗ на версию — отдельная.
    """
    r = refs()
    fr, ft = [], []
    for c in codes:
        b = base_code(c)
        if c in r["fr"] or b in r["fr"]:
            fr.append(c)
        elif c in r["ft"] or b in r["ft"]:
            ft.append(c)
    known = set(fr) | set(ft)
    # неизвестные относим к ФР по префиксу, если префикс знакомый
    for c in codes:
        if c in known:
            continue
        prefix = re.match(r"([А-ЯЁ]{2,4})", c)
        if prefix and prefix.group(1) in r["bp"]:
            fr.append(c)
    return sorted(set(fr)), sorted(set(ft))


def codes_norm(text: str) -> list[str]:
    """Нормализованные коды из текста: «ЗКП.02.01» → «ЗКП2.1», как в поиске (`_norm_code`).

    Нужны отдельным полем, потому что FTS разбивает код на токены («зкп 02 01») и
    запрос «ЗКП.02.1» не находит «ЗКП.02.01». Единая запись (без ведущих нулей) делает
    оба варианта сравнимыми, а поиск — по префиксу с учётом иерархии.
    """
    out: set[str] = set()
    for m in CODE_RE.finditer((text or "").upper()):
        segs = [str(int(x)) for x in m.group(2).split(".") if x.isdigit()]
        if segs:
            out.add(f"{m.group(1)}." + ".".join(segs))
    return sorted(out)


def bp_all(text: str, extra_codes: list[str] | None = None) -> list[str]:
    """ВСЕ коды бизнес-процессов, встреченные в тексте, по убыванию частоты.

    Раньше брался только первый код — и чанк про склад получал «ЗКП», если в начале
    абзаца упоминались закупки. Чанк часто описывает стык процессов, поэтому кодов
    несколько, и терять их нельзя: по ним фильтруют выдачу и строят карты разделов.
    """
    r = refs()
    up = (text or "").upper()
    counts: dict[str, int] = {}
    for m in CODE_RE.finditer(up):
        pref = m.group(1)
        if pref in r["bp"]:
            counts[pref] = counts.get(pref, 0) + 1
    for c in extra_codes or []:
        m = re.match(r"([А-ЯЁ]{2,4})", str(c).upper())
        if m and m.group(1) in r["bp"]:
            counts.setdefault(m.group(1), 0)
    return [k for k, _ in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]


def bp_for_codes(fr_codes: list[str]) -> tuple[str, str]:
    """Возвращает (код процесса, наименование процесса) по первому известному коду ФР."""
    r = refs()
    for c in fr_codes:
        m = re.match(r"([А-ЯЁ]{2,4})", c)
        if m and m.group(1) in r["bp"]:
            return m.group(1), r["bp"][m.group(1)]
    return "", ""


def fr_title(fr_codes: list[str]) -> str:
    r = refs()
    for c in fr_codes:
        if c in r["fr"]:
            return r["fr"][c]["title"]
    return ""
