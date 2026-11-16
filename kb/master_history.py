"""Сверка мастер-файла с актуальными справочниками ФР/ФТ.

Только чтение: справочники не изменяются. Пишет
  kb/data/master_history.json      — по каждому коду: есть ли в актуальном справочнике,
                                     связки ФТ→ФР, статусы из реестра;
  kb/data/master-file-history.md   — человекочитаемая сводка.
"""
import json
import os
import re
from collections import defaultdict
from pathlib import Path

from openpyxl import load_workbook

BASE = Path(__file__).resolve().parents[1]
def _master_file() -> Path:
    """Книга-мастер: env KB_MASTER_FILE → профиль (sources.files.master_file)."""
    from . import project_config
    env = os.environ.get("KB_MASTER_FILE")
    if env:
        return Path(env).expanduser()
    found = project_config.path_of("sources.files.master_file")
    if found:
        return found
    raise SystemExit("не задан мастер-файл: sources.files.master_file в профиле "
                     "или переменная KB_MASTER_FILE")


FILE = _master_file()

CODE_RE = re.compile(r"^[А-ЯЁ]{2,4}\d{1,3}$")


def norm(v) -> str:
    s = str(v or "").strip().upper()
    s = re.sub(r"\s+", "", s)
    return s if CODE_RE.match(s) else ""


def main() -> None:
    fr_ref = json.loads((BASE / "modeling_reports/_svodny_fr.json").read_text(encoding="utf-8"))
    ft_ref = json.loads((BASE / "modeling_reports/_obsl_ft.json").read_text(encoding="utf-8"))
    fr_actual = {norm(x.get("code")): x for x in fr_ref if norm(x.get("code"))}
    ft_actual = {norm(x.get("code")): x for x in ft_ref if norm(x.get("code"))}

    wb = load_workbook(FILE, read_only=True, data_only=True)
    hist: dict[str, dict] = {}
    links: set[tuple[str, str]] = set()

    def touch(code: str, kind: str, sheet: str, **kw) -> dict:
        rec = hist.setdefault(code, {"kind": kind, "sheets": [], "ft": [], "fr": [],
                                     "names": [], "statuses": [], "sections": []})
        if sheet not in rec["sheets"]:
            rec["sheets"].append(sheet)
        for key in ("name", "status", "section"):
            val = kw.get(key)
            if val and val not in rec["names" if key == "name" else
                                  "statuses" if key == "status" else "sections"]:
                rec["names" if key == "name" else
                     "statuses" if key == "status" else "sections"].append(val[:200])
        return rec

    # Реестр ФР (новый): строки 3+ (шапка в двух строках)
    s = wb["Реестр ФР (новый)"]
    for r in s.iter_rows(min_row=3, values_only=True):
        if not r or len(r) < 9:
            continue
        ft, fr = norm(r[4]), norm(r[5])
        name = str(r[7] or "").strip()
        status = str(r[14] or "").strip()
        section = str(r[0] or "").strip()
        if fr:
            touch(fr, "fr", "Реестр ФР (новый)", name=name, status=status, section=section)
        if ft:
            touch(ft, "ft", "Реестр ФР (новый)", name=name, status=status, section=section)
        if ft and fr:
            links.add((ft, fr))

    for sheet, ft_i, fr_i, name_i in (("Реестр ФР", 2, 3, 4), ("Реестр ФР (2)", 2, 3, 4)):
        s = wb[sheet]
        for r in s.iter_rows(min_row=2, values_only=True):
            if not r:
                continue
            ft = norm(r[ft_i]) if len(r) > ft_i else ""
            fr = norm(r[fr_i]) if len(r) > fr_i else ""
            name = str(r[name_i] or "").strip() if len(r) > name_i else ""
            if fr:
                touch(fr, "fr", sheet, name=name)
            if ft:
                touch(ft, "ft", sheet, name=name)
            if ft and fr:
                links.add((ft, fr))

    for sheet in ("Реестр печатных форм", "Реестр отчетов"):
        s = wb[sheet]
        rows = list(s.iter_rows(values_only=True))
        hdr = next((i for i, row in enumerate(rows[:25])
                    if len([c for c in row if c]) >= 3), 0)
        head = [str(c or "").upper() for c in rows[hdr]]
        kod_cols = [j for j, h in enumerate(head) if "КОД" in h]
        for r in rows[hdr + 2:]:
            for j in kod_cols:
                if j < len(r):
                    code = norm(r[j])
                    if code:
                        touch(code, "code", sheet)
    wb.close()

    # статус по актуальным справочникам
    missing_fr, missing_ft, present = [], [], 0
    for code, rec in hist.items():
        in_fr, in_ft = code in fr_actual, code in ft_actual
        rec["actual_fr"] = in_fr
        rec["actual_ft"] = in_ft
        if in_fr:
            rec["actual_section"] = (fr_actual[code].get("section") or "").strip()
        if in_ft:
            rec["actual_name"] = (ft_actual[code].get("name") or "").strip()
        if in_fr or in_ft:
            present += 1
        elif rec["kind"] == "ft":
            missing_ft.append(code)
        else:
            missing_fr.append(code)

    payload = {
        "file": FILE.name,
        "codes_total": len(hist),
        "in_actual_dicts": present,
        "missing_fr": sorted(missing_fr),
        "missing_ft": sorted(missing_ft),
        "ft_fr_links": sorted(f"{ft}->{fr}" for ft, fr in links),
        "codes": dict(sorted(hist.items())),
    }
    out_json = BASE / "kb/data/master_history.json"
    out_json.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")

    lines = [f"# Мастер-файл: исторические ФТ и ФР\n",
             f"Источник: `{FILE.name}`\n",
             f"- кодов в мастер-файле: **{len(hist)}**",
             f"- есть в актуальных справочниках (моделирование): **{present}**",
             f"- ФР, не дошедших до актуальных справочников: **{len(missing_fr)}**",
             f"- ФТ, не дошедших до актуальных справочников: **{len(missing_ft)}**",
             f"- связок ФТ→ФР: **{len(links)}**\n",
             "## ФР вне актуального справочника\n"]
    for code in sorted(missing_fr):
        names = "; ".join(hist[code]["names"][:1])
        lines.append(f"- {code} — {names[:150]}" if names else f"- {code}")
    lines.append("\n## ФТ вне актуального справочника\n")
    for code in sorted(missing_ft):
        names = "; ".join(hist[code]["names"][:1])
        lines.append(f"- {code} — {names[:150]}" if names else f"- {code}")
    (BASE / "kb/data/master-file-history.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    print(json.dumps({k: v for k, v in payload.items()
                      if k in ("codes_total", "in_actual_dicts", "missing_fr", "missing_ft")}
                     | {"links": len(links)}, ensure_ascii=False))
    print("отчёт:", BASE / "kb/data/master-file-history.md")


if __name__ == "__main__":
    main()
