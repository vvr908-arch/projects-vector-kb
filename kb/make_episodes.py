"""Сборка эпизодов из сырых JSONL (Telegram, почта, Confluence) в единый файл индекса.

Правила фильтра — те же, что в ingest_chat: отбрасывается только полностью
бессмысленный эпизод; подтверждения и изображения внутри содержательного эпизода живут.
"""
from __future__ import annotations

import argparse
import json
import re
from collections import Counter
from datetime import datetime
from pathlib import Path

from . import config, mail_clean, mail_url, metadata, project_config, projects
from .ingest_chat import build_episodes

RAW = config.KB_DIR / "raw"


def _media_mark(media, name: str) -> str:
    """Метка вложения для текста эпизода: имя файла важнее типа.

    Telegram отдаёт `media` («document», «photo», …) и `media_name`. Раньше любой
    файл без подписи превращался в «[изображение]», и имя терялось — по выдаче нельзя
    было понять, что в чате присылали «ТЗ.xlsx». Теперь на месте вложения стоит
    «[файл ТЗ.xlsx]», а имя сохраняется ещё и в метаданных эпизода.
    """
    low = str(media or "").lower()
    if not low:
        return ""
    if "sticker" in low:
        return "[стикер]"
    if "document" in low:
        return f"[файл {name}]" if name else "[файл]"
    if "video" in low:
        return f"[видео {name}]" if name else "[видео]"
    if "voice" in low:
        return "[голосовое]"
    if "audio" in low:
        return f"[аудио {name}]" if name else "[аудио]"
    return "[изображение]"


def load_telegram(path: Path, names: dict | None = None) -> list[dict]:
    """Сообщения чата. `names` — общий индекс author_id → имя по всем чатам:
    пересланное сообщение часто приходит из другого чата, и без индекса автор
    остаётся безымянным числом."""
    raw: list[dict] = []
    with path.open(encoding="utf-8") as f:
        for line in f:
            try:
                raw.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    # индексы нужны для контекста: ответ ссылается на сообщение, пересылка — на автора
    by_id = {str(r.get("message_id")): r for r in raw if r.get("message_id")}
    name_by_uid = {str(r.get("author_id")): (r.get("author") or "")
                   for r in raw if r.get("author_id") and r.get("author")}
    if names:
        for uid, name in names.items():
            if name and not name_by_uid.get(str(uid)):
                name_by_uid[str(uid)] = name
    msgs = []
    for r in raw:
        try:
            dt = datetime.fromisoformat(r["date"])
        except (KeyError, TypeError, ValueError):
            continue
        text = (r.get("text") or "").strip()
        media = r.get("media")
        name = (r.get("media_name") or "").strip()
        mark = _media_mark(media, name)
        if mark:
            # вложение не выбрасываем: на его месте остаётся метка с именем файла,
            # иначе из диалога пропадает факт «здесь прислали X.xlsx»
            text = f"{mark} {text}".strip() if text else mark
        reply_to = str(r.get("reply_to") or "").strip()
        reply_author = reply_text = ""
        if reply_to and reply_to.lower() != "none":
            src = by_id.get(reply_to)
            if src is not None:
                reply_author = (src.get("author") or "")
                reply_text = (src.get("text") or "").strip()[:400]
            elif not reply_to.isdigit():
                reply_text = reply_to[:400]          # экспорт положил сам текст цитаты
        fwd_from = str(r.get("forward_from") or "").strip()
        forward_author = ""
        if fwd_from and fwd_from.lower() != "none":
            forward_author = name_by_uid.get(fwd_from) or (r.get("forward_from_name") or "")
            if not forward_author:
                forward_author = f"id {fwd_from}"
        msgs.append({"id": r.get("message_id"), "date": dt,
                     "author": r.get("author") or "", "author_id": r.get("author_id"),
                     "text": text, "media": media, "media_name": name,
                     "reply_author": reply_author, "reply_text": reply_text,
                     "forward_author": forward_author,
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
            origin = {"bitlink": "БИТ.Линк", "modeling_demo": "Демонстрация моделирования",
                      "qa": "Q&A по сквозному примеру"}.get(r.get("source"), "Встреча")
            # шапка в тексте: транскрипт идёт без спикеров и без даты, поэтому без неё
            # фрагмент не отвечает, какая это встреча и когда она была
            head = [origin]
            if r.get("date"):
                head.append(str(r["date"]))
            if r.get("duration"):
                head.append(str(r["duration"]))
            if r.get("participants"):
                head.append(str(r["participants"]))
            text = f"[{' · '.join(head)}]\n{text}"
            rows.append({
                "doc_id": r.get("meeting_id") or path.stem,
                "doc_title": title,
                "chunk_no": r.get("chunk_no"),
                "date_from": r.get("date"),
                "date_to": r.get("date"),
                "date_source": r.get("date_source"),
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


def _customer_domains() -> tuple[str, ...]:
    """Домены заказчика из профиля (`sources.mail.customer_domains`), как в ingest_mail.

    Раньше здесь стояла глобальная `_CUSTOMER_DOMAINS`, которую при переносе проектных
    значений в профиль удалили, а обращение оставили: `NameError` валил ВЕСЬ шаг эпизодов,
    и `episodes_all.json` молча не обновлялся (ночная сборка работала по файлу от 15.11).
    """
    conf = project_config.get("sources.mail") or {}
    return tuple(str(d).lower() for d in (conf.get("customer_domains") or ()) if d)


def _is_customer(sender: str) -> bool:
    """Письмо от заказчика: домен отправителя из профиля (sources.mail.customer_domains)."""
    s = (sender or "").lower()
    return any(d in s for d in _customer_domains())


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


_DATE_RX = (
    (re.compile(r"^\s*(\d{1,2})[._](\d{2})[._](\d{4})(?!\d)"), "dmy"),
    (re.compile(r"^\s*(\d{4})-(\d{2})-(\d{2})(?!\d)"), "ymd"),
    (re.compile(r"^\s*(\d{1,2})[._](\d{2})[._](\d{2})(?!\d)"), "dmy2"),
)


def date_from_title(title: str) -> str | None:
    """Дата из заголовка страницы: «01.04.2026 Сбор требований…» → 2026-04-01."""
    t = (title or "").strip()
    for rx, kind in _DATE_RX:
        m = rx.match(t)
        if not m:
            continue
        try:
            if kind == "ymd":
                year, month, day = (int(x) for x in m.groups())
            else:
                day, month, year = (int(x) for x in m.groups())
                if kind == "dmy2":
                    year += 2000
            return datetime(year, month, day).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def _ancestor_titles(row: dict) -> list[str]:
    """Цепочка предков страницы: строки (старый формат) или {id,title} (новый)."""
    out = []
    for a in row.get("ancestors") or []:
        title = a.get("title") if isinstance(a, dict) else a
        title = str(title or "").strip()
        if title:
            out.append(title)
    return out


# колонки-номера не несут смысла в тексте фрагмента — их место в конце перечня значений
_NUM_COL_RX = re.compile(r"^\s*(№|n|no|п/п|номер|#)\s*\.?\s*$", re.I)
# колонка «Дата», где вместо числа стоит только время: дата задана строкой блока выше
_TIME_RX = re.compile(r"^\s*\d{1,2}:\d{2}(\s*(и|,|;)\s*\d{1,2}:\d{2})*\s*$")


def _table_plan(cfg: dict, tables: list[dict], text_len: int = 0) -> list[dict] | None:
    """Решение «большая таблица»: какие таблицы резать построчно (реестр) или None.

    Реестр отличается от документа ДЛИНОЙ таблицы, а не оформлением: 254 записи
    «Дата | Тема | Протокол» — реестр, а ЧТЗ-страница с 20 строками — документ, где
    таблица держит структуру разделов, и построчная резка её ломает. Порог по строкам
    (`min_rows`, по умолчанию 40) на этом корпусе отделяет одно от другого: реестров
    с ≥40 строк 15, самая большая ЧТЗ-страница — 38 строк.
    """
    if not tables or cfg.get("enabled", True) is False:
        return None
    min_rows = int(cfg.get("min_rows", 40))
    min_cols = int(cfg.get("min_cols", 2))
    min_share = float(cfg.get("min_share", 0.5))
    big = [t for t in tables
           if len(t.get("rows") or []) >= min_rows
           and max((len(r) for r in t.get("rows") or []), default=0) >= min_cols]
    if not big:
        return None
    total_rows = sum(len(t.get("rows") or []) for t in big)
    if total_rows < min_rows:
        return None
    table_chars = sum(len(" · ".join(cell for cell in row))
                      for t in big for row in t.get("rows") or [])
    if text_len and table_chars < min_share * text_len:
        return None
    return big


def _row_line(row: list[str], header: list[str], links: dict, link_texts: dict,
              row_no: int) -> tuple[str, dict[str, str], list[dict], str, str]:
    """Строка реестра → текст фрагмента, ссылки, подписи, ключ строки и дата.

    Текст подписан заголовками колонок («Дата: … · Тема встречи: … · Видео: …»):
    так фрагмент читается как строка таблицы, и по нему ищется «протокол 88»
    или «внешняя встреча». Пустая ячейка со ссылкой остаётся в тексте как «ссылка»,
    но её адрес и подпись уходят в `meta.links` — иначе видео и транскрибации
    терялись бы вместе с пустым текстом ячейки.
    """
    values: list[tuple[str, str]] = []
    urls: dict[str, str] = {}
    picked: list[dict] = []
    for i, cell in enumerate(row):
        value = (cell or "").strip()
        name = (header[i] if i < len(header) else "").strip() or f"колонка {i + 1}"
        raw_urls = links.get(f"{row_no}:{i}") or []
        raw_texts = link_texts.get(f"{row_no}:{i}") or []
        if isinstance(raw_urls, str):          # старый формат выгрузки: строка, не список
            raw_urls, raw_texts = [raw_urls], [""]
        for n, url in enumerate(raw_urls):
            if not url:
                continue
            caption = (raw_texts[n] if n < len(raw_texts) else "") or value
            picked.append({"url": url,
                           "text": (f"{name}: {caption}" if caption else name)[:200]})
        if raw_urls:
            urls[name] = raw_urls[0]
        if not value and not raw_urls:
            continue
        values.append((name, value or "ссылка"))
    # служебный номер строки — в конец: он не должен становиться началом эмбеддинга
    plain = [(n, v) for n, v in values if not _NUM_COL_RX.match(n)]
    numbers = [(n, v) for n, v in values if _NUM_COL_RX.match(n)]
    text = " · ".join(f"{n}: {v}" for n, v in plain + numbers)
    key = " — ".join(v for _n, v in plain[:2])[:120]
    date = ""
    for name, value in values:
        if "дат" in name.lower():
            date = date_from_title(value) or ""
            if date:
                break
    if not date:
        # колонки «Дата» может не быть вовсе (вторая таблица реестра), а дата лежит
        # в первом значении строки или в заголовке темы — берём её оттуда
        for _name, value in values:
            date = date_from_title(value) or ""
            if date:
                break
    return text, urls, picked, key, date


def _table_episodes(rec: dict, plan: list[dict], *, space_key: str, space_name: str,
                    section_path: list[str], text_outside: str,
                    chunk_chars: int) -> list[dict]:
    """Реестр → по одному фрагменту на строку (1 строка = 1 чанк).

    Источник — ОТДЕЛЬНЫЙ на страницу (`confluence:<SPACE>:<page_id>`): у такой страницы
    своя единица поиска (запись реестра), и в дереве это отдельный корпус, как и просили.
    `doc_id` остаётся page_id, `chunk_no` — сквозной номер фрагмента, `row` — номер строки.
    """
    page_id = str(rec.get("page_id"))
    title = (rec.get("title") or "страница Confluence").strip()
    source = f"confluence:{space_key}:{page_id}"
    origin = f"Confluence · {space_name} · {title} (таблица)"
    updated = rec.get("updated")
    out: list[dict] = []
    no = 0

    def mk(text: str, *, chunk_no: int, row: int | None, table: int | None,
           header: list[str], urls: dict[str, str], date: str, key: str,
           links: list[dict] | None = None) -> dict:
        doc_title = (f"{title} / {key}"[:180] if key
                     else f"{title} / вводный текст" if row is None
                     else f"{title} / строка {row}")
        head = " · ".join([*section_path, title]) if section_path else title
        if key:
            head = f"{head} · {key}"
        elif row is not None:
            head = f"{head} · строка {row}"
        return {
            "doc_id": page_id,
            "doc_title": doc_title,
            "date_from": date or None,
            "date_to": date or None,
            "date_source": "table" if date else None,
            "updated": updated,
            "from_msg": None,
            "to_msg": None,
            "author": rec.get("author"),
            "participants": [rec["author"]] if rec.get("author") else [],
            "text": f"[{head}]\n{text}",
            "chunk_no": chunk_no,
            "fr_codes": ",".join(metadata.codes_in_text(text)),
            "ft_codes": "",
            "bp_code": None,
            "bp_name": None,
            "fr_title": None,
            "messages": 1,
            "acks": 0,
            "images": 0,
            "has_task": False,
            "source": source,
            "origin": origin,
            "url": next(iter(urls.values()), None) or rec.get("url"),
            "space": space_key,
            "space_name": space_name,
            "page_id": page_id,
            "page_title": title,
            "section": section_path[0] if section_path else "",
            "section_path": section_path,
            "sections": " / ".join(section_path),
            "depth": len(section_path),
            "mode": "table",
            "table": table,
            "row": row,
            "header": header,
            "urls": urls or None,
            # гиперссылки строки: «Видео: файл.mp4», «Транскрибация: Ссылка» —
            # в карточке фрагмента это переход к записи/протоколу
            "links": links or None,
        }

    # вводный текст страницы (всё, что вне таблиц) — отдельными фрагментами в начале:
    # там обычно лежат пояснения и ссылка на диск с видео, и терять это нельзя
    outside = (text_outside or "").strip()
    if len(outside) >= 80:
        pieces = [outside[i:i + chunk_chars] for i in range(0, len(outside), chunk_chars)]
        for i, piece in enumerate(pieces):
            out.append(mk(piece, chunk_no=no, row=None, table=None, header=[], urls={},
                          date="", key=""))
            no += 1

    for tbl in plan:
        header = [str(h or "").strip() for h in (tbl.get("header") or [])]
        links = tbl.get("links") or {}
        link_texts = tbl.get("link_texts") or {}
        date_col = next((i for i, h in enumerate(header) if "дат" in h.lower()), None)
        # индексы строк в links считались по НЕПУСТЫМ строкам — идут ровно в этом порядке
        last_date = ""
        for r_i, row in enumerate(tbl.get("rows") or []):
            text, urls, picked, key, date = _row_line(row, header, links, link_texts, r_i)
            if len(text) < 8:
                continue
            # в реестре встреча за день разбита на строки, и дата стоит только у первой:
            # в остальных в колонке «Дата» лежит ВРЕМЯ начала. Без наследования такие
            # встречи выпадают из отбора по дате и в дереве висят без числа.
            if not date and last_date and date_col is not None:
                value = (row[date_col] if date_col < len(row) else "").strip()
                if _TIME_RX.match(value):
                    date = last_date
                    text = text.replace(f"Дата: {value}", f"Дата: {last_date} {value}", 1)
            if date:
                last_date = date
            out.append(mk(text, chunk_no=no, row=r_i + 1, table=tbl.get("index"),
                          header=header, urls=urls, date=date, key=key, links=picked))
            no += 1
    return out


def load_confluence(path: Path, chunk_chars: int = 1800) -> list[dict]:
    """Страницы Confluence: пространство → разделы → страница → фрагменты.

    Иерархия берётся из дерева страниц (`ancestors`), а не склеивается в заголовок:
    источник — пространство (`confluence:<KEY>`), `section` — раздел верхнего уровня
    под корнем пространства, `section_path` — полная цепочка разделов. Раньше
    `doc_title` собирался из двух последних предков, поэтому у глубоких страниц
    («Проект ERP / 3 этап / Реестр ТЗ / Отменено») корень и раздел терялись.

    Дата: для страниц разделов из `sources.confluence.date_from_title_sections`
    (по умолчанию «Видео Встреч») она берётся из ЗАГОЛОВКА («01.04.2026 Обсуждение…»),
    потому что `version.when` — дата последней правки, а не дата встречи: страница
    встречи 17.04.2025 правилась в июне 2026 и датировалась 2026-06-15.
    """
    conf = project_config.source("confluence") or {}
    title_sections = {str(s).strip().lower()
                      for s in (conf.get("date_from_title_sections") or ["Видео Встреч"])
                      if str(s).strip()}
    table_cfg = conf.get("table_pages") if isinstance(conf.get("table_pages"), dict) else {}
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
            space_key = str(r.get("space") or "confluence").strip()
            space_name = str(r.get("space_name") or conf.get("space_name")
                             or space_key).strip()
            title = (r.get("title") or "страница Confluence").strip()
            section_path = _ancestor_titles(r)
            # первый предок — корневая страница пространства, она же пространство:
            # как раздел не считается (иначе у всех страниц «раздел = имя проекта»)
            if section_path and section_path[0].strip().lower() == space_name.lower():
                section_path = section_path[1:]
            section = section_path[0] if section_path else ""

            updated = r.get("updated")
            date, date_source = updated, "version"
            if title_sections & {p.strip().lower() for p in section_path}:
                from_title = date_from_title(title)
                if from_title:
                    date, date_source = from_title, "title"

            doc_title = " / ".join(section_path + [title])[:180]
            plan = _table_plan(table_cfg, r.get("tables") or [], len(text))
            if plan:
                # реестр: одна запись = один фрагмент, отдельный источник на страницу
                rows.extend(_table_episodes(
                    r, plan, space_key=space_key, space_name=space_name,
                    section_path=section_path,
                    text_outside=str(r.get("text_outside") or ""),
                    chunk_chars=chunk_chars))
                continue
            # страница-список (таблица без прозы: «Концепция по НСИ», «Участники проекта»):
            # `plain` склеивает ячейки в кашу и теряет файлы строки, поэтому текст
            # собирается по строкам с именами колонок, а вложения — в ссылки
            extra_links: list[dict] | None = None
            tabs = r.get("tables") or []
            if tabs and len(str(r.get("text_outside") or "").strip()) < 200:
                from . import ingest_confluence as _conf
                ttext, tlinks = _conf.tables_to_text(tabs, r.get("attachments") or [],
                                                     chunk_chars)
                if len(ttext) >= max(80, len(text) // 2):
                    text, extra_links = ttext, (tlinks or None)
            pieces = [text[i:i + chunk_chars] for i in range(0, len(text), chunk_chars)]
            for i, piece in enumerate(pieces):
                # Заголовок страницы — в тексте КАЖДОГО фрагмента: без него эмбеддер не
                # понимает, о чём кусок («29.01.2026_Вопросы к ЧТЗ» живёт только в doc_title),
                # и поиск по названию страницы находил соседние встречи вместо нужной.
                head = (f"{doc_title} (часть {i + 1} из {len(pieces)})"
                        if len(pieces) > 1 else doc_title)
                body = f"{head}\n{piece}" if head else piece
                rows.append({
                    "doc_id": str(r.get("page_id")),
                    "doc_title": doc_title,
                    "date_from": date,
                    "date_to": date,
                    "date_source": date_source,
                    "updated": updated,
                    "from_msg": None,
                    "to_msg": None,
                    "author": r.get("author"),
                    "participants": [r["author"]] if r.get("author") else [],
                    "text": body,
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
                    "source": f"confluence:{space_key}",
                    "origin": f"Confluence · {space_name}",
                    "url": r.get("url"),
                    "space": space_key,
                    "space_name": space_name,
                    "page_id": str(r.get("page_id")),
                    "page_title": title,
                    "section": section,
                    "section_path": section_path,
                    "sections": " / ".join(section_path),
                    "depth": len(section_path),
                    # вложения страницы-списка: «Файл: Виды номенклатуры.xlsx»
                    "links": extra_links,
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


def load_master(path: Path) -> list[dict]:
    """Фрагменты мастер-файла: реестр ФР/ФТ отдельным корпусом source='master'.

    Разбор тот же, что у Excel (книга, листы, строчные записи реестра), но источник
    свой: мастер-файл фильтруется отдельно от остальных Excel-реестров, а коды
    из колонок «Код ФР»/«Код ФТ» остаются историческими (справочники не переписывают).
    """
    rows = load_xlsx(path)
    for r in rows:
        r["source"] = "master"
        r["origin"] = r.get("origin") or "Мастер-файл (реестр ФР/ФТ, история)"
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
    ap.add_argument("--master", action="store_true", default=True)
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

    master_dir = RAW / "master"
    if args.master and master_dir.exists():
        total_master = 0
        for path in sorted(master_dir.glob("*.jsonl")):
            rows = load_master(path)
            episodes.extend(rows)
            total_master += len(rows)
        if total_master:
            print(f"Мастер-файл: {total_master} фрагментов")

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
