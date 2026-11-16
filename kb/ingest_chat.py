"""Подготовка эпизодов из выгрузки Telegram (формат экспорта result.json).

Пишет kb/data/chat_episodes.json; сам индекс собирается командой build.

Правила фильтра (см. sources.json):
- короткие подтверждения («ок», «принял», «завёл») — не мусор: могут означать получение
  или выполнение поручения;
- изображение без текста — тоже не мусор: это может быть скриншот важного, а контекст
  обычно в соседних сообщениях. Такие сообщения сохраняются с меткой [изображение];
- отбрасывается только реакция без содержания: стикеры, гиф, кружки, приветствия, и
  только если во всём эпизоде нет ни одного содержательного сообщения.
"""
from __future__ import annotations

import argparse
import json
from datetime import timedelta

from . import config, metadata

GAP = timedelta(minutes=45)
MAX_EPISODE_CHARS = 1400

# --- классификация сообщений -------------------------------------------------
STICKER_MARKS = ("[стикер]", "[гиф]", "[кружок]", "[анимация]")
IMAGE_MARKS = ("[изображение]", "[фото]", "[скриншот]", "[видео]", "[файл]")

GREETINGS = {"привет", "добрый день", "доброе утро", "добрый вечер", "всем привет",
             "коллеги, привет", "с днём рождения", "поздравляю", "благодарю",
             "хорошего дня", "всем хороших выходных"}
ACKS = {"ок", "окей", "ok", "да", "нет", "+", "спасибо", "принял", "принято", "понял",
        "поняла", "хорошо", "добро", "завёл", "завел", "заведено", "ответил", "ответила",
        "сделал", "сделала", "готово", "отправил", "отправила", "согласен", "согласна",
        "буду", "смотрю", "проверю", "уточню", "в работе"}
TASK_WORDS = ("отв.", "ответственн", "поручен", "надо", "нужно", "сделай", "сделать",
              "подготов", "проверь", "проверить", "пришли", "вышли", "загрузи",
              "загрузить", "уточни", "уточнить", "срок", "дедлайн")


def text_of(msg: dict) -> str:
    t = msg.get("text")
    if isinstance(t, str):
        return t
    if isinstance(t, list):
        out = []
        for part in t:
            out.append(part if isinstance(part, str) else part.get("text", ""))
        return "".join(out)
    return ""


def has_task(text: str) -> bool:
    low = (text or "").lower()
    return any(w in low for w in TASK_WORDS)


def classify(text: str, media: str | None) -> str:
    """substantive | ack | image | sticker | greeting"""
    t = (text or "").strip()
    if not t:
        if media and "sticker" in str(media).lower():
            return "sticker"
        if media:
            return "image"
        return "sticker"
    low = t.lower().strip(" .,!?:;)(")
    if low in GREETINGS or low.startswith("с днём рождения"):
        return "greeting"
    if low in ACKS and len(t) < 40:
        return "ack"
    return "substantive"


def load_messages(path, limit: int | None = None) -> list[dict]:
    data = json.loads(config.BASE.joinpath(path).read_text(encoding="utf-8"))
    msgs = []
    for m in data.get("messages", []):
        if m.get("type") != "message":
            continue
        text = text_of(m)
        media = m.get("media_type") or ("photo" if m.get("photo") else None) or \
                ("document" if m.get("document") else None) or \
                ("sticker" if m.get("sticker") else None)
        try:
            import datetime as _dt
            date = _dt.datetime.fromisoformat(m.get("date"))
        except (TypeError, ValueError):
            continue
        label = text.strip()
        if not label and media:
            label = "[стикер]" if "sticker" in str(media).lower() else "[изображение]"
        msgs.append({"id": m.get("id"), "date": date, "author": m.get("from") or "",
                     "author_id": m.get("from_id"), "text": label,
                     "media": media, "kind": classify(text, media)})
    msgs.sort(key=lambda x: x["date"])
    if limit:
        msgs = msgs[-limit:]
    return msgs


def build_episodes(msgs: list[dict], chat_title: str) -> tuple[list[dict], dict]:
    groups: list[list[dict]] = []
    cur: list[dict] = []
    size = 0
    for m in msgs:
        if cur and (m["date"] - cur[-1]["date"] > GAP or size + len(m["text"]) > MAX_EPISODE_CHARS):
            groups.append(cur)
            cur, size = [], 0
        cur.append(m)
        size += len(m["text"]) + 1
    if cur:
        groups.append(cur)

    stats = {"groups": len(groups), "dropped": 0, "kept": 0,
             "msgs_total": len(msgs), "msgs_kept": 0, "acks_kept": 0, "images_kept": 0}
    episodes: list[dict] = []
    for grp in groups:
        kinds = [m["kind"] for m in grp]
        substantive, acks = kinds.count("substantive"), kinds.count("ack")
        images = kinds.count("image")
        task_inside = any(has_task(m["text"]) for m in grp)

        if substantive == 0 and images == 0 and not (acks > 0 and task_inside):
            stats["dropped"] += 1
            continue

        body = [f"[{m['date'].strftime('%d.%m %H:%M')} {m['author'] or '—'}] {m['text']}"
                for m in grp if m["text"]]
        text = "\n".join(body)
        codes = sorted({c for m in grp for c in metadata.codes_in_text(m["text"])})
        fr, ft = metadata.classify(codes)
        bp_code, bp_name = metadata.bp_for_codes(fr)
        people = sorted({m["author"] for m in grp if m["author"]})
        episodes.append({
            "doc_id": chat_title,
            "doc_title": chat_title,
            "date_from": grp[0]["date"].isoformat(),
            "date_to": grp[-1]["date"].isoformat(),
            "from_msg": grp[0]["id"],
            "to_msg": grp[-1]["id"],
            "author": ", ".join(people[:4]),
            "participants": people,
            "text": text,
            "fr_codes": ",".join(fr),
            "ft_codes": ",".join(ft),
            "bp_code": bp_code or None,
            "bp_name": bp_name or None,
            "fr_title": metadata.fr_title(fr) or None,
            "messages": len(grp),
            "acks": acks,
            "images": images,
            "has_task": task_inside,
        })
        stats["kept"] += 1
        stats["msgs_kept"] += len(grp)
        stats["acks_kept"] += acks
        stats["images_kept"] += images
    return episodes, stats


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="ingest_chat", description="Эпизоды из выгрузки Telegram")
    ap.add_argument("--file", default="ТГЧат Архитекторы/result.json")
    ap.add_argument("--limit", type=int, default=0, help="0 — все сообщения файла")
    ap.add_argument("--out", default=str(config.KB_DIR / "chat_episodes.json"))
    args = ap.parse_args(argv)

    msgs = load_messages(args.file, args.limit or None)
    eps, st = build_episodes(msgs, chat_title="ТГЧат Архитекторы")

    config.KB_DIR.mkdir(parents=True, exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(eps, f, ensure_ascii=False, indent=1)

    print(f"сообщений: {st['msgs_total']}, групп до фильтра: {st['groups']}, "
          f"эпизодов сохранено: {st['kept']} (отброшено полностью шумовых: {st['dropped']})")
    print(f"внутри эпизодов: сообщений {st['msgs_kept']}, подтверждений {st['acks_kept']}, "
          f"изображений {st['images_kept']}")
    print(f"с кодом ФР: {sum(1 for e in eps if e['fr_codes'])}, "
          f"с поручением: {sum(1 for e in eps if e['has_task'])} -> {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
