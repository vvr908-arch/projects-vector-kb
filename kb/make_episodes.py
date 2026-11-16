"""Сборка эпизодов из сырых JSONL (Telegram, почта, Confluence) в единый файл индекса.

Правила фильтра — те же, что в ingest_chat: отбрасывается только полностью
бессмысленный эпизод; подтверждения и изображения внутри содержательного эпизода живут.
"""
from __future__ import annotations

import argparse
import json
from collections import Counter
from datetime import datetime
from pathlib import Path

from . import config, mail_clean, mail_url, metadata, project_config, projects
from .ingest_chat import build_episodes

RAW = config.KB_DIR / "raw"


def load_telegram(path: Path) -> list[dict]:
    msgs = []
    with path.open(encoding="utf-8") as f:
        for line in f:
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            try:
                dt = datetime.fromisoformat(r["date"])
            except (KeyError, TypeError, ValueError):
                continue
            text = (r.get("text") or "").strip()
            media = r.get("media")
            if not text and media:
                text = "[стикер]" if media == "sticker" else "[изображение]"
            msgs.append({"id": r.get("message_id"), "date": dt,
                         "author": r.get("author") or "", "author_id": r.get("author_id"),
                         "text": text, "media": media,
                         "kind": _kind(text, media)})
    msgs.sort(key=lambda x: x["date"])
    return msgs


def _kind(text: str, media) -> str:
    from .ingest_chat import classify
    return classify(text, media)


def load_meetings(path: Path) -> list[dict]:
    rows = []
    with path.open(encoding="utf-8") as f:
        for line in f:
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            text = (r.get("text") or "").strip()
            if len(text) < 60:
                continue
            title = r.get("meeting_id") or path.stem
            if r.get("duration"):
                title += f", {r['duration']}"
            if r.get("start"):
                title += f", {r['start']}"
            rows.append({
                "doc_id": r.get("meeting_id") or path.stem,
                "doc_title": title,
                "chunk_no": r.get("chunk_no"),
                "date_from": r.get("date"),
                "date_to": r.get("date"),
                "from_msg": r.get("start"),
                "to_msg": r.get("end"),
                "author": r.get("participants"),
                "participants": [r["participants"]] if r.get("participants") else [],
                "text": text,
                "fr_codes": ",".join(metadata.codes_in_text(text)),
                "ft_codes": "",
                "bp_code": None,
                "bp_name": None,
                "fr_title": None,
                "messages": 1,
                "acks": 0,
                "images": 0,
                "has_task": False,
                "source": "meeting",
                "origin": {"bitlink": "БИТ.Линк", "modeling_demo": "Демонстрация моделирования",
                           "qa": "Q&A по сквозному примеру"}.get(r.get("source"), "Встреча"),
                "record_url": r.get("record_url"),
            })
    return rows


def load_project(path: Path) -> list[dict]:
    """Доработки проекта: реестр ЧТЗ (объекты) и отчёт сравнения конфигураций.

    Коды разделяются строго: `chtz` — код ЧТЗ (МВА06), `fr_codes` — коды ФР (СКЛ03),
    которых у одного ЧТЗ может быть несколько.
    """
    rows = []
    with path.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            text = (r.get("text") or "").strip()
            if len(text) < 40:
                continue
            declared = list(r.get("fr_codes") or r.get("codes") or [])
            fr_list, ft_list = metadata.classify([str(c) for c in declared])
            chtz = (r.get("chtz") or "").strip() or None
            if chtz and chtz in fr_list:
                fr_list = [c for c in fr_list if c != chtz]
            rows.append({
                "doc_id": r.get("doc_id") or f"{path.stem}_{len(rows)}",
                "doc_title": (r.get("doc_title") or text[:80])[:150],
                "subject": (r.get("subject") or r.get("doc_title") or "")[:200],
                "text": text,
                "chtz": chtz,
                "fr_codes": ",".join(fr_list),
                "ft_codes": ",".join(ft_list),
                "bp_code": None, "bp_name": None, "fr_title": None,
                "author": None, "participants": [],
                "date_from": None, "date_to": None,
                "from_msg": None, "to_msg": None,
                "messages": 1, "acks": 0, "images": 0, "has_task": False,
                "url": r.get("url"),
                "origin": (r.get("origin")
                           or f"Доработки {project_config.project_key() or 'проекта'}"),
                "source": "project",
                "object": r.get("object"),
                "mark": r.get("mark"),
                "tz_marks": r.get("tz_marks"),
            })
    return rows


def _load_mail_ids() -> dict[str, str]:
    """message_id -> EWS ItemId (из kb/fetch_mail_ids.py): для прямой ссылки в OWA."""
    path = config.KB_DIR / "mail_ids.json"
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("ids") or {}
    except ValueError:
        return {}


def _is_customer(sender: str) -> bool:
    """Письмо от заказчика: домен отправителя из профиля (sources.mail.customer_domains)."""
    s = (sender or "").lower()
    return any(d and d in s for d in _CUSTOMER_DOMAINS)


def load_mail(path: Path) -> list[dict]:
    item_ids = _load_mail_ids()
    items = []
    rows = []
    with path.open(encoding="utf-8") as f:
        for line in f:
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    # темы, встречающиеся больше одного раза: хвост цитат по ним уже есть в корпусе
    counts = Counter(mail_clean.norm_subject(r.get("subject")) for r in rows)
    corpus_subjects = {s for s, n in counts.items() if n > 1 and s}
    if True:
        for r in rows:
            raw_text = (r.get("text") or "").strip()
            text = mail_clean.clean_mail_text(raw_text, r.get("subject") or "",
                                              corpus_subjects=corpus_subjects)
            if len(text) < mail_clean.MIN_TEXT:
                continue
            sender = r.get("sender") or ""
            items.append({
                "doc_id": r.get("message_id") or f"{path.stem}_{len(items)}",
                "doc_title": (r.get("subject") or "письмо").strip()[:120],
                # отдельные поля переписки (раньше терялись на этапе эпизодов)
                "subject": (r.get("subject") or "").strip()[:200],
                "sender": sender,
                "sender_name": r.get("sender_name"),
                "to": list(r.get("to") or []),
                "cc": list(r.get("cc") or []),
                "folder": r.get("folder"),
                "conversation_id": r.get("conversation_id"),
                "date_from": r.get("date"),
                "date_to": r.get("date"),
                "from_msg": None,
                "to_msg": None,
                "author": sender,
                "participants": [sender] + list(r.get("to") or []),   # все получатели, не первые 3
                # вложения — только метаданные (имя/размер): нужны карточке источника,
                # иначе на вопрос «что прислали вложением» база отвечать не может
                "attachments": list(r.get("attachments") or []),
                # метка проекта: выдача по умолчанию — только основной проект, остальное по срезу
                "project": projects.project_for(r, "email"),
                "text": text,
                "fr_codes": ",".join(metadata.codes_in_text(text)),
                "ft_codes": "",
                "bp_code": None,
                "bp_name": None,
                "fr_title": None,
                "messages": 1,
                "acks": 0,
                "images": 0,
                "has_task": False,
                "url": mail_url.message_url(
                    {**r, "entry_id": r.get("entry_id") or item_ids.get(str(r.get("message_id") or ""))}
                    if item_ids else r),
                "forward_of": mail_clean.forward_info(raw_text, r.get("subject") or ""),
                "source": "email",
                # «внутренняя/заказчик» по домену отправителя врёт для исходящих: у письма
                # заказчику отправитель — наш же домен. Для SENT направление задаёт папка.
                "origin": ("Почта (исходящее)" if (r.get("folder") or "").upper() == "SENT"
                           else "Почта (заказчик)" if _is_customer(sender)
                           else "Почта (внутренняя)"),
            })
    return items


def load_confluence(path: Path, chunk_chars: int = 1800) -> list[dict]:
    """Страницы Confluence: режем на фрагменты, сохраняем ссылку на страницу."""
    rows = []
    with path.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            text = (r.get("text") or "").strip()
            if len(text) < 80:
                continue
            title = (r.get("title") or "страница Confluence").strip()
            ancestors = r.get("ancestors") or []
            if ancestors:
                title = " / ".join([str(a.get("title") or a) if isinstance(a, dict) else str(a)
                                    for a in ancestors[-2:]] + [title])
            pieces = [text[i:i + chunk_chars] for i in range(0, len(text), chunk_chars)]
            for i, piece in enumerate(pieces):
                rows.append({
                    "doc_id": str(r.get("page_id")),
                    "doc_title": title[:180],
                    "date_from": r.get("updated"),
                    "date_to": r.get("updated"),
                    "from_msg": None,
                    "to_msg": None,
                    "author": r.get("author"),
                    "participants": [r["author"]] if r.get("author") else [],
                    "text": piece,
                    "chunk_no": i,
                    "fr_codes": ",".join(metadata.codes_in_text(piece)),
                    "ft_codes": "",
                    "bp_code": None,
                    "bp_name": None,
                    "fr_title": None,
                    "messages": 1,
                    "acks": 0,
                    "images": 0,
                    "has_task": False,
                    "source": "confluence",
                    "origin": "Confluence",
                    "url": r.get("url"),
                })
    return rows


def load_docs(path: Path) -> list[dict]:
    """Локальные документы (raw/docs/*.jsonl): каждый фрагмент уже нарезан ингестом."""
    rows = []
    with path.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            text = (r.get("text") or "").strip()
            if len(text) < 40:
                continue
            title = (r.get("doc_title") or r.get("file") or "документ").strip()
            rows.append({
                "doc_id": str(r.get("doc_id") or r.get("file") or ""),
                "doc_title": title[:180],
                "date_from": r.get("date"),
                "date_to": r.get("date"),
                "from_msg": None,
                "to_msg": None,
                "author": r.get("author"),
                "participants": [r["author"]] if r.get("author") else [],
                "text": text,
                "chunk_no": r.get("chunk"),
                "fr_codes": ",".join(metadata.codes_in_text(text)),
                "ft_codes": "",
                "bp_code": None,
                "bp_name": None,
                "fr_title": None,
                "messages": 1,
                "acks": 0,
                "images": 0,
                "has_task": False,
                "source": "doc",
                "origin": "Документ",
                "url": r.get("url"),
                "file": r.get("file"),
                "page": r.get("page"),
            })
    return rows


def load_xlsx(path: Path) -> list[dict]:
    """Фрагменты Excel (шаблоны, выгрузки, реестры)."""
    rows = []
    with path.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            text = (r.get("text") or "").strip()
            if len(text) < 80:
                continue
            rows.append({
                "doc_id": r.get("doc_id"),
                "doc_title": (r.get("doc_title") or path.stem)[:180],
                "date_from": r.get("date_from"),
                "date_to": r.get("date_from"),
                "from_msg": None,
                "to_msg": None,
                "author": None,
                "participants": [],
                "text": text,
                "chunk_no": r.get("chunk_no") or 0,
                "fr_codes": r.get("fr_codes") or "",
                "ft_codes": r.get("ft_codes") or "",
                "chtz": r.get("chtz"),
                "bp_code": None,
                "bp_name": None,
                "fr_title": None,
                "messages": 1,
                "acks": 0,
                "images": 0,
                "has_task": False,
                "source": "xlsx",
                "origin": r.get("origin") or "Excel",
                "file": r.get("file"),
            })
    return rows


def load_pmi(path: Path) -> list[dict]:
    """Фрагменты ПМИ (сквозной пример): строка листа = фрагмент, отдельный корпус source='pmi'."""
    rows = []
    with path.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            text = (r.get("text") or "").strip()
            if len(text) < 60:
                continue
            rows.append({
                "doc_id": r.get("doc_id"),
                "doc_title": (r.get("doc_title") or path.stem)[:180],
                "date_from": r.get("date_from"),
                "date_to": r.get("date_from"),
                "from_msg": None,
                "to_msg": None,
                "author": None,
                "participants": [],
                "text": text,
                "chunk_no": r.get("chunk_no") or 0,
                "fr_codes": r.get("fr_codes") or "",
                "ft_codes": r.get("ft_codes") or "",
                "chtz": r.get("chtz"),
                "bp_code": None,
                "bp_name": None,
                "fr_title": None,
                "messages": 1,
                "acks": 0,
                "images": 0,
                "has_task": False,
                "source": "pmi",
                "origin": r.get("origin") or "ПМИ (сквозной пример)",
                "file": r.get("file"),
                "sheet": r.get("sheet"),
                "step": r.get("step"),
            })
    return rows


def dedup(episodes: list[dict]) -> list[dict]:
    seen, out = set(), []
    for e in episodes:
        key = (e["doc_id"], e.get("chunk_no"), e["from_msg"], e["to_msg"])
        if key in seen:
            continue
        seen.add(key)
        out.append(e)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="make_episodes")
    ap.add_argument("--out", default=str(config.KB_DIR / "episodes_all.json"))
    ap.add_argument("--telegram", action="store_true", default=True)
    ap.add_argument("--meetings", action="store_true", default=True)
    ap.add_argument("--meetings-limit", type=int, default=0,
                    help="ограничить число фрагментов встреч (0 — все)")
    ap.add_argument("--mail", action="store_true", default=True)
    ap.add_argument("--mail-limit", type=int, default=0)
    ap.add_argument("--confluence", action="store_true", default=True)
    ap.add_argument("--confluence-limit", type=int, default=0)
    ap.add_argument("--xlsx", action="store_true", default=True)
    ap.add_argument("--pmi", action="store_true", default=True)
    args = ap.parse_args(argv)

    episodes: list[dict] = []
    if args.telegram:
        tg_dir = RAW / "telegram"
        files = sorted(tg_dir.glob("*.jsonl")) + sorted(tg_dir.glob("dm/*.jsonl"))
        for path in files:
            msgs = load_telegram(path)
            if not msgs:
                continue
            title = path.stem.replace("_", " ")
            eps, st = build_episodes(msgs, chat_title=title)
            for e in eps:
                e["origin"] = "Telegram"
                e["source"] = "chat"
            episodes.extend(eps)
            print(f"{path.name}: сообщений {len(msgs)}, эпизодов {len(eps)}, "
                  f"отброшено {st['dropped']}")

    me_dir = RAW / "meetings"
    if args.meetings:
        for path in sorted(me_dir.glob("*.jsonl")):
            rows = load_meetings(path)
            if args.meetings_limit:
                rows = rows[: args.meetings_limit]
            episodes.extend(rows)
            print(f"{path.name}: {len(rows)} фрагментов встреч")

    mail_dir = RAW / "mail"
    if args.mail and mail_dir.exists():
        for path in sorted(mail_dir.glob("*.jsonl")):
            rows = load_mail(path)
            if args.mail_limit:
                rows = rows[: args.mail_limit]
            episodes.extend(rows)
            print(f"{path.name}: {len(rows)} писем")

    conf_dir = RAW / "confluence"
    if args.confluence and conf_dir.exists():
        for path in sorted(conf_dir.glob("*.jsonl")):
            rows = load_confluence(path)
            if args.confluence_limit:
                rows = rows[:args.confluence_limit]
            episodes.extend(rows)
            print(f"{path.name}: {len(rows)} фрагментов Confluence")

    xlsx_dir = RAW / "xlsx"
    if getattr(args, "xlsx", True) and xlsx_dir.exists():
        total = 0
        for path in sorted(xlsx_dir.glob("*.jsonl")):
            rows = load_xlsx(path)
            episodes.extend(rows)
            total += len(rows)
        print(f"Excel: {total} фрагментов из {len(list(xlsx_dir.glob('*.jsonl')))} книг")

    pmi_dir = RAW / "pmi"
    if getattr(args, "pmi", True) and pmi_dir.exists():
        total_m = 0
        for path in sorted(pmi_dir.glob("*.jsonl")):
            rows = load_pmi(path)
            episodes.extend(rows)
            total_m += len(rows)
            print(f"{path.name}: {len(rows)} фрагментов ПМИ")
        if total_m:
            print(f"ПМИ: {total_m} фрагментов")

    project_dir = RAW / "project"
    if project_dir.exists():
        total_p = 0
        for path in sorted(project_dir.glob("*.jsonl")):
            rows = load_project(path)
            episodes.extend(rows)
            total_p += len(rows)
            print(f"{path.name}: {len(rows)} записей доработок")
        if total_p:
            print(f"Доработки проекта: {total_p} записей")

    docs_dir = RAW / "docs"
    if docs_dir.exists():
        total_d = 0
        for path in sorted(docs_dir.glob("*.jsonl")):
            rows = load_docs(path)
            episodes.extend(rows)
            total_d += len(rows)
        if total_d:
            print(f"Документы: {total_d} фрагментов из {len(list(docs_dir.glob('*.jsonl')))} файлов")

    episodes = dedup(episodes)
    # метка проекта — каждому фрагменту, а не только письмам: в базе появятся другие проекты,
    # и выдача по умолчанию (config.DEFAULT_PROJECT) должна отсекать чужие проекты
    for e in episodes:
        if not e.get("project"):
            e["project"] = projects.project_for(e, e.get("source"))
    config.KB_DIR.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(episodes, ensure_ascii=False, indent=1), encoding="utf-8")
    total = sum(len(e["text"]) for e in episodes)
    print(f"\nвсего эпизодов: {len(episodes)}, символов {total:,}, "
          f"средний {total // max(1, len(episodes))} -> {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
