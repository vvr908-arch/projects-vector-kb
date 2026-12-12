"""Сколько новых фрагментов принёс прогон — по источникам.

Зачем: у чанка нет своей метки времени, поэтому «сколько добавилось за прогон»
у базы не спросить. Решение — снимок счётчиков по источникам после каждого
прогона и разница с прошлым снимком (`kb/data/chunk_snapshots.json`, хранится
последние 120 снимков). Источники `confluence:SPACE:<pageId>` в отчёте
схлопываются в один «Confluence», но состав страниц тоже проверяется — новые
страницы перечисляются отдельно.

Правило: отчёт только читает базу и НИКОГДА не валит прогон. Сбой снимка —
строка в журнал, шаг продолжается.

CLI:
  python -m kb.chunk_delta                 # посчитать дельту, записать снимок, напечатать
  python -m kb.chunk_delta --peek          # посчитать дельту, снимок НЕ записывать
  python -m kb.chunk_delta --notify        # посчитать, записать и отправить в Telegram
  python -m kb.chunk_delta --days 7        # сводка по последним 7 снимкам
  python -m kb.chunk_delta --json          # машинный формат
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime

from . import alerts, config, project_config

SNAPSHOTS = config.KB_DIR / "chunk_snapshots.json"
KEEP = 120                     # сколько снимков хранить (≈4 месяца ночных прогонов)

# человеческие подписи групп
LABELS = {
    "chat": "Telegram-чаты",
    "email": "Почта",
    "email_thread": "Цепочки писем",
    "meeting": "Встречи",
    "xlsx": "Excel-приложения",
    "master": "Мастер-файл",
    "chtz": "ЧТЗ (docx)",
    "modeling": "Моделирование",
    "pmi": "ПМИ",
    "project": "Проектные артефакты",
    "confluence": "Confluence",
}
ORDER = list(LABELS)


def group_of(source: str) -> str:
    """`confluence:PROJ:246583261` → `confluence`, остальные как есть."""
    name = (source or "").strip()
    return name.split(":", 1)[0] if name.startswith("confluence:") else name


def label(group: str) -> str:
    return LABELS.get(group, group)


def counts() -> dict:
    """Счётчики фрагментов по источникам (сырые ключи) и по группам."""
    if not config.DB_PATH.exists():
        return {"total": 0, "sources": {}, "groups": {}}
    con = sqlite3.connect(f"file:{config.DB_PATH}?mode=ro", uri=True)
    try:
        rows = con.execute("select source, count(*) from chunks group by source").fetchall()
    finally:
        con.close()
    sources = {str(s or "?"): int(c) for s, c in rows}
    groups: dict[str, int] = {}
    for src, cnt in sources.items():
        g = group_of(src)
        groups[g] = groups.get(g, 0) + cnt
    return {"total": sum(sources.values()), "sources": sources, "groups": groups}


def load_snapshots() -> list[dict]:
    try:
        data = json.loads(SNAPSHOTS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    snaps = data.get("snapshots") if isinstance(data, dict) else data
    return [s for s in (snaps or []) if isinstance(s, dict) and "groups" in s]


def save_snapshot(snap: dict) -> None:
    snaps = load_snapshots() + [snap]
    SNAPSHOTS.parent.mkdir(parents=True, exist_ok=True)
    SNAPSHOTS.write_text(json.dumps({"snapshots": snaps[-KEEP:]}, ensure_ascii=False, indent=1),
                         encoding="utf-8")


def diff(prev: dict, cur: dict) -> dict:
    """Разница по группам и новые страницы Confluence."""
    prev_g = prev.get("groups") or {}
    cur_g = cur.get("groups") or {}
    delta = {}
    for g in set(prev_g) | set(cur_g):
        d = int(cur_g.get(g, 0)) - int(prev_g.get(g, 0))
        if d:
            delta[g] = d
    prev_s = set((prev.get("sources") or {}).keys())
    cur_s = set((cur.get("sources") or {}).keys())
    new_src = sorted(cur_s - prev_s)
    gone_src = sorted(prev_s - cur_s)
    con_pages = [s.rsplit(":", 1)[-1] for s in new_src if s.startswith("confluence:")]
    return {"delta": delta,
            "total": int(cur["total"]) - int(prev.get("total") or 0),
            "new_sources": new_src, "gone_sources": gone_src,
            "new_confluence_pages": con_pages}


def _num(n: int) -> str:
    return f"{n:+,}".replace(",", " ") if n else "0"


def _when(iso: str) -> str:
    try:
        return datetime.fromisoformat(iso).strftime("%d.%m %H:%M")
    except (TypeError, ValueError):
        return "?"


def report_text(cur: dict, prev: dict | None, d: dict | None) -> str:
    lines = [f"📚 {project_config.project_key()} · база знаний — фрагменты"]
    if prev is None or d is None:
        lines.append(f"Первый снимок: {cur['total']} фрагментов.")
        lines.append("Состав по источникам:")
        for g, cnt in sorted(cur["groups"].items(), key=lambda x: -x[1]):
            lines.append(f"• {label(g)}: {cnt}")
        return "\n".join(lines)

    lines.append(f"Снимок {_when(cur.get('at', ''))} (предыдущий {_when(prev.get('at', ''))})")
    lines.append(f"Всего: {cur['total']} ({_num(d['total'])})")
    grew = {g: v for g, v in d["delta"].items() if v > 0}
    shrank = {g: v for g, v in d["delta"].items() if v < 0}
    if grew:
        lines.append("")
        lines.append("Прибавилось:")
        for g, v in sorted(grew.items(), key=lambda x: -x[1]):
            was = int((prev.get("groups") or {}).get(g, 0))
            now = int(cur["groups"].get(g, 0))
            lines.append(f"• {label(g)}: {_num(v)} ({was} → {now})")
    if shrank:
        lines.append("")
        lines.append("Убавилось (пересборка/исключения):")
        for g, v in sorted(shrank.items()):
            was = int((prev.get("groups") or {}).get(g, 0))
            now = int(cur["groups"].get(g, 0))
            lines.append(f"• {label(g)}: {_num(v)} ({was} → {now})")
    if not grew and not shrank:
        lines.append("Новых фрагментов нет — источники не менялись.")
    if d["new_confluence_pages"]:
        pages = ", ".join(d["new_confluence_pages"][:8])
        more = "" if len(d["new_confluence_pages"]) <= 8 else f" и ещё {len(d['new_confluence_pages']) - 8}"
        lines.append("")
        lines.append(f"Новые страницы Confluence ({len(d['new_confluence_pages'])}): {pages}{more}")
    if d["gone_sources"]:
        lines.append("")
        lines.append(f"Пропали источники ({len(d['gone_sources'])}): " +
                     ", ".join(s[:60] for s in d["gone_sources"][:8]))
    same = [label(g) for g in cur["groups"] if g not in d["delta"]]
    if same and (grew or shrank):
        lines.append("")
        lines.append("Без изменений: " + ", ".join(sorted(same)))
    return "\n".join(lines)


def snapshot(peek: bool = False) -> dict:
    cur = counts()
    cur["at"] = datetime.now().isoformat(timespec="seconds")
    prev = (load_snapshots() or [None])[-1]
    d = diff(prev, cur) if prev else None
    if not peek:
        save_snapshot({k: cur[k] for k in ("at", "total", "sources", "groups")})
    return {"cur": cur, "prev": prev, "diff": d,
            "text": report_text(cur, prev, d)}


def multi_day(days: int) -> str:
    """Сводка по последним N снимкам — «что приросло за неделю»."""
    snaps = load_snapshots()
    if len(snaps) < 2:
        return "Снимков меньше двух — сводка за период ещё не набралась."
    tail = snaps[-min(days + 1, len(snaps)):]
    out = [f"📚 {project_config.project_key()} · база знаний — прирост за {len(tail) - 1} прогон(ов)",
           f"Всего: {tail[-1]['total']} ({_num(tail[-1]['total'] - tail[0]['total'])})", ""]
    acc: dict[str, int] = {}
    for prev, cur in zip(tail, tail[1:]):
        for g, v in diff(prev, cur)["delta"].items():
            acc[g] = acc.get(g, 0) + v
    for g, v in sorted(acc.items(), key=lambda x: -abs(x[1])):
        if v:
            out.append(f"• {label(g)}: {_num(v)}")
    if not acc:
        out.append("Прирост нулевой.")
    return "\n".join(out)


def main() -> int:
    ap = argparse.ArgumentParser(description="Новые фрагменты базы знаний по источникам")
    ap.add_argument("--peek", action="store_true", help="не записывать снимок")
    ap.add_argument("--notify", action="store_true", help="отправить отчёт в Telegram")
    ap.add_argument("--days", type=int, default=0, help="сводка по последним N снимкам")
    ap.add_argument("--json", action="store_true", help="машинный формат")
    args = ap.parse_args()

    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

    if args.days:
        print(multi_day(args.days))
        return 0

    res = snapshot(peek=args.peek)
    if args.json:
        print(json.dumps({"at": res["cur"]["at"], "total": res["cur"]["total"],
                          "groups": res["cur"]["groups"], "diff": res["diff"]},
                         ensure_ascii=False, indent=1))
    else:
        print(res["text"])
    if args.notify:
        alerts.send(res["text"], kind="chunk-delta")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
