"""Дайджест за период: что происходило в проекте.

Отличается от вопроса-ответа: здесь нет поиска по смыслу — есть выборка эпизодов
по датам и сводка по ним. Модель по умолчанию — дешёвая hosted (gemma).
"""
from __future__ import annotations

import json
import re
from datetime import date, timedelta

from . import config, embed, project_config, store


def _cost(value) -> str:
    """Стоимость вызова в долларах: коротко, без хвоста из float-погрешности."""
    try:
        return f"{float(value):.6f}".rstrip("0").rstrip(".")
    except (TypeError, ValueError):
        return str(value)



def _digest_system_prompt() -> str:
    """Системный промпт дайджеста: название проекта из профиля."""
    return DIGEST_SYSTEM.replace("{PROJECT}", project_config.project_name())


DIGEST_SYSTEM = """Ты — ассистент проекта {PROJECT}.
Составь дайджест по приведённым фрагментам за указанный период.

Формат:
1. Главное — 2–4 пункта, каждый со ссылкой [S#].
2. Решения — что решили, с датой и участниками, если указаны.
3. Незакрытые задачи и поручения — кто, что сделать, срок. Фрагменты с пометкой [ЗАДАЧА]
   содержат поручения; если в том же фрагменте есть подтверждение выполнения
   («завёл», «сделал», «готово», «ответил»), задачу закрытой не считать автоматически —
   укажи, что подтверждение есть.
4. Открыто и требует внимания — вопросы без решения.

Не выдумывай. Если по разделу данных нет — не пиши раздел. Кратко, без вступлений."""

PERIOD_PATTERNS = [
    (r"последн\w*\s+(\d+)\s*(?:дн|день|дня|дней)", "days"),
    (r"за\s+(\d+)\s*(?:дн|день|дня|дней)", "days"),
    (r"последн\w*\s+(?:недел|неделю|недели)", "week"),
    (r"за\s+(?:недел|неделю)", "week"),
    (r"последн\w*\s+(?:месяц|мес)", "month"),
    (r"за\s+(?:месяц|мес)", "month"),
    (r"за\s+вчера", "yesterday"),
    (r"за\s+сегодня", "today"),
]


def parse_period(text: str) -> tuple[date, date, str]:
    low = (text or "").lower()
    today = date.today()
    m = re.search(r"с\s+(\d{1,2})[.\-](\d{1,2})(?:[.\-](\d{2,4}))?\s+по\s+(\d{1,2})[.\-](\d{1,2})", low)
    if m:
        d1, m1, y1, d2, m2 = m.groups()
        year = int(y1) if y1 else today.year
        if year < 100:
            year += 2000
        return date(year, int(m1), int(d1)), date(year, int(m2), int(d2)), f"{d1}.{m1}–{d2}.{m2}"
    for pattern, kind in PERIOD_PATTERNS:
        mm = re.search(pattern, low)
        if not mm:
            continue
        if kind == "days":
            n = int(mm.group(1))
            return today - timedelta(days=n), today, f"последние {n} дней"
        if kind == "week":
            return today - timedelta(days=7), today, "последняя неделя"
        if kind == "month":
            return today - timedelta(days=30), today, "последний месяц"
        if kind == "yesterday":
            return today - timedelta(days=1), today - timedelta(days=1), "вчера"
        if kind == "today":
            return today, today, "сегодня"
    return today - timedelta(days=7), today, "последняя неделя"


def collect(from_date: date, to_date: date, limit: int = 80) -> list[dict]:
    """Эпизоды чатов, встреч и почты за период, свежие сверху."""
    con = store.connect()
    rows = con.execute(
        """SELECT id, source, doc_id, doc_title, author, origin, fr_codes, text, meta_json
           FROM chunks WHERE source IN ('chat','meeting','email')""").fetchall()
    con.close()

    lo, hi = from_date.isoformat(), to_date.isoformat()
    picked: list[dict] = []
    for r in rows:
        try:
            meta = json.loads(r["meta_json"] or "{}")
        except (TypeError, ValueError):
            meta = {}
        day = str(meta.get("date_from") or "")[:10]
        if len(day) != 10 or not (lo <= day <= hi):
            continue
        picked.append({
            "day": day, "id": r["id"], "source": r["source"],
            "title": r["doc_title"], "author": r["author"], "origin": r["origin"],
            "fr": r["fr_codes"], "text": r["text"],
            "has_task": bool(meta.get("has_task")), "acks": meta.get("acks") or 0,
        })
    picked.sort(key=lambda x: (x["day"], x["id"]), reverse=True)
    return picked[:limit]


def build_context(items: list[dict], per_item: int = 700) -> str:
    parts = []
    for i, it in enumerate(items, 1):
        head = f"[S{i}] {it['day']} · {it['title']}"
        if it.get("author"):
            head += f" · {it['author'][:80]}"
        if it.get("has_task"):
            head += " · [ЗАДАЧА]"
        body = (it["text"] or "")[:per_item].replace("\n", " ")
        parts.append(f"{head}\n{body}")
    return "\n\n".join(parts)


def make(text_or_days, days: int | None = None) -> dict:
    if isinstance(text_or_days, str):
        from_date, to_date, label = parse_period(text_or_days)
    else:  # передали число дней
        today = date.today()
        from_date, to_date = today - timedelta(days=int(text_or_days)), today
        label = f"последние {text_or_days} дней"
    items = collect(from_date, to_date)
    if not items:
        return {"answer": f"За период «{label}» ({from_date} — {to_date}) в базе нет эпизодов. "
                          f"Возможно, ингест ещё не прогнан за эти даты.",
                "items": [], "label": label, "usage": {}}
    user = (f"Период: {label} ({from_date} — {to_date}).\n"
            f"Фрагментов: {len(items)}.\n\n{build_context(items)}")
    res = embed.chat(
        [{"role": "system", "content": _digest_system_prompt()}, {"role": "user", "content": user}],
        model=config.CHEAP_MODEL, max_tokens=2500, temperature=0.2,
    )
    return {"answer": res["content"], "items": items, "label": label, "usage": res["usage"]}


def format_digest(res: dict, max_sources: int = 20) -> str:
    out = [f"Дайджест: {res.get('label', '')}", "", res["answer"].strip()]
    items = res.get("items") or []
    if items:
        # показываем все источники, на которые сослалась модель; если ссылок нет — первые
        cited = sorted({int(n) for n in re.findall(r"\[S(\d+)\]", res["answer"]) if n.isdigit()})
        chosen = [n for n in cited if 1 <= n <= len(items)] or list(range(1, min(len(items), 8) + 1))
        out.append(f"\nИсточники ({len(chosen)} из {len(items)} в контексте):")
        for i in chosen:
            it = items[i - 1]
            label = {"chat": "чат", "meeting": "встреча", "email": "почта"}.get(it["source"], it["source"])
            where = f"{it['day']} · {label}: {it['title']}"
            if it.get("author"):
                where += f" · {it['author'][:60]}"
            if it.get("has_task"):
                where += " · задача"
            out.append(f"  [S{i}] {where}")
        if len(chosen) < len(items):
            rest = len(items) - len(chosen)
            out.append(f"  … ещё {rest} фрагментов в контексте")
    usage = res.get("usage") or {}
    if usage:
        out.append(f"\nтокены: in={usage.get('prompt_tokens')} out={usage.get('completion_tokens')} "
                   f"cost=${_cost(usage.get('cost'))}")
    return "\n".join(out)
