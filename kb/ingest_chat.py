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
# Перекрытие соседних эпизодов: последние сообщения уходящего эпизода повторяются
# в начале следующего, если это тот же календарный день. Обсуждение одного вопроса
# часто выходит за границу 45-минутной паузы, и без перекрытия ответ теряет вопрос,
# а «делаю» — предмет. Ограничение «в пределах даты» держит контекст осмысленным:
# повторять вчерашние реплики в сегодняшнем эпизоде — шум, а не контекст.
OVERLAP_MSGS = 2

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
    # Порядок: по времени, при равных секундах — по id сообщения. Иначе окно могло
    # закрыться на сообщении с меньшим id, чем начало («from 3588 → to 3587» в базе).
    msgs = sorted(msgs, key=lambda m: (m["date"], str(m.get("id") or "")))
    groups: list[list[dict]] = []
    cur: list[dict] = []
    size = 0

    def _own(group: list[dict]) -> int:
        """Символов «своего» текста, без перенесённого хвоста предыдущего эпизода."""
        return sum(len(m["text"]) + 1 for m in group if not m.get("overlap"))

    for m in msgs:
        # Лимит считаем по собственному тексту группы, а НЕ по всему тексту с хвостом:
        # одно длинное сообщение (ответ AI на 3–5 тыс. символов) переполняло лимит,
        # эпизод сбрасывался, его хвост становился новым эпизодом и переполнялся снова —
        # получалась цепочка почти одинаковых окон с одним и тем же началом.
        if cur and (m["date"] - cur[-1]["date"] > GAP
                    or (size - sum(len(x["text"]) + 1 for x in cur if x.get("overlap"))
                        + len(m["text"]) > MAX_EPISODE_CHARS)):
            groups.append(cur)
            # контекст на стыке: хвост эпизода переходит в следующий, если день тот же
            same_day = m["date"].date() == cur[-1]["date"].date()
            cur = [dict(x, overlap=True) for x in cur[-OVERLAP_MSGS:]] if same_day else []
            size = sum(len(x["text"]) + 1 for x in cur)
        cur.append(m)
        size += len(m["text"]) + 1
    if cur:
        groups.append(cur)

    # Окно, все сообщения которого уже входят в другое окно, — не новый эпизод, а его
    # укороченная версия (тот же старт, тот же текст частей). Оставляем только maximal
    # окна: так в базу не попадают по 3–4 версии одного обсуждения.
    sets = [frozenset(str(m.get("id")) for m in g) for g in groups]
    keep: list[list[dict]] = []
    for i, grp in enumerate(groups):
        if any(i != j and sets[i] < sets[j] for j in range(len(groups))):
            continue
        keep.append(grp)
    groups = keep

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

        # контекст цитат: ответ без исходного сообщения и пересылка без автора
        # читаются как обрывки («согласен», «делаю») — поэтому исходный текст
        # приводится строкой выше, а не подменяет реплику
        body: list[str] = []
        for m in grp:
            if m.get("reply_text"):
                who = m.get("reply_author") or "—"
                body.append(f"  ↳ в ответ на [{who}]: «{m['reply_text']}»")
            if m.get("forward_author"):
                body.append(f"  ↳ переслано от {m['forward_author']}")
            if m["text"]:
                body.append(f"[{m['date'].strftime('%d.%m %H:%M')} {m['author'] or '—'}] {m['text']}")
        head = f"[{chat_title} · {grp[0]['date'].strftime('%d.%m.%Y')}]"
        text = "\n".join([head] + body)
        codes = sorted({c for m in grp for c in metadata.codes_in_text(m["text"])})
        fr, ft = metadata.classify(codes)
        bp_code, bp_name = metadata.bp_for_codes(fr)
        people = sorted({m["author"] for m in grp if m["author"]})
        # имена файлов эпизода: попадают в метаданные и в карточку фрагмента
        files: list[str] = []
        for m in grp:
            name = (m.get("media_name") or "").strip()
            if name and "document" in str(m.get("media") or "").lower() and name not in files:
                files.append(name)
        episodes.append({"doc_id": chat_title,
            "doc_title": chat_title,
            # chunk_no — порядковый номер эпизода в чате. Без него все фрагменты чата
            # имели номер 0: листание ±1 и дерево «чат → фрагменты» шли в случайном
            # порядке, а дедупликация по (source, doc_id, chunk_no) считала их дублями.
            "chunk_no": len(episodes),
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
            "attachments": files,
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
