"""Реестр поручений: извлечение из эпизодов и автоматическое закрытие.

Поручение открывается, когда в переписке появляется задача («отв.», «сделай», срок).
Закрывается автоматически, когда в ПОСЛЕДУЮЩЕЙ переписке видно подтверждение выполнения:
«сделал», «завёл», «готово», «отправил», «выполнено» — от исполнителя или с упоминанием его.

Извлечение — LLM по эпизодам с признаком задачи (дешёвая hosted-модель).
Закрытие — правила, без модели: быстро, детерминированно, объяснимо.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta

from . import config, embed, store

EXTRACT_SYSTEM = """Ты извлекаешь поручения из рабочей переписки проекта 1С.
Верни СТРОГО JSON-массив объектов и ничего больше:
[{"episode": "#123", "statement": "что сделать (кратко, до 160 символов)", "owner": "имя исполнителя или null", "due": "YYYY-MM-DD или null"}]
Поле episode — идентификатор фрагмента, из которого взято поручение (как в тексте, с решёткой).
Правила: только реальные поручения и задачи, не вопросы и не рассуждения; если поручений нет — []."""

DONE_MARKERS = (
    "сделал", "сделала", "сделано", "выполнил", "выполнено", "завёл", "завел",
    "заведено", "заведен", "отправил", "отправила", "выгрузил", "загрузил",
    "выложил", "выложила", "исправил", "поправил", "закрыл", "закрыта",
    "готово,", "готово.", "всё готово",
)
# маркеры постановки задачи: если они рядом, это не подтверждение, а поручение
TASK_MARKERS = ("подготовить", "сделать", "нужно", "надо", "задача", "поручен",
                "отв.", "#дейли", "план работ", "срок")
NOT_DONE_MARKERS = ("не сделал", "не сделала", "не готово", "не смог", "не успел", "не успела")


def _distance_hit(body: str, words: list[str], window: int = 160) -> bool:
    """Есть ли слово задачи рядом с маркером выполнения (в пределах окна)."""
    positions = []
    for m in DONE_MARKERS:
        start = 0
        while (i := body.find(m, start)) != -1:
            positions.append(i)
            start = i + 1
    if not positions:
        return False
    for w in words:
        start = 0
        while (j := body.find(w[:6], start)) != -1:
            if any(abs(j - p) <= window for p in positions):
                return True
            start = j + 1
    return False


def _norm(s: str | None) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().lower())


def _short_name(author: str | None) -> str:
    parts = (author or "").split()
    return parts[0] if parts else ""


def _first_json_array(text: str) -> list:
    start = text.find("[")
    end = text.rfind("]")
    if start == -1 or end <= start:
        return []
    try:
        data = json.loads(text[start:end + 1])
        return data if isinstance(data, list) else []
    except json.JSONDecodeError:
        return []


def sanitize() -> int:
    """Чистит неверные сроки: год должен быть в разумных пределах."""
    con = store.connect()
    store.init_schema(con)
    year_now = datetime.now().year
    fixed = 0
    for r in con.execute("SELECT task_id, due FROM task WHERE due IS NOT NULL").fetchall():
        due = str(r["due"])
        m = re.match(r"(\d{4})-(\d{2})-(\d{2})", due)
        if not m:
            con.execute("UPDATE task SET due=NULL WHERE task_id=?", (r["task_id"],))
            fixed += 1
            continue
        year = int(m.group(1))
        if not (year_now - 1 <= year <= year_now + 1):
            con.execute("UPDATE task SET due=NULL WHERE task_id=?", (r["task_id"],))
            fixed += 1
    con.commit()
    con.close()
    return fixed


def dedupe(window_days: int = 14, ratio: float = 0.82) -> int:
    """Сворачивает переформулировки одного поручения (тот же чат, окно дат)."""
    from difflib import SequenceMatcher

    con = store.connect()
    store.init_schema(con)
    rows = con.execute(
        "SELECT task_id, statement, chat_id, created_at, owner FROM task ORDER BY created_at"
    ).fetchall()
    kept: list[dict] = []
    removed = 0
    for r in rows:
        cur = dict(r)
        cur_day = str(cur["created_at"] or "")[:10]
        is_dup = False
        for k in kept:
            if k["chat_id"] != cur["chat_id"]:
                continue
            k_day = str(k["created_at"] or "")[:10]
            try:
                if abs((datetime.fromisoformat(cur_day) -
                        datetime.fromisoformat(k_day)).days) > window_days:
                    continue
            except ValueError:
                pass
            a = _norm(k["statement"])
            b = _norm(cur["statement"])
            if SequenceMatcher(None, a, b).ratio() >= ratio:
                if len(cur["statement"]) > len(k["statement"]):
                    # оставляем более полную формулировку
                    con.execute("DELETE FROM task WHERE task_id=?", (k["task_id"],))
                    con.execute("UPDATE task SET statement=? WHERE task_id=?",
                                (cur["statement"], cur["task_id"]))
                    kept[kept.index(k)] = cur
                else:
                    con.execute("DELETE FROM task WHERE task_id=?", (cur["task_id"],))
                removed += 1
                is_dup = True
                break
        if not is_dup:
            kept.append(cur)
    con.commit()
    con.close()
    return removed


def extract(limit: int = 0, batch_size: int = 4) -> int:
    """Извлекает поручения из эпизодов с признаком задачи. Возвращает число добавленных."""
    con = store.connect()
    store.init_schema(con)
    rows = con.execute(
        """SELECT id, source, doc_id, doc_title, author, text, meta_json
           FROM chunks
           WHERE source IN ('chat','meeting','email')
             AND json_extract(meta_json,'$.has_task') = 1""").fetchall()
    if limit:
        rows = rows[:limit]
    added = 0
    for i in range(0, len(rows), batch_size):
        batch = rows[i:i + batch_size]
        payload = "\n\n".join(
            f"#{r['id']} ({r['doc_title']}, {r['author'] or '—'}): {r['text'][:900]}"
            for r in batch)
        try:
            res = embed.chat([{"role": "system", "content": EXTRACT_SYSTEM},
                              {"role": "user", "content": payload}],
                             model=config.CHEAP_MODEL, max_tokens=1200, temperature=0.1)
        except Exception as e:
            print(f"  эпизоды {i}: ошибка модели {type(e).__name__}: {e}")
            continue
        items = _first_json_array(res["content"])
        meta_by_id = {r["id"]: r for r in batch}
        first_id = batch[0]["id"] if batch else None
        for it in items:
            stmt = (it.get("statement") or "").strip()
            if not stmt:
                continue
            raw_src = str(it.get("episode") or "").strip().lstrip("#")
            try:
                chunk_id = int(raw_src)
            except ValueError:
                chunk_id = first_id
            row = meta_by_id.get(chunk_id) or meta_by_id.get(first_id)
            if row is None:
                continue
            try:
                meta = json.loads(row["meta_json"] or "{}")
            except (TypeError, ValueError):
                meta = {}
            cur = con.execute(
                "INSERT OR IGNORE INTO task (statement, owner, due, chat_id, source_chunk,"
                " created_at, status, confidence) VALUES (?,?,?,?,?,?, 'open', ?)",
                (stmt[:300], (it.get("owner") or None), (it.get("due") or None),
                 row["doc_id"], chunk_id, meta.get("date_from") or row["doc_title"], 0.7))
            if cur.rowcount:
                added += 1
    con.commit()
    con.close()
    return added


CLOSE_SYSTEM = """Ты проверяешь, выполнено ли поручение, по последующей переписке.
Верни СТРОГО JSON: {"done": true|false, "fragment": 1|2|3|null, "quote": "цитата подтверждения или пусто"}
Правила: done=true только если фрагмент ЯВНО сообщает о выполнении этого поручения (не о постановке,
не о планах). Если сомневаешься — false."""


REJECT_MARKERS = ("#дейли", "#daily", "план работ", "повестка", "протокол встречи",
                  "- подготовить", "- загрузить", "- решение проблем", "- заведение",
                  "- нормализация", "- связаться")


def close_by_llm(limit: int = 0, horizon_days: int = 30, per_task: int = 3) -> int:
    """Закрытие через модель: для каждой задачи проверяются до N кандидатов."""
    con = store.connect()
    store.init_schema(con)
    tasks = con.execute("SELECT * FROM task WHERE status='open'").fetchall()
    if limit:
        tasks = tasks[:limit]
    rows = con.execute(
        """SELECT id, author, text, meta_json FROM chunks WHERE source IN ('chat','meeting','email')"""
    ).fetchall()
    episodes = []
    for r in rows:
        try:
            meta = json.loads(r["meta_json"] or "{}")
        except (TypeError, ValueError):
            meta = {}
        day = str(meta.get("date_from") or "")[:10]
        if len(day) == 10:
            episodes.append(dict(id=r["id"], author=r["author"] or "", text=r["text"] or "", day=day))
    episodes.sort(key=lambda x: x["day"])

    closed = 0
    for t in tasks:
        created = str(t["created_at"] or "")[:10]
        try:
            start = datetime.fromisoformat(created)
        except ValueError:
            continue
        owner = (t["owner"] or "").strip()
        cands = []
        for ep in episodes:
            try:
                gap = (datetime.fromisoformat(ep["day"]) - start).days
            except ValueError:
                continue
            if gap < 0 or gap > horizon_days:
                continue
            body = _norm(ep["text"])
            # списки задач и планы подтверждением не являются
            if len(body) > 700 or any(m in body for m in REJECT_MARKERS):
                continue
            if not any(m in body for m in DONE_MARKERS):
                continue
            if owner and not _name_in(owner, ep["author"]):
                continue
            cands.append(ep)
            if len(cands) >= per_task:
                break
        if not cands:
            continue
        frags = "\n\n".join(
            f"[{i}] {c['day']} {c['author'][:60]}: {c['text'][:500]}" for i, c in enumerate(cands, 1))
        prompt = (f"Поручение: {t['statement']}\nИсполнитель: {owner or 'не указан'}\n"
                  f"Поставлено: {created}\n\nФрагменты:\n{frags}")
        try:
            res = embed.chat([{"role": "system", "content": CLOSE_SYSTEM},
                              {"role": "user", "content": prompt}],
                             model=config.CHEAP_MODEL, max_tokens=400, temperature=0.0)
        except Exception as e:
            print(f"  задача {t['task_id']}: модель недоступна ({type(e).__name__})")
            continue
        txt = res["content"]
        try:
            data = json.loads(txt[txt.find("{"): txt.rfind("}") + 1])
        except Exception:
            continue
        if not data.get("done"):
            continue
        frag = data.get("fragment") or 1
        try:
            ep = cands[int(frag) - 1]
        except (ValueError, IndexError):
            ep = cands[0]
        con.execute("""UPDATE task SET status='done', closed_at=?, closed_by=?, evidence=?,
                       evidence_chunk=? WHERE task_id=?""",
                    (ep["day"], ep["author"], (data.get("quote") or ep["text"])[:300],
                     ep["id"], t["task_id"]))
        closed += 1
        con.commit()
    con.commit()
    con.close()
    return closed


DAILY_RE = re.compile(r"#\s*(дейли|daily)", re.I)
BULLET_RE = re.compile(r"^\s*(?:[-–—•*]|\d+[.)])\s*(.+)$")
STATUS_RE = re.compile(
    r"[\[\(]?\s*(готово|сделано|выполнено|решено|закрыто|согласовано|не требуется|"
    r"в работе|в процессе|ожидает|ждём|ждем|отложено|на проверке|тестируется|отменено)\s*[\]\)]?",
    re.I)
OWNER_LINE_RE = re.compile(r"^([А-ЯЁ][а-яё]+(?:\s+[А-ЯЁ][а-яё]+)?)\s*(?:@\w+)?\s*:?\s*$")

DONE_STATUS = {"готово", "сделано", "выполнено", "решено", "закрыто", "согласовано",
               "не требуется"}
OPEN_STATUS = {"в работе", "в процессе", "ожидает", "ждём", "ждем", "отложено",
               "на проверке", "тестируется"}
CANCEL_STATUS = {"отменено"}


def parse_daily() -> list[dict]:
    """Разбирает сообщения дейли: пары «задача — статус — исполнитель»."""
    con = store.connect()
    store.init_schema(con)
    rows = con.execute(
        """SELECT id, source, doc_title, author, text, meta_json FROM chunks
           WHERE source IN ('chat','meeting')""").fetchall()
    con.close()
    out: list[dict] = []
    for r in rows:
        text = r["text"] or ""
        if not DAILY_RE.search(text):
            continue
        try:
            meta = json.loads(r["meta_json"] or "{}")
        except (TypeError, ValueError):
            meta = {}
        day = str(meta.get("date_from") or "")[:10]
        owner = None
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            bullet = BULLET_RE.match(line)
            body = bullet.group(1) if bullet else line
            if not bullet:
                m_owner = OWNER_LINE_RE.match(body)
                if m_owner and len(body) < 60:
                    owner = m_owner.group(1)
                    continue
            m_status = STATUS_RE.search(body)
            if not m_status:
                continue
            status = m_status.group(1).lower()
            stmt = (body[:m_status.start()] + body[m_status.end():]).strip(" —-–:;,")
            stmt = re.sub(r"@\w+", "", stmt).strip()
            if len(stmt) < 8:
                continue
            out.append({"statement": stmt[:300], "status": status, "owner": owner,
                        "day": day, "chunk_id": r["id"], "author": r["author"],
                        "chat": r["doc_title"]})
    return out


def _similar(a: str, b: str) -> float:
    from difflib import SequenceMatcher
    return SequenceMatcher(None, _norm(a), _norm(b)).ratio()


def apply_daily() -> dict:
    """Применяет статусы дейли к реестру: закрывает выполненные, обновляет остальные."""
    items = parse_daily()
    con = store.connect()
    store.init_schema(con)
    created = closed = noted = 0
    for it in items:
        rows = con.execute("SELECT * FROM task WHERE chat_id = ?", (it["chat"],)).fetchall()
        best, score = None, 0.0
        words_it = {w for w in re.findall(r"[а-яёa-z]{5,}", _norm(it["statement"]))}
        for r in rows:
            s = _similar(r["statement"], it["statement"])
            words_row = {w for w in re.findall(r"[а-яёa-z]{5,}", _norm(r["statement"]))}
            # мало похожести недостаточно: должно совпасть хотя бы одно значимое слово
            if not (words_it & words_row):
                continue
            if s > score:
                best, score = r, s
        if best is None or score < 0.72:
            if it["status"] in OPEN_STATUS | DONE_STATUS:
                con.execute(
                    """INSERT OR IGNORE INTO task (statement, owner, chat_id, source_chunk,
                       created_at, status, status_note, updated_at, confidence)
                       VALUES (?,?,?,?,?,?,?,?,?)""",
                    (it["statement"], it["owner"], it["chat"], it["chunk_id"], it["day"],
                     "done" if it["status"] in DONE_STATUS else "open",
                     it["status"], it["day"], 0.6))
                created += 1
            continue
        if it["status"] in DONE_STATUS:
            con.execute("""UPDATE task SET status='done', closed_at=?, closed_by=?,
                           evidence=?, evidence_chunk=?, status_note=?, updated_at=?
                           WHERE task_id=?""",
                        (it["day"], it["owner"] or it["chat"], it["statement"][:300],
                         it["source_chunk"] if "source_chunk" in it else it.get("chunk_id"),
                         it["status"], it["day"], best["task_id"]))
            closed += 1
        elif it["status"] in CANCEL_STATUS:
            con.execute("UPDATE task SET status='cancelled', status_note=?, updated_at=? "
                        "WHERE task_id=?", (it["status"], it["day"], best["task_id"]))
            noted += 1
        else:
            con.execute("UPDATE task SET status_note=?, updated_at=? WHERE task_id=?",
                        (it["status"], it["day"], best["task_id"]))
            noted += 1
    con.commit()
    con.close()
    return {"parsed": len(items), "created": created, "closed": closed, "noted": noted}


def _person_match(owner: str, author: str, body: str) -> bool:
    """Совпадение исполнителя с автором или текстом: по фамилии или имени."""
    if not owner:
        return False
    parts = [p for p in re.split(r"[\s,]+", owner.strip()) if p]
    if not parts:
        return False
    hay = f"{author} {body}"
    last = parts[-1].lower()
    if len(parts) > 1 and len(first := parts[0].lower()) >= 3:
        if first[:5] in hay:
            return True
    return len(hay) > 2 and hay.find(parts[0][:4].lower()) != -1


def _name_in(owner: str, hay: str) -> bool:
    """Имя/фамилия исполнителя встречается в строке (автор сообщения)."""
    if not owner or not hay:
        return False
    parts = [p for p in re.split(r"[\s,]+", owner.strip()) if p]
    if not parts:
        return False
    low = hay.lower()
    first = parts[0].lower()
    if len(first) >= 4 and first[:5] in low:
        return True
    if len(parts) > 1:
        sur = parts[1].lower()
        if len(sur) >= 5 and sur[:5] in low:
            return True
    return False


def close_open(horizon_days: int = 14) -> int:
    """Закрывает поручения по последующей переписке (фильтр по датам, не по id)."""
    con = store.connect()
    store.init_schema(con)
    tasks = con.execute("SELECT * FROM task WHERE status = 'open'").fetchall()
    rows = con.execute(
        """SELECT id, source, author, text, meta_json FROM chunks
           WHERE source IN ('chat','meeting','email')""").fetchall()
    episodes = []
    for r in rows:
        try:
            meta = json.loads(r["meta_json"] or "{}")
        except (TypeError, ValueError):
            meta = {}
        day = str(meta.get("date_from") or "")[:10]
        if len(day) == 10:
            episodes.append(dict(id=r["id"], author=r["author"], text=r["text"] or "",
                                 day=day, title=str(meta.get("doc_title") or "")))
    episodes.sort(key=lambda x: x["day"])

    closed = 0
    for t in tasks:
        created = str(t["created_at"] or "")[:10]
        if len(created) != 10:
            continue
        try:
            start = datetime.fromisoformat(created)
        except ValueError:
            continue
        owner = (t["owner"] or "").strip()
        owner_first = _short_name(owner).lower()
        words = [w for w in re.findall(r"[а-яёa-z]{5,}", (t["statement"] or "").lower())][:6]

        for ep in episodes:
            try:
                gap = (datetime.fromisoformat(ep["day"]) - start).days
            except ValueError:
                continue
            if gap < 0:
                continue
            if gap > horizon_days:
                break
            body = _norm(ep["text"])
            # строгий режим: подтверждением считаем короткую реплику, а не длинный эпизод,
            # где задачи могут быть просто перечислены (дейли, протокол)
            if len(body) > 420:
                continue
            if any(m in body for m in NOT_DONE_MARKERS):
                continue
            if not any(m in body for m in DONE_MARKERS):
                continue
            if any(m in body for m in TASK_MARKERS) and not _distance_hit(body, words, 40):
                continue
            if not _distance_hit(body, words, 80):
                continue
            matched = _name_in(owner, ep["author"] or "")
            word_hits = sum(1 for w in words if w[:6] in body)
            if owner:
                # от исполнителя и хотя бы одно слово поручения в подтверждении
                matched = matched and word_hits >= 1
            else:
                matched = word_hits >= 2
            if not matched:
                continue
            con.execute(
                """UPDATE task SET status='done', closed_at=?, closed_by=?, evidence=?,
                          evidence_chunk=? WHERE task_id=?""",
                (ep["day"], ep["author"], (ep["text"] or "")[:300], ep["id"], t["task_id"]))
            closed += 1
            break
    con.commit()
    con.close()
    return closed


def list_tasks(status: str = "open", limit: int = 50) -> list[dict]:
    con = store.connect()
    store.init_schema(con)
    q = "SELECT * FROM task" + (" WHERE status = ?" if status else "") + \
        " ORDER BY created_at DESC LIMIT ?"
    rows = con.execute(q, ((status, limit) if status else (limit,))).fetchall()
    con.close()
    return [dict(r) for r in rows]


def stats() -> dict:
    con = store.connect()
    store.init_schema(con)
    out = {r["status"]: r["n"] for r in
           con.execute("SELECT status, COUNT(*) n FROM task GROUP BY status")}
    con.close()
    return out


def format_tasks(tasks: list[dict]) -> str:
    if not tasks:
        return "Открытых поручений нет."
    lines = [f"Открытые поручения: {len(tasks)}"]
    for i, t in enumerate(tasks, 1):
        line = f"{i}. {t['statement']}"
        if t.get("owner"):
            line += f" — {t['owner']}"
        if t.get("due"):
            line += f", срок {t['due']}"
        if t.get("created_at"):
            line += f" ({str(t['created_at'])[:10]})"
        lines.append(line)
    return "\n".join(lines)
