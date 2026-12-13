# -*- coding: utf-8 -*-
"""TUI-чат по локальной базе знаний проекта (запрос → ответ, без Telegram).

Запуск:  python -m kb.tui        (или ярлык «Поиск по базе» на рабочем столе)

Работает и без интернета: эмбеддинги считает локальная bge-m3 (ONNX, CPU), индекс и
полнотекстовый поиск — локальный kb.sqlite. Без сети недоступен только синтез ответа
большой моделью: тогда показываются найденные фрагменты как есть (или сразу /offline).
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path

from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel
from rich.rule import Rule
from rich.table import Table
from rich.text import Text

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from kb import ask as ask_mod  # noqa: E402
from kb import (code_objects, config, config_meta, dialog_context, doc_attrs,  # noqa: E402
                fr_card, links, project_config, scopes, search, store)
from kb import abbrev  # noqa: E402
from kb.aliases import apply_alias  # noqa: E402

import threading

con_out = Console()
HISTORY: list[dict] = []
OFFLINE = True           # старт в режиме «только поиск»: модель вызывает /анализ, а не каждый вопрос
K = 6
SCOPE: dict | None = None   # срез поиска (/scope чтз): None — вся база

# последняя выдача: нужна, чтобы /c N показал полный текст фрагмента, а не первые 600 символов
LAST_HITS: list[dict] = []
LAST_GROUPS: list[dict] = []
LAST_QUERY = ""

# Следующая порция выдачи готовится ФОНОМ, пока пользователь читает текущие 6: выдача
# остаётся узкой, но дочитать её до конца можно в один шаг (/дальше), без перезапроса.
NEXT_HITS: list[dict] = []
NEXT_QUERY = ""
NEXT_THREAD: threading.Thread | None = None
NEXT_LOCK = threading.Lock()
CHUNK_PAGE = 6000        # символов на один экран /c: больше — режется на страницы с продолжением

HELP = """[bold]Команды[/bold]
  [cyan]/fr КОД[/cyan]      карточка требования: ФТ → ФР → ЧТЗ → обсуждения
  [cyan]/obj КОД[/cyan]     ПОЛНЫЙ список объектов по коду ФР/ЧТЗ
  [cyan]/where КОД[/cyan]   где в интерфейсе: расположение, наименование отчёта
  [cyan]/find текст[/cyan]  только фрагменты, без синтеза ответа
  [cyan]/мета Имя[/cyan]    реквизиты объекта конфигурации: имя · тип · [нетиповой] · ЧТЗ
                [cyan]/мета РеализацияТоваровУслуг --тч Товары[/cyan] — состав ТЧ
  [cyan]/req часть[/cyan]   у каких объектов есть реквизит с таким именем
  [cyan]/scope[/cyan]       срез поиска: список · [cyan]/scope чтз[/cyan] · [cyan]/scope переписка[/cyan] ·
                [cyan]/scope почта-отправленные[/cyan] · [cyan]/scope мастер[/cyan] · [cyan]/scope всё[/cyan]
  [cyan]/анализ[/cyan]      разобрать моделью ПОСЛЕДНЮЮ выдачу (поиск не повторяется)
                можно с уточнением: [cyan]/анализ выдели сроки и ответственных[/cyan]
  [cyan]/исследование ВОПРОС[/cyan]  исследование темы: план из нескольких поисков,
                ответ по разделам и что в базе не нашлось (2–3 вызова модели)
  [cyan]/c[/cyan]           список фрагментов последней выдачи (номера, размер, начало)
  [cyan]/c N[/cyan]         ПОЛНЫЙ текст фрагмента N (можно с позиции: [cyan]/c N 1500[/cyan])
                [cyan]/c N+[/cyan] — следующий чанк документа, [cyan]/c N-[/cyan] — предыдущий,
                [cyan]/c N*[/cyan] — весь раздел (все части)
  [cyan]/c SN[/cyan]        полный текст всех фрагментов источника SN из ответа
  [cyan]/шире [X][/cyan]    перезапрос последнего вопроса с запасом (X по умолчанию 15):
                показывает фрагменты, которых в выдаче не было
  [cyan]/дальше[/cyan]      следующая порция той же выдачи: считается в фоне, пока читаешь
                текущую; источники первой порции во вторую не повторяются
  [cyan]/id N[/cyan]        открыть чанк по абсолютному id из базы (не по номеру в выдаче)
  [cyan]/open N|КОД[/cyan]  открыть исходный документ фрагмента (Word/Excel/PDF) или ЧТЗ по коду;
                в просмотре чанка — клавиша [cyan]О[/cyan]
  [cyan]/чанки КОД[/cyan]   все слои ЧТЗ: сводная карточка, кэш метаданных, разделы
                текста (id + число фрагментов), переписка (синоним: /chunks)
  [cyan]/чанк[/cyan]        то же, что /c (синоним: /chunk, /текст)
  [cyan]/offline[/cyan]     режим «только поиск» (стоит по умолчанию)
  [cyan]/page[/cyan]        выдача по одному фрагменту: Enter — дальше, [cyan]f[/cyan] — полный текст,
                [cyan]a[/cyan] — все сразу, [cyan]q[/cyan] — стоп
  [cyan]/online[/cyan]      авто-ответ модели на каждый вопрос (без /анализ)
  [cyan]/cls[/cyan]         очистить экран
  [cyan]/help[/cyan]        эта справка
  [cyan]/q[/cyan]           выход

Обычный текст — вопрос по базе. Коды ФР/ФТ/ЧТЗ (например СЕБ18) можно писать прямо в вопросе.
В выдаче фрагменты показываются частично; полный текст — /c по номеру фрагмента или источника (S1…).
"""


URL_RE = re.compile(r"https?://\S+")


def print_links(links: list[tuple[str, str]], title: str = "Ссылки") -> None:
    """Ссылки отдельными строками: без переноса по символам, кликабельные (OSC-8).

    Разрыв URL по символам ломает и клик, и копирование, поэтому здесь no_wrap=True:
    длинная ссылка обрезается по краю терминала с «…», но остаётся цельной гиперссылкой.
    """
    uniq: list[tuple[str, str]] = []
    seen = set()
    for label, url in links:
        if not url or url in seen:
            continue
        seen.add(url)
        uniq.append((label, url))
    if not uniq:
        return
    body = Text(no_wrap=True, overflow="ellipsis")   # no_wrap — на объекте, не в append()
    for i, (label, url) in enumerate(uniq, 1):
        if i > 1:
            body.append("\n")
        body.append(f"{i}. {label}: ", style="dim")
        body.append("↗ " + url, style=f"link {url}")
    con_out.print(Panel(body, border_style="blue", title=title, title_align="left"))


LINK_KINDS = {
    "page": "страница Confluence",
    "file": "вложение в Confluence",
    "chtz": "вложение ЧТЗ",
    "registry": "реестр ТЗ (страницы самой ЧТЗ нет)",
}
# для «живых» источников вид ссылки важнее типа хранилища
SOURCE_LINK_KINDS = {"email": "письмо", "meeting": "запись встречи", "chat": "сообщение"}


def _hit_link(con, hit: dict) -> Text | None:
    """Кликабельная строка-ссылка на первоисточник фрагмента (или None, если ссылки нет).

    В режиме без модели ссылка — единственный путь к первоисточнику, поэтому печатается
    прямо под фрагментом. Подмена «Реестром ТЗ» подписана явно: это не сама ЧТЗ.
    """
    url, kind = links.url_for_hit(con, hit)
    if not url:
        return None
    label = (SOURCE_LINK_KINDS.get(hit.get("source") or "")
             or LINK_KINDS.get(kind) or "источник")
    line = Text(no_wrap=True, overflow="ellipsis")
    line.append(f"↗ {label}: ", style="dim")
    line.append(url, style=f"link {url}")
    return line


def _hit_links(con, hits: list[dict], prefix: str = "") -> list[tuple[str, str]]:
    """Пары (метка, url) для print_links: только те фрагменты, у которых ссылка есть."""
    pairs: list[tuple[str, str]] = []
    for i, h in enumerate(hits, 1):
        url, _kind = links.url_for_hit(con, h)
        if url:
            pairs.append((f"{prefix}{i}", url))
    return pairs


def _hit_meta_line(h: dict) -> Text | None:
    """Строка метаданных источника под шапкой: у письма — кто, кому, когда, откуда.

    В шапке фрагмента печатается только тема, по ней нельзя понять, чьё это письмо и когда
    отправлено. Адресаты/дата лежали в `search.describe()`, но там они уходят в хвост подписи
    и обрезаются по длине — на экране письмо выглядело «безымянным».
    """
    if (h.get("source") or "") != "email":
        return None
    try:
        meta = json.loads(h.get("meta_json") or "{}")
    except (TypeError, ValueError):
        meta = {}
    parts: list[str] = []
    name = str(meta.get("sender_name") or "").strip()
    addr = str(h.get("author") or meta.get("sender") or "").strip()
    if name and addr:
        parts.append(f"от: {name} <{addr}>")
    elif name or addr:
        parts.append(f"от: {name or addr}")
    when = str(meta.get("date_from") or "")[:16].replace("T", " ")
    if when:
        parts.append(when)
    to = [str(x) for x in (meta.get("to") or []) if x]
    if to:
        shown = ", ".join(to[:2]) + (f" и ещё {len(to) - 2}" if len(to) > 2 else "")
        parts.append(f"кому: {shown}")
    cc = [str(x) for x in (meta.get("cc") or []) if x]
    if cc:
        shown = ", ".join(cc[:2]) + (f" и ещё {len(cc) - 2}" if len(cc) > 2 else "")
        parts.append(f"копия: {shown}")
    if h.get("origin"):
        parts.append(str(h["origin"]))
    if not parts:
        return None
    return Text(" · ".join(parts), style="dim")


def _print_hit_link(hit: dict, fallback_url: str = "", title: str = "Ссылка на источник") -> None:
    """Ссылка на первоисточник одного фрагмента (для /c N и /c SN)."""
    con = None
    url = fallback_url
    try:
        con = store.connect()
        url = url or (links.url_for_hit(con, hit)[0] or "")
    except Exception:
        pass
    finally:
        if con is not None:
            con.close()
    if url:
        print_links([("источник", url)], title=title)


def _query_words(query: str) -> list[str]:
    """Значимые слова последнего вопроса — для подсветки внутри полного фрагмента."""
    words = [w for w in re.split(r"[^0-9A-Za-zА-Яа-яЁё_]+", query or "") if len(w) >= 4]
    return list(dict.fromkeys(w.lower() for w in words))


def _highlight(text: str, words: list[str]) -> Text:
    """Текст как rich-Text с подсветкой слов вопроса: так искомое место видно без чтения всего чанка."""
    body = Text(overflow="fold")
    if not text:
        return body
    if not words:
        body.append(text)
        return body
    pattern = re.compile("|".join(re.escape(w) for w in sorted(words, key=len, reverse=True)),
                         re.IGNORECASE)
    pos = 0
    for m in pattern.finditer(text):
        if m.start() > pos:
            body.append(text[pos:m.start()])
        body.append(m.group(0), style="reverse bold")
        pos = m.end()
    body.append(text[pos:])
    return body


def _render_blocks(blocks: list[tuple[str, str]], *, title: str, cont_cmd: str,
                   offset: int = 0) -> None:
    """Полный текст фрагментов одним окном [offset, offset+CHUNK_PAGE).

    Чанк в базе бывает длиннее экрана, а терминал прокрутку теряет при следующем вопросе,
    поэтому длинный текст режется на страницы с готовой командой продолжения.
    """
    blocks = [(name, text) for name, text in blocks if text]
    total = sum(len(text) for _, text in blocks)
    if not blocks or offset >= total:
        con_out.print(Text(f"текст закончился: всего {total} симв.", style="yellow"))
        return
    end = min(offset + CHUNK_PAGE, total)
    words = _query_words(LAST_QUERY)
    body = Text(overflow="fold")
    pos = 0
    shown = 0
    for name, text in blocks:
        b_start, b_end = pos, pos + len(text)
        pos = b_end
        if b_end <= offset or b_start >= end:
            continue
        if shown:
            body.append("\n")
        body.append(f"── {name} ──\n", style="dim")
        lo = max(0, offset - b_start)
        hi = min(len(text), end - b_start)
        body.append_text(_highlight(text[lo:hi], words))
        shown += 1
    con_out.print(Panel(body, border_style="cyan", title=title, title_align="left"))
    if end < total:
        con_out.print(Text(f"показаны символы {offset}–{end} из {total} · "
                           f"продолжить: {cont_cmd} {end}", style="dim"))


def _chunk_label(ch: dict, idx: int | None = None, total: int | None = None) -> str:
    parts = []
    if idx is not None:
        parts.append(f"фрагмент {idx}" + (f"/{total}" if total else ""))
    # абсолютный id в базе: по нему на чанк можно сослаться в переписке или задаче
    if ch.get("id") is not None:
        parts.append(f"id {ch['id']}")
    if ch.get("chunk_no") is not None:
        parts.append(f"чанк #{ch['chunk_no']}")
    if ch.get("page"):
        parts.append(f"стр. {ch['page']}")
    parts.append(f"{len((ch.get('text') or '').strip())} симв.")
    return " · ".join(parts)


def show_chunk_list() -> None:
    """Номера последней выдачи: по ним запрашивается полный текст."""
    if not LAST_HITS and not LAST_GROUPS:
        con_out.print(Text("нет последней выдачи: задайте вопрос или /find, затем /c N",
                           style="yellow"))
        return
    table = Table(show_header=True, header_style="bold", box=None, pad_edge=False,
                  expand=True, show_edge=False)
    table.add_column("#", width=4, style="dim")
    table.add_column("id БД", width=7, justify="right", style="dim")
    table.add_column("Источник", ratio=1, no_wrap=False, overflow="fold")
    table.add_column("размер", width=8, justify="right", style="dim")
    table.add_column("начало текста", ratio=2, no_wrap=False, overflow="fold")
    for i, g in enumerate(LAST_GROUPS, 1):
        first = g.get("first") or {}
        ids = [x for x in (g.get("ids") or []) if x]
        table.add_row(f"S{i}", Text(str(ids[0]) if ids else "—", style="dim"),
                      Text((g.get("label") or "")[:120], overflow="fold"),
                      f"{len(ids)} фр.", Text((first.get("text") or "")[:90], style="dim",
                                              overflow="fold"))
    for i, h in enumerate(LAST_HITS, 1):
        text = (h.get("text") or "").strip()
        label = search.describe(h)
        table.add_row(str(i), Text(str(h.get("id") or "—"), style="dim"),
                      Text(label[:120], overflow="fold"), str(len(text)),
                      Text(text[:90].replace("\n", " "), style="dim", overflow="fold"))
    con_out.print(Panel(table, border_style="cyan", title="Последняя выдача", title_align="left"))
    # ссылки отдельным блоком: в таблицу они не влезают (URL длиной в экран)
    con = None
    try:
        con = store.connect()
        pairs: list[tuple[str, str]] = []
        for i, g in enumerate(LAST_GROUPS, 1):
            url = (g.get("url") or "").strip()
            if not url:
                url, _kind = links.url_for_hit(con, g.get("first") or {})
            if url:
                pairs.append((f"источник S{i}", url))
        pairs += _hit_links(con, LAST_HITS, prefix="фрагмент ")
        print_links(pairs)
    except Exception as e:
        con_out.print(Text(f"⚠ ссылки недоступны: {type(e).__name__}: {e}", style="yellow"))
    finally:
        if con is not None:
            con.close()
    con_out.print(Text("полный текст: /c N (фрагмент) · /c SN (источник ответа) · "
                       "/c N 1500 (с позиции)", style="dim"))


def show_chunk(arg: str) -> None:
    """`/c` — полный текст фрагмента или источника из последней выдачи.

    Принимает: `3` — фрагмент №3, `S2`/`с2` — источник [S2] из ответа,
    `3 1500` — тот же фрагмент начиная с 1500-го символа.
    """
    arg = (arg or "").strip()
    if not arg:
        show_chunk_list()
        return
    parts = arg.split()
    head = parts[0].lstrip("#№$")
    suffix = ""                  # «+» / «-» — соседний чанк документа, «*» — раздел целиком
    if head and head[-1] in "+-*":
        suffix, head = head[-1], head[:-1]
    offset = 0
    if len(parts) > 1:
        digits_tail = re.sub(r"\D", "", parts[1])
        offset = max(0, int(digits_tail)) if digits_tail else 0
    group_mode = not (head[:1].isdigit() if head else False)
    num_text = re.sub(r"\D", "", head)
    if not num_text:
        con_out.print(Text("укажите номер: /c 2 (фрагмент) или /c S1 (источник)", style="yellow"))
        return
    num = int(num_text)

    if group_mode:
        if not LAST_GROUPS:
            con_out.print(Text("источников в последней выдаче нет — был режим только /find; "
                               "используйте /c N по номеру фрагмента", style="yellow"))
            return
        if not 1 <= num <= len(LAST_GROUPS):
            con_out.print(Text(f"источник S{num} вне выдачи: доступно S1…S{len(LAST_GROUPS)}",
                               style="yellow"))
            return
        g = LAST_GROUPS[num - 1]
        ids = [x for x in (g.get("ids") or []) if x]
        if not ids:
            ids = [g["first"].get("id")] if (g.get("first") or {}).get("id") else []
        chunks: list[dict] = []
        try:
            con = store.connect()
            try:
                found = store.get_chunks(con, ids)     # из БД, а не из усечённых texts группы
            finally:
                con.close()
            chunks = [found[i] for i in ids if i in found]
        except Exception as e:
            con_out.print(Text(f"не удалось прочитать фрагменты из базы: "
                               f"{type(e).__name__}: {e}", style="red"))
            return
        if not chunks:
            con_out.print(Text("фрагменты источника не найдены в базе", style="yellow"))
            return
        blocks = [(_chunk_label(ch, i, len(chunks)), (ch.get("text") or "").strip())
                  for i, ch in enumerate(chunks, 1)]
        _render_blocks(blocks, title=f"Источник S{num}: {(g.get('label') or '')[:80]}",
                       cont_cmd=f"/c S{num}", offset=offset)
        if not offset:
            _print_hit_link(g.get("first") or {}, fallback_url=(g.get("url") or "").strip())
        return

    if not LAST_HITS:
        con_out.print(Text("фрагментов в последней выдаче нет: задайте вопрос или /find",
                           style="yellow"))
        return
    if not 1 <= num <= len(LAST_HITS):
        con_out.print(Text(f"фрагмент {num} вне выдачи: доступно 1…{len(LAST_HITS)}",
                           style="yellow"))
        return
    h = LAST_HITS[num - 1]
    if suffix:
        # «/c 3+» — следующий чанк документа, «/c 3-» — предыдущий, «/c 3*» — раздел целиком
        con = None
        try:
            con = store.connect()
            if suffix == "*":
                _show_section_for(h, con)
            else:
                row = _sibling_chunk(con, h, 1 if suffix == "+" else -1)
                if row is None:
                    con_out.print(Text("соседнего чанка нет — это край документа", style="yellow"))
                else:
                    _show_chunk_by_row(row, title=f"Соседний чанк · id {row.get('id')} · "
                                                  f"чанк #{row.get('chunk_no')}")
        except Exception as e:
            con_out.print(Text(f"не удалось прочитать соседний чанк: {type(e).__name__}: {e}",
                               style="red"))
        finally:
            if con is not None:
                con.close()
        return
    text = (h.get("text") or "").strip()
    _render_blocks([(_chunk_label(h), text)],
                   title=f"Фрагмент {num} · id {h.get('id')}: {search.describe(h)[:80]}",
                   cont_cmd=f"/c {num}", offset=offset)
    if not offset:
        _print_hit_link(h)
        if num == len(LAST_HITS) and NEXT_QUERY == LAST_QUERY:
            with NEXT_LOCK:
                ready = len(NEXT_HITS)
            con_out.print(Text(f"это последний фрагмент выдачи · /дальше — "
                               f"{ready or K} следующих, из других источников", style="dim"))


def _show_chtz_card(code: str) -> None:
    """Сводная карточка доработки ЧТЗ целиком (та же запись «База ЧТЗ», что и в /чанки)."""
    if not code:
        con_out.print(Text("у фрагмента нет кода ЧТЗ", style="yellow"))
        return
    ov = fr_card.chtz_overview(code)
    card = ov.get("card")
    if not card:
        con_out.print(Text(f"карточки доработки по ЧТЗ {code} нет в базе", style="yellow"))
        return
    con_out.print(Panel(Text((card.get("text") or "").strip(), overflow="fold"),
                        border_style="blue", title_align="left",
                        title=f"Карточка ЧТЗ {ov.get('code') or code} · id {card['id']}"))
    doc_path = _source_file({"source": "project", "chtz": code})
    hint = f"/id {card['id']} — открыть в просмотре · /чанки {code} — все слои"
    if doc_path:
        hint += f" · [О] {os.path.basename(doc_path)}"
    con_out.print(Text("  " + hint, style="dim"))


def browse_chtz(code: str) -> None:
    """Просмотр всех слоёв ЧТЗ с горячими клавишами: карточка → объекты → разделы → обсуждения.

    Используется командой `/чанки КОД` и клавишей [Ч] из просмотра фрагмента.
    """
    ov = fr_card.chtz_overview(code)
    code_shown = ov.get("code") or code
    ids = ([ov["card"]["id"]] if ov.get("card") else [])
    ids += [o["id"] for o in ov.get("objects") or []]
    ids += [t["id"] for t in ov.get("text") or []]
    ids += [d["id"] for d in ov.get("discussions") or []]
    if not ids:
        con_out.print(Text(f"по «{code}» слоёв не нашлось: нет карточки, текста и обсуждений",
                           style="yellow"))
        return
    con = store.connect()
    try:
        found = store.get_chunks(con, ids)
        seq = [found[i] for i in ids if i in found]
        if not seq:
            con_out.print(Text(f"фрагменты ЧТЗ {code_shown} не читаются из базы", style="yellow"))
            return
        con_out.print(Text(
            f"ЧТЗ {code_shown}: {len(seq)} фрагментов — карточка доработки, объекты, "
            f"разделы текста, обсуждения · [←][→] листать · [О] документ · [Й] выход",
            style="dim"))
        _browse_chunks(seq[0], con, title=f"ЧТЗ {code_shown}", sequence=seq)
    finally:
        con.close()


def _browse_chunks(start: dict, con, *, title: str | None = None,
                   sequence: list[dict] | None = None) -> None:
    """Читать чанки подряд стрелками ←/→.

    По умолчанию листаются id−1/id+1 базы (после `/id N`), а если передан `sequence`
    (список фрагментов: карточка ЧТЗ → объекты → разделы → обсуждения) — стрелки идут
    по этому списку. Так `/чанки МВА06` открывает готовый просмотр с теми же клавишами,
    что выдача: Enter — дальше, Ф — полный текст, К — раздел, О — документ.
    """
    row = dict(start)
    off = 0
    pos = 0
    if sequence:
        for i, item in enumerate(sequence):
            if item.get("id") == row.get("id"):
                pos = i
                break
    hints = ("[←][→] раздел · [Enter] дальше по тексту · [Ф] весь чанк · "
             "[К] раздел целиком · [О] документ Word/Excel · [Й] выход"
             if sequence else
             "[←][→] чанк ±1 по id · [Enter] дальше по тексту · [Ф] весь чанк · "
             "[К] раздел целиком · [О] документ Word/Excel · [Й] выход")
    while True:
        text = (row.get("text") or "").strip()
        if sequence:
            head = (f"{title or 'Просмотр'} · {pos + 1}/{len(sequence)} · "
                    f"id {row.get('id')} · {(row.get('doc_title') or '')[:60]}")
        else:
            head = title or (f"Чанк id {row.get('id')} · чанк #{row.get('chunk_no')}"
                             + (f" · стр. {row.get('page')}" if row.get("page") else ""))
        _render_blocks([(_chunk_label(row), text)], title=head,
                       cont_cmd="(Enter)", offset=off)
        if off == 0:
            _print_hit_link(row)
        extra = ""
        if not sequence:
            if row.get("chtz"):
                extra = " · [Ч] чанки ЧТЗ · [Л] карточка ЧТЗ"
            if row.get("source") == "project":
                extra = " · [Ч] чанки ЧТЗ"
        con_out.print(Text(hints + extra, style="dim"))
        key = _read_key()
        if key in ("q", "a"):
            return
        if key in (">", "<"):
            step = 1 if key == ">" else -1
            if sequence:
                nxt = pos + step
                if not 0 <= nxt < len(sequence):
                    con_out.print(Text("край списка — [Й] выход", style="dim"))
                    continue
                pos = nxt
                row, off = dict(sequence[pos]), 0
                continue
            sib = _sibling_chunk(con, row, step)
            if sib is None:
                con_out.print(Text("дальше чанков нет — это край базы", style="yellow"))
                continue
            row, off = sib, 0
            continue
        if key == "n":
            if off + CHUNK_PAGE < len(text):
                off += CHUNK_PAGE
            else:
                con_out.print(Text("текст этого чанка кончился — [→] следующий чанк",
                                   style="dim"))
            continue
        if key == "f":
            con_out.print(Panel(Text(text, overflow="fold"), border_style="cyan",
                                title=head, title_align="left"))
            off = 0
            continue
        if key in ("o", "щ"):
            # O в русской раскладке — «щ»: открыть исходный документ в Word/Excel,
            # а не читать размеченный текст чанка
            path = _source_file(row)
            if path:
                _open_path(path)
            else:
                con_out.print(Text("локального файла у фрагмента нет (письмо, чат, встреча) — "
                                   "ссылка на источник под фрагментом", style="yellow"))
            off = 0
            continue
        if key in ("x", "ч") and not sequence:
            # Ч: все слои ЧТЗ — карточка, объекты, разделы, обсуждения
            browse_chtz(row.get("chtz") or "")
            off = 0
            continue
        if key in ("k", "л") and not sequence:
            # K (в русской раскладке «л»): сводная карточка доработки этого ЧТЗ.
            # К в русской раскладке — это R, она уже занята «раздел целиком».
            _show_chtz_card(row.get("chtz") or "")
            off = 0
            continue
        if key == "r":
            _show_section_for(row, con)
            off = 0
            continue


def show_chunk_by_id(arg: str) -> None:
    """`/id 21298` — открыть чанк по АБСОЛЮТНОМУ id из базы, минуя выдачу.

    Номер фрагмента в выдаче (`/c N`) живёт до следующего поиска. id чанка постоянен
    только внутри одной сборки индекса: `kb.cli build` пересоздаёт таблицу chunks и
    перенумеровывает всё, поэтому ссылка из заметки после пересборки может открыть
    другой фрагмент. Ссылки `[id N]` внутри резюме цепочек пересчитываются на сборке
    по `msgs_ref` (message-id письма), они остаются верными.
    """
    digits = re.sub(r"\D", "", arg or "")
    if not digits:
        con_out.print(Text("укажите id: /id 21298 — номер чанка в базе (он печатается "
                           "в шапке фрагмента как «id 21298»)", style="yellow"))
        return
    cid = int(digits)
    con = None
    try:
        con = store.connect()
        row = con.execute("select * from chunks where id=?", (cid,)).fetchone()
        if not row:
            top = con.execute("select max(id) from chunks").fetchone()[0] or 0
            con_out.print(Text(f"чанка с id {cid} нет: в базе номера 1…{top}", style="yellow"))
            return
        rec = dict(row)
        _browse_chunks(rec, con, title=f"Чанк id {cid} · чанк #{rec.get('chunk_no')} · "
                                       f"{(rec.get('doc_title') or '')[:60]}")
    except Exception as e:
        con_out.print(Text(f"не удалось прочитать чанк {cid}: {type(e).__name__}: {e}", style="red"))
    finally:
        if con is not None:
            con.close()


def set_scope(arg: str) -> None:
    """`/scope чтз` — ограничить поиск одним корпусом; `/scope всё` — снять."""
    global SCOPE, LAST_HITS, LAST_GROUPS
    arg = (arg or "").strip()
    if not arg:
        current = f"сейчас: {scopes.label(SCOPE)}"
        body = Text.from_markup(scopes.listing() + "\n\n" + current +
                                "\n\n[dim]/scope чтз · /scope мастер · /scope переписка · "
                                "/scope почта-отправленные · /scope всё[/dim]")
        con_out.print(Panel(body, border_style="cyan", title="Срезы поиска", title_align="left"))
        return
    scope, err = scopes.resolve(arg)
    if err:
        con_out.print(Text(f"{err}. Доступно: {', '.join(scopes.keys())} "
                           f"(/scope — список с подписями)", style="yellow"))
        return
    SCOPE = scope
    # прошлая выдача сделана под другим срезом: /c N иначе показал бы чужой фрагмент
    LAST_HITS = []
    LAST_GROUPS = []
    # и подготовленная порция тоже относится к прежнему срезу — её нельзя досчитывать
    _reset_next()
    if scope:
        con_out.print(Text(f"срез: {scopes.label(scope)} — искать буду только здесь "
                           f"(выдача для /c сброшена)", style="green"))
    else:
        con_out.print(Text("срез снят: ищу по всей базе (выдача для /c сброшена)", style="green"))


def show_answer(result: dict) -> None:
    global LAST_GROUPS
    groups = result.get("groups") or []
    LAST_GROUPS = groups
    if result.get("hits"):
        LAST_HITS[:] = result["hits"]
    degraded = any((g.get("first") or {}).get("degraded") for g in groups)
    answer = (result.get("answer") or "").strip()
    if answer:
        con_out.print(Panel(Markdown(answer), border_style="green", title="Ответ", title_align="left"))
    elif result.get("found") is False:
        con_out.print(Panel(Text("В базе нет материалов по этому вопросу.", style="yellow"),
                            border_style="yellow", title="Ответ", title_align="left"))
    if degraded:
        con_out.print(Text("⚠ провайдер эмбеддингов недоступен: поиск только по ключевым словам (BM25)",
                           style="yellow"))
    if groups:
        table = Table(show_header=True, header_style="bold", box=None, pad_edge=False,
                      expand=True, show_edge=False)
        table.add_column("#", width=3, style="dim")
        table.add_column("id БД", width=9, style="dim")
        table.add_column("Источник", ratio=1, no_wrap=False, overflow="fold")
        links = []
        for i, g in enumerate(groups[:8], 1):
            label = (g.get("label") or "").strip()      # название переносится, не обрезается
            url = (g.get("url") or "").strip()
            ids = [x for x in (g.get("ids") or []) if x] or [(g.get("first") or {}).get("id")]
            ids = [x for x in ids if x]
            id_text = str(ids[0]) if ids else "—"
            if len(ids) > 1:
                id_text += f"+{len(ids) - 1}"
            table.add_row(str(i), Text(id_text, style="dim"), Text(label, overflow="fold"))
            if url:
                links.append((f"[S{i}]", url))
        con_out.print(Panel(table, border_style="blue", title="Источники", title_align="left"))
        print_links(links)
        con_out.print(Text("полный текст источника: /c S1 … /c S8 · список фрагментов: /c",
                           style="dim"))
    if result.get("related"):
        lines = []
        rel_links = []
        for i, r in enumerate(result["related"][:3], 1):
            note = f" · id {r.get('id')}" if r.get("id") else ""
            lines.append(f"• {r.get('label', '')[:100]}{note}")
            if r.get("url"):
                rel_links.append((f"[R{i}]", r["url"]))
        if lines:
            con_out.print(Panel(Text("\n".join(lines)), border_style="dim", title="Упоминается также",
                                title_align="left"))
            print_links(rel_links)
    elapsed = result.get("elapsed")
    if elapsed:
        con_out.print(Text(f"время: {elapsed:.1f} c", style="dim"))


PAGED = True             # выдавать фрагменты по одному (интерактивный терминал); /page — переключить
PAGE_CHARS = 600         # сколько символов фрагмента показывать в постраничном режиме


def _read_key() -> str:
    """Одно нажатие клавиши, без Enter. Работает и в русской, и в латинской раскладке.

    Возвращает: 'n' — следующий фрагмент, 'f' — полный текст, 'a' — показать всё,
    'q' — стоп, 'r' — раздел целиком, '>' / '<' — соседний чанк вперёд/назад.

    Раскладка: одна и та же физическая клавиша даёт разные символы, поэтому принимаем
    оба варианта (F → «f»/«а», A → «a»/«ф», Q → «q»/«й», R → «r»/«к»).
    """
    if not con_out.is_terminal:
        return "a"                       # пайп: пагинация не нужна, печатаем всё
    try:
        import msvcrt
    except ImportError:                  # не Windows
        try:
            return input().strip().lower()[:1] or "n"
        except EOFError:
            return "q"
    while True:
        ch = msvcrt.getwch()
        if ch in ("\x00", "\xe0"):       # стрелки и пр.: второй байт — код клавиши
            code = msvcrt.getwch()
            if code == "M":              # стрелка вправо — следующий чанк документа
                return ">"
            if code == "K":              # стрелка влево — предыдущий
                return "<"
            continue
        if ch == "\x1b":
            return "q"
        if ch in ("\r", "\n", " "):
            return "n"
        low = ch.lower()
        KEYMAP = {
            # по смыслу буквы: русская и латинская с одной клавиши дают разные символы,
            # поэтому принимаем именно те буквы, которые написаны в подсказке
            "f": "f", "ф": "f",           # полный текст
            "a": "a", "в": "a",           # всё сразу
            "q": "q", "й": "q",           # стоп
            "n": "n", "т": "n",           # дальше
            "r": "r", "к": "r",           # раздел целиком
            ">": ">", "ъ": ">", "]": ">", "х": ">", "=": ">",
            "<": "<", "[": "<", "-": "<", "_": "<",
        }
        mapped = KEYMAP.get(low)
        if mapped:
            return mapped


def _chunk_section(text: str) -> str:
    """Раздел чанка из его шапки: «[ЧТЗ … · Раздел: X, часть 2 из 3]» → «X»."""
    m = re.search(r"·\s*Раздел:\s*(.+?)\]", text or "", re.S)
    if not m:
        return ""
    return re.sub(r",\s*часть\s+\d+\s+из\s+\d+", "", m.group(1)).strip()


def _sibling_chunk(con, hit: dict, step: int) -> dict | None:
    """Чанк со следующим/предыдущим АБСОЛЮТНЫМ id (id ± 1), а не сосед по документу.

    Листание по id — это последовательное чтение базы, как страницы: из «части 2 из 3»
    вправо попадаешь на «часть 3 из 3», а на краю документа — на первый чанк следующего.
    Соседство по chunk_no внутри документа осталось только для раздела целиком ([К]).
    """
    chunk_id = hit.get("id")
    if chunk_id is None:
        return None
    row = con.execute("select * from chunks where id=? limit 1",
                      (int(chunk_id) + step,)).fetchone()
    return dict(row) if row else None


def _section_chunks(con, hit: dict) -> list[dict]:
    """Все чанки того же раздела документа (вместе с остальными частями)."""
    section = _chunk_section(hit.get("text") or "")
    doc_id = hit.get("doc_id")
    if not section or doc_id is None:
        return []
    rows = con.execute("select * from chunks where doc_id=? order by chunk_no", (doc_id,)).fetchall()
    out: list[dict] = []
    for r in rows:
        rec = dict(r)                       # sqlite3.Row не поддерживает .get()
        if _chunk_section(rec.get("text") or "") == section:
            out.append(rec)
    return out


def _show_chunk_by_row(row: dict, title: str, offset: int = 0, cont: str = "") -> None:
    """Показать произвольный чанк из БД (соседний или часть раздела)."""
    text = (row.get("text") or "").strip()
    _render_blocks([(_chunk_label(row), text)], title=title,
                   cont_cmd=cont or f"/c {row.get('id')}", offset=offset)


def _print_hit(h: dict, idx: int, total: int, con) -> None:
    """Один фрагмент выдачи: шапка с абсолютным id, текст порцией, ссылка на оригинал."""
    head = Text()
    head.append(f"[{idx}/{total}] ", style="bold")
    head.append(f"id {h.get('id')} ", style="dim")
    head.append((h.get("origin") or "")[:32], style="magenta")
    head.append("  " + (h.get("doc_title") or h.get("doc_id") or "")[:100], style="bold")
    con_out.print(head)
    meta_line = _hit_meta_line(h)
    if meta_line is not None:
        con_out.print(meta_line, soft_wrap=True)
    body = (h.get("text") or "").strip()
    con_out.print(Text(body[:PAGE_CHARS], style="white"), soft_wrap=True)
    if len(body) > PAGE_CHARS:
        con_out.print(Text(f"…(+{len(body) - PAGE_CHARS} симв. — [f] полный текст)", style="dim"))
    if con is not None:
        link = _hit_link(con, h)
        if link is not None:
            con_out.print(link, no_wrap=True, overflow="ellipsis")


def _page_hits(hits: list[dict], con, start: int = 0) -> None:
    """Постраничный показ выдачи: дальше — Enter, полный текст — Ф, соседние — ←/→, раздел — К.

    Шесть фрагментов сразу не влезают в экран, и первый приходится искать скроллом вверх.
    Здесь фрагменты идут сверху вниз по мере чтения, клавиши читаются без Enter и без
    переключения раскладки. `start` — сколько фрагментов уже было в выдаче: вторая
    порция (/дальше) нумеруется и открывается теми же номерами, что /c.
    """
    total = start + len(hits)
    i = 0
    shown = False
    cursor: dict | None = None      # текущий чанк при листании стрелками (id ± 1 от него)
    hints = ("[Enter] дальше · [Ф] полный текст · [←][→] чанк ±1 по id · [К] раздел целиком · "
             "[В] всё · [Й] стоп")
    # идём по длине ПЕРЕДАННОГО списка: total — сквозной номер в ленте (со смещением start),
    # по нему цикл выходил за границы страницы (IndexError на /дальше)
    while i < len(hits):
        if not shown:
            _print_hit(hits[i], start + i + 1, total, con)
            shown = True
            cursor = None
        cur = hits[i]
        extra = ""
        if cur.get("chtz"):
            extra = " · [Ч] чанки ЧТЗ · [Л] карточка ЧТЗ"
        con_out.print(Text(hints + extra, style="dim"))
        key = _read_key()
        if key == "q":
            con_out.print(Text(f"остановлено на {start + i + 1} из {total} — полный текст: "
                               f"/c {start + i + 1}", style="dim"))
            return
        if key in ("x", "ч"):
            browse_chtz(cur.get("chtz") or "")
            continue
        if key in ("k", "л"):
            _show_chtz_card(cur.get("chtz") or "")
            continue
        if key == "f":
            show_chunk(str(start + i + 1))   # полный текст; фрагмент заново не печатаем
            continue
        if key == "r":
            _show_section_for(hits[i], con)
            continue
        if key in (">", "<") and con is not None:
            step = 1 if key == ">" else -1
            # отсчёт идёт от ТЕКУЩЕГО показанного чанка, а не от исходного фрагмента выдачи:
            # иначе стрелка всегда возвращает к id±1 одного и того же места, и дальше второго
            # чанка не уедешь
            base = cursor if cursor is not None else hits[i]
            row = _sibling_chunk(con, base, step)
            if row is None:
                con_out.print(Text("дальше чанков нет — это край базы", style="yellow"))
            else:
                cursor = row
                _show_chunk_by_row(row, title=f"Соседний чанк · id {row.get('id')} · "
                                              f"чанк #{row.get('chunk_no')}")
            continue
        if key == "a":
            for j in range(i + 1, len(hits)):
                con_out.print(Rule(style="dim"))
                _print_hit(hits[j], start + j + 1, total, con)
            break
        i += 1
        shown = False


def _show_section_for(hit: dict, con) -> None:
    """Показать раздел документа целиком: все части, включая ту, что попала в выдачу.

    Для чанка цепочки писем «раздел целиком» — это заглавный чанк цепочки (chunk_no=0):
    именно он содержит сводку по всем письмам. Раздел резюме — не самостоятельный
    документ, а кусок одного резюме, и его шапка не содержит «Раздел:», поэтому старый
    поиск по шапке здесь и падал.
    """
    if con is None:
        return
    if (hit.get("source") or "") == "email_thread":
        doc_id = hit.get("doc_id")
        chunk_no = hit.get("chunk_no")
        if chunk_no in (0, None):
            # уже на заглавном: показываем оглавление цепочки — её разделы
            parts = con.execute(
                "select * from chunks where doc_id=? and coalesce(chunk_no,0)<>0 "
                "order by chunk_no limit 12", (doc_id,)).fetchall()
            head = Text()
            head.append("Заглавный чанк цепочки", style="bold")
            head.append(f"\nразделов после него: {len(parts)} — открыть: /c <id>", style="dim")
            con_out.print(Panel(head, border_style="cyan", title="Цепочка писем",
                                title_align="left"))
            for row in parts:
                rec = dict(row)
                label = _chunk_label(rec)
                con_out.print(Text(f"  {label}", style="dim"))
            return
        row = con.execute("select * from chunks where doc_id=? and coalesce(chunk_no,0)=0 "
                          "limit 1", (doc_id,)).fetchone()
        if row:
            _show_chunk_by_row(dict(row), title="Цепочка целиком")
            return
    section = _chunk_section(hit.get("text") or "")
    rows = _section_chunks(con, hit)
    if not rows:
        con_out.print(Text("у фрагмента нет раздела в шапке — смотрите соседние чанки стрелками",
                           style="yellow"))
        return
    limit = 6
    head = Text()
    head.append(f"Раздел: {section}", style="bold")
    head.append(f"\nчанков в разделе: {len(rows)}"
                + (f" · показаны первые {limit}" if len(rows) > limit else ""), style="dim")
    con_out.print(Panel(head, border_style="cyan", title="Раздел целиком", title_align="left"))
    for k, row in enumerate(rows[:limit], 1):
        _show_chunk_by_row(row, title=f"Часть {k}/{len(rows)} · id {row.get('id')}")


def plain_search(question: str, k: int = K) -> None:
    """Ответ без модели: фрагменты как есть (в т.ч. когда провайдер недоступен).

    Ссылки на первоисточники печатаются под каждым фрагментом: без модели это
    единственный способ открыть оригинал (письмо, страницу Confluence, запись, ЧТЗ).
    """
    global LAST_HITS, LAST_QUERY
    hits = search.hybrid(question, k=k, **scopes.params(SCOPE))
    LAST_HITS = hits
    LAST_QUERY = question
    if SCOPE:
        con_out.print(Text(f"срез: {scopes.label(SCOPE)}", style="dim"))
    explained = abbrev.explain(question)
    if explained:
        con_out.print(Text("поиск с расшифровкой: " + "; ".join(explained), style="dim"))
    if not hits:
        note = "Ничего не найдено."
        if SCOPE:
            note += (f" В срезе «{scopes.label(SCOPE)}» пусто — "
                     f"/scope всё ищет по всей базе.")
        con_out.print(Panel(Text(note, style="yellow"), border_style="yellow"))
        return
    if hits[0].get("degraded"):
        con_out.print(Text("⚠ провайдер эмбеддингов недоступен: поиск только по ключевым словам (BM25)",
                           style="yellow"))
    con = None
    try:
        con = store.connect()
    except Exception as e:      # ссылки не критичны: выдача должна показаться и без них
        con_out.print(Text(f"⚠ ссылки на источники недоступны: {type(e).__name__}: {e}",
                           style="yellow"))
    try:
        if con_out.is_terminal and PAGED:
            _page_hits(hits, con)
        else:
            for i, h in enumerate(hits, 1):
                if i > 1:
                    con_out.print(Rule(style="dim"))
                _print_hit(h, i, len(hits), con)
    finally:
        if con is not None:
            con.close()
    note = (f"полный текст фрагмента: /c 1 … /c {len(hits)} · "
            f"разбор моделью: /анализ · /page — показ по одному")
    chtz_codes = list(dict.fromkeys(h.get("chtz") for h in hits if h.get("chtz")))
    if chtz_codes:
        # в выдаче один фрагмент на ЧТЗ, но у ЧТЗ десятки разделов: остальные —
        # не «не нашлись», а не влезли в k; их видно через /чанки
        note += " · разделы ЧТЗ: " + " · ".join(f"/чанки {c}" for c in chtz_codes[:4])
    if len(hits) >= k:
        # следующие k считаются в фоне, пока читаются эти; источники первой порции
        # во вторую не повторяются
        note += f" · /дальше — следующие {k} (готовятся в фоне) · /шире {min(50, k * 3)} — глубже"
    con_out.print(Text(note, style="dim"))
    _prepare_next(question, k)


TUI_ALIASES = {          # только для TUI: в боте эти команды не зарегистрированы
    "мета": "/meta", "meta": "/meta", "состав": "/meta", "структура": "/meta",
    "аттр": "/req", "реквизит": "/req", "реквизиты": "/req", "req": "/req",
    "wider": "/шире", "more": "/шире", "шире": "/шире",
    "ид": "/id", "id": "/id",
}


def show_wider(arg: str) -> None:
    """`/шире [X]` — перезапрос последнего вопроса с k=X (по умолчанию 15).

    Основная выдача стоит на k=6, и это не каприз: широкий пул тянет случайные частичные
    совпадения и сдвигает точные попадания (шаг ПМИ 35 уезжает с 1-го места на 3-е).
    Поэтому расширение живёт отдельной командой и показывает только те фрагменты, которых
    в основной выдаче не было; они дописываются в конец `/c`, так что их можно открыть.
    """
    global LAST_HITS
    if not LAST_QUERY:
        con_out.print(Text("нет последнего запроса: сначала задайте вопрос или /find",
                           style="yellow"))
        return
    digits = re.sub(r"\D", "", arg or "")
    k = int(digits) if digits else 15
    k = max(3, min(k, 50))
    hits = search.hybrid(LAST_QUERY, k=k, **scopes.params(SCOPE))
    known = {h.get("id") for h in LAST_HITS}
    new = [h for h in hits if h.get("id") not in known]

    head = Text()
    head.append(f"шире: k={k}", style="bold")
    head.append(f" · запрос: {LAST_QUERY[:70]}", style="dim")
    head.append(f"\nфрагментов при таком k: {len(hits)} · новых для выдачи: {len(new)}",
                style="dim")
    con_out.print(Panel(head, border_style="magenta", title="Расширенный поиск",
                        title_align="left"))
    if not new:
        con_out.print(Text("новых фрагментов нет — при этом k выдача та же", style="dim"))
        return

    start = len(LAST_HITS)
    LAST_HITS.extend(new)            # /c N работает и для расширенных фрагментов
    blocks = [(f"доп. {i} · id {h.get('id')} · {search.describe(h)[:90]}",
               (h.get("text") or "").strip())
              for i, h in enumerate(new, start + 1)]
    _render_blocks(blocks, title="Новые фрагменты", cont_cmd="/c")

    con = None
    try:
        con = store.connect()
        pairs = _hit_links(con, new, prefix="доп. ")
        if pairs:
            print_links(pairs)
    except Exception as e:
        con_out.print(Text(f"⚠ ссылки недоступны: {type(e).__name__}: {e}", style="yellow"))
    finally:
        if con is not None:
            con.close()
    con_out.print(Text(f"добавлены в /c: номера {start + 1}…{len(LAST_HITS)}", style="dim"))


def _reset_next() -> None:
    """Сбросить подготовленную порцию: она относилась к прежнему запросу или срезу."""
    global NEXT_HITS, NEXT_QUERY
    with NEXT_LOCK:
        NEXT_HITS = []
        NEXT_QUERY = ""


def _shown_docs(hits: list[dict]) -> set[tuple]:
    """Источники, уже представленные в выдаче: (source, doc_id).

    Второй блок не должен повторять то же письмо/страницу/ЧТЗ, что и первый: иначе
    «дальше» превращается в продолжение тех же цепочек вместо новых источников.
    """
    return {(h.get("source"), h.get("doc_id")) for h in hits if h.get("doc_id")}


def _prepare_next(question: str, k: int) -> None:
    """Готовит следующую порцию выдачи в фоне, пока пользователь читает текущую."""
    global NEXT_HITS, NEXT_QUERY, NEXT_THREAD
    params = scopes.params(SCOPE)
    shown_ids = {h.get("id") for h in LAST_HITS}
    shown_docs = _shown_docs(LAST_HITS)
    with NEXT_LOCK:
        NEXT_QUERY = question
        NEXT_HITS = []

    def work() -> None:
        global NEXT_HITS
        try:
            wide = search.hybrid(question, k=max(k * 4, 24), **params)
        except Exception:
            return
        fresh = [h for h in wide
                 if h.get("id") not in shown_ids
                 and (h.get("source"), h.get("doc_id")) not in shown_docs]
        with NEXT_LOCK:
            if NEXT_QUERY == question:
                NEXT_HITS = fresh[:k]

    thread = threading.Thread(target=work, daemon=True, name="kb-next")
    NEXT_THREAD = thread
    thread.start()


def show_next() -> None:
    """`/дальше` — следующая страница той же выдачи, в том же формате, что топ-k.

    Лента одна: нумерация продолжается (7…12), заголовок фрагмента тот же, открытие —
    тем же `/c N`. Источники первой страницы во вторую не попадают (фильтр по
    `(source, doc_id)`, а не только по id).
    """
    global LAST_HITS, NEXT_HITS
    if not LAST_QUERY:
        con_out.print(Text("нет последнего запроса: сначала задайте вопрос или /find",
                           style="yellow"))
        return
    if NEXT_THREAD is not None and NEXT_THREAD.is_alive():
        con_out.print(Text("досчитываю следующую страницу…", style="dim"))
        NEXT_THREAD.join(timeout=8)
    with NEXT_LOCK:
        block = list(NEXT_HITS)
        NEXT_HITS = []
    if not block:
        con_out.print(Text("следующая страница пуста: новых источников выше порога нет — "
                           "/шире 18 попробует глубже", style="yellow"))
        return
    start = len(LAST_HITS)
    LAST_HITS.extend(block)                 # /c N работает и для следующих страниц
    total = len(LAST_HITS)
    con_out.print(Rule(f"страница {1 + start // max(1, len(block))} · фрагменты "
                       f"{start + 1}–{total} · запрос: {LAST_QUERY[:50]}", style="dim"))
    con = None
    try:
        con = store.connect()
    except Exception as e:      # ссылки не критичны: выдача должна показаться и без них
        con_out.print(Text(f"⚠ ссылки на источники недоступны: {type(e).__name__}: {e}",
                           style="yellow"))
    try:
        if con_out.is_terminal and PAGED:
            _page_hits(block, con, start=start)
        else:
            for i, h in enumerate(block, start + 1):
                if i > start + 1:
                    con_out.print(Rule(style="dim"))
                _print_hit(h, i, total, con)
    finally:
        if con is not None:
            con.close()
    note = f"полный текст: /c {start + 1} … /c {total} · /дальше — следующие {len(block)}"
    chtz_codes = list(dict.fromkeys(h.get("chtz") for h in block if h.get("chtz")))
    if chtz_codes:
        note += " · разделы ЧТЗ: " + " · ".join(f"/чанки {c}" for c in chtz_codes[:3])
    con_out.print(Text(note, style="dim"))
    _prepare_next(LAST_QUERY, len(block))


def _source_file(hit: dict) -> str:
    """Локальный исходный файл фрагмента (docx/xlsx/pdf), если он есть на диске.

    Нужен, чтобы из TUI открыть сам документ: размеченный текст фрагмента удобен для
    поиска цитаты, но читать требования/таблицы лучше в исходном Word/Excel.
    """
    src = (hit.get("source") or "").lower()
    doc_id = hit.get("doc_id") or ""
    try:
        meta = json.loads(hit.get("meta_json") or "{}")
    except ValueError:
        meta = {}
    base = config.BASE
    cands = []
    if src == "chtz":
        cands.append(base / "ЧТЗ_docx" / doc_id)
    elif src == "modeling":
        for ext in (".pdf", ".docx", ".xlsx"):
            cands.append(base / "modeling_reports" / f"{doc_id}{ext}")
    elif src in ("xlsx", "pmi", "master", "doc"):
        raw = str(meta.get("file") or meta.get("path") or doc_id)
        if raw:
            cands.append(Path(raw) if os.path.isabs(raw) else base / raw)
    elif src == "project":
        code = (hit.get("chtz") or "").strip().upper()
        if code:
            cands.extend(sorted((base / "ЧТЗ_docx").glob(f"*{code}*")))
    for path in cands:
        try:
            if path.exists() and path.is_file():
                return str(path)
        except OSError:
            continue
    return ""


def _open_path(path: str) -> None:
    """Открыть файл программой по умолчанию (Word, Excel, просмотрщик PDF)."""
    try:
        os.startfile(path)          # noqa: S606 — Windows-специфично, это и нужно
        con_out.print(Text(f"открываю: {os.path.basename(path)}", style="dim"))
    except Exception as e:
        con_out.print(Text(f"не удалось открыть {path}: {type(e).__name__}: {e}", style="red"))


def open_source(arg: str) -> None:
    """`/open [N|КОД]` — открыть исходный документ фрагмента или ЧТЗ.

    `N` — номер фрагмента в последней выдаче (или абсолютный id, если больше выдачи),
    `КОД` — код ЧТЗ (МВА06): откроется docx самого ЧТЗ.
    """
    arg = (arg or "").strip()
    if not arg:
        con_out.print(Text("укажи номер фрагмента или код ЧТЗ: /open 3 · /open МВА06 · "
                           "в просмотре чанка — клавиша [О]", style="yellow"))
        return
    if arg.isdigit():
        num = int(arg)
        hit = LAST_HITS[num - 1] if LAST_HITS and 1 <= num <= len(LAST_HITS) else None
        if hit is None:
            con = None
            try:
                con = store.connect()
                row = con.execute("SELECT * FROM chunks WHERE id=?", (num,)).fetchone()
                hit = dict(row) if row else None
            except Exception as e:
                con_out.print(Text(f"не читается фрагмент {num}: {type(e).__name__}: {e}",
                                   style="red"))
            finally:
                if con is not None:
                    con.close()
        if hit is None:
            con_out.print(Text(f"фрагмента {num} нет ни в выдаче, ни в базе", style="yellow"))
            return
        path = _source_file(hit)
        if path:
            _open_path(path)
        else:
            con_out.print(Text("у фрагмента нет локального файла: письмо, чат или встреча "
                               "живут только в источнике (ссылка под фрагментом)", style="yellow"))
        return
    code = fr_card.norm_code(arg)
    if code:
        for path in sorted((config.BASE / "ЧТЗ_docx").glob(f"*{code}*")):
            _open_path(str(path))
            return
    con_out.print(Text(f"документ по «{arg}» не найден: ищу файлы в ЧТЗ_docx по коду ЧТЗ",
                       style="yellow"))


def _origin_text(origin: str, chtz: str = "") -> Text:
    """Происхождение поля: типовое (пусто), нетиповое, доработанное — с кодом ЧТЗ."""
    if not origin:
        return Text("типовой", style="dim")
    style = "magenta" if origin == "нетиповой" else "yellow"
    t = Text(origin, style=style)
    if chtz:
        t.append(f" · ЧТЗ {chtz}", style="dim")
    return t


def show_defined_type(name: str) -> None:
    """Карточка определяемого типа: синоним и раскрытый состав допустимых типов.

    Псевдоним («ОпределяемыйТип.X») в COM-API не отдаётся, поэтому ценность карточки —
    в составе: какие конкретные типы допускает определяемый тип.
    """
    rec = (config_meta.defined_types() or {}).get(name) or {}
    types = list(rec.get("types") or [])
    head = Text()
    head.append(f"Определяемый тип.{name}", style="bold")
    if rec.get("syn") and rec["syn"] != name:
        head.append(f"  «{rec['syn']}»", style="bold cyan")
    head.append(f"\nдопустимых типов: {len(types)}" if types else "\nсостав в кэше не выгружен",
                style="dim")
    con_out.print(Panel(head, border_style="magenta", title_align="left",
                        title="Определяемый тип"))
    if types:
        table = Table(show_header=True, header_style="bold", box=None, pad_edge=False,
                      expand=True, show_edge=False)
        table.add_column("#", width=4, style="dim")
        table.add_column("Допустимый тип", ratio=4, overflow="fold")
        for i, typ in enumerate(types, 1):
            table.add_row(str(i), Text(typ))
        con_out.print(Panel(table, border_style="blue", title_align="left",
                            title="Состав: какие типы допускает"))


def show_meta(arg: str) -> None:
    """`/мета ИмяОбъекта` — состав объекта конфигурации из кэша метаданных.

    Источник — `config_index.json` (типовая конфигурация + отчёт сравнения доработок + типы из ЧТЗ):
    XML-выгрузка и docx в TUI не читаются, кэш грузится один раз на процесс.
    `/мета Имя --тч Товары` — только реквизиты указанной ТЧ.
    """
    arg = (arg or "").strip()
    if not arg:
        body = Text.from_markup(
            "[bold]/мета ИмяОбъекта[/bold] — реквизиты объекта с типами и пометкой нетиповых\n"
            "  можно с категорией: [cyan]/мета Документ.РеализацияТоваровУслуг[/cyan]\n"
            "  только ТЧ: [cyan]/мета РеализацияТоваровУслуг --тч Товары[/cyan]\n"
            "  определяемый тип: [cyan]/мета ОпределяемыйТип.GLN[/cyan] — состав допустимых типов\n"
            "[bold]/req подстрока[/bold] — в каких объектах есть реквизит с таким именем\n"
            "  [cyan]/req Код[/cyan] · [cyan]/req Наименование[/cyan]\n\n"
            f"[dim]источник: config_index.json — типовая конфигурация + доработки "
            f"{project_config.extension_label()}\n"
            "+ типы реквизитов из ЧТЗ. Обновляется: scripts/build_config_index.py[/dim]")
        con_out.print(Panel(body, border_style="cyan", title="Состав метаданных", title_align="left"))
        return

    ts_name = ""
    if "--тч" in arg:
        query, _, ts_name = arg.partition("--тч")
        arg = query.strip()
        ts_name = ts_name.strip()
    cat_q, name_q = config_meta.split_category(arg)
    hits = config_meta.resolve(arg, limit=15)
    if not hits:
        con_out.print(Text(f"«{arg}» нет в кэше метаданных. Имя — кодовое "
                           f"(РеализацияТоваровУслуг, а не «Реализация товаров»).\n"
                           f"Поиск по реквизиту: /req <часть имени>", style="yellow"))
        return
    exact = [h for h in hits if h["name"].lower() == name_q.lower()]
    if not exact and len(hits) > 1:
        table = Table(show_header=True, header_style="bold", box=None, pad_edge=False,
                      expand=True, show_edge=False)
        table.add_column("Категория", ratio=2)
        table.add_column("Объект", ratio=3)
        table.add_column("рекв.", width=5, justify="right", style="dim")
        table.add_column("ТЧ", width=4, justify="right", style="dim")
        table.add_column("источник", width=8, style="dim")
        for h in hits:
            table.add_row(config_meta.CAT_LABELS.get(h["cat"], h["cat"]), h["name"],
                          str(h["attrs"]), str(h["tabular"]), h["src"])
        con_out.print(Panel(table, border_style="cyan", title_align="left",
                            title=f"Найдено {len(hits)} — уточните имя"))
        return
    target = exact[0] if exact else hits[0]
    if target["cat"] == "ОпределяемыеТипы":
        show_defined_type(target["name"])
        return
    card = config_meta.card(target["name"], cat=target["cat"])
    if not card:
        con_out.print(Text("не удалось прочитать карточку объекта из кэша", style="yellow"))
        return

    head = Text()
    head.append(f"{card['cat_label'].capitalize()}.{card['name']}", style="bold")
    if card.get("syn") and card["syn"] != card["name"]:
        head.append(f"  «{card['syn']}»", style="bold cyan")
    notes: list[str] = []
    if card["values"]:
        notes.append(f"значений: {len(card['values'])}")
    if card["attrs"]:
        notes.append(f"реквизитов: {len(card['attrs'])}")
    if card["tabular"]:
        notes.append(f"ТЧ: {len(card['tabular'])}")
    if card["dims"]:
        notes.append(f"измерений: {len(card['dims'])}")
    if card["res"]:
        notes.append(f"ресурсов: {len(card['res'])}")
    if not (card["values"] or card["attrs"] or card["tabular"] or card["dims"] or card["res"]):
        notes.append("состав в кэше не выгружен")
    notes.append(f"источник: {card['src']}")
    hier = card.get("hierarchy") or {}
    if hier.get("hierarchical"):
        extra = f" ({hier.get('type_ru')})" if hier.get("type_ru") else ""
        notes.append(f"иерархия: да{extra}" + (f", уровней {hier['level_count']}"
                                              if hier.get("level_count") else ""))
    elif hier:
        notes.append("иерархия: нет")
    if card["is_new"]:
        notes.append(f"НОВЫЙ объект {project_config.extension_label()}")
    elif card["ntz_attrs"] or card["ntz_ts"]:
        notes.append(f"доработан {project_config.extension_label()}: "
                     f"+{card['ntz_attrs']} реквизитов, +{card['ntz_ts']} ТЧ")
    if card.get("ntz_src"):
        notes.append("ЧТЗ: " + ", ".join(card["ntz_src"][:6])
                     + (f" и ещё {len(card['ntz_src']) - 6}" if len(card["ntz_src"]) > 6 else ""))
    head.append("\n" + " · ".join(notes), style="dim")
    con_out.print(Panel(head, border_style="green" if not (card["ntz_attrs"] or card["ntz_ts"]) else "yellow",
                        title="Объект конфигурации", title_align="left"))

    def _field_table(rows: list[tuple[str, str, str, str]], title: str) -> None:
        table = Table(show_header=True, header_style="bold", box=None, pad_edge=False,
                      expand=True, show_edge=False)
        table.add_column("Имя", ratio=3, overflow="fold")
        table.add_column("Тип", ratio=4, overflow="fold")
        # происхождение — короткая метка: широкой колонкой она ломает перенос длинных имён
        table.add_column("Происхождение", width=22, no_wrap=True, overflow="ellipsis")
        for name, typ, origin, chtz in rows:
            table.add_row(Text(name), Text(typ or "—", style="dim"),
                          _origin_text(origin, chtz))
        con_out.print(Panel(table, border_style="blue", title=title, title_align="left"))

    def _std_table(rows: list[dict]) -> None:
        """Стандартные реквизиты: платформенные Код/Наименование/Номер/Дата с длиной."""
        table = Table(show_header=True, header_style="bold", box=None, pad_edge=False,
                      expand=True, show_edge=False)
        table.add_column("Имя", ratio=2, overflow="fold")
        table.add_column("Тип", ratio=3, overflow="fold")
        table.add_column("Примечание", ratio=4, overflow="fold")
        for a in rows:
            table.add_row(Text(a["name"]), Text(a.get("type") or "—", style="cyan"),
                          Text(a.get("note") or "", style="dim"))
        con_out.print(Panel(table, border_style="green", title_align="left",
                            title=f"Стандартные реквизиты ({len(rows)})"))

    if card["values"]:
        con_out.print(Panel(Text(", ".join(card["values"]), overflow="fold"),
                            border_style="blue", title_align="left",
                            title=f"Значения перечисления ({len(card['values'])})"))
    if card.get("standard"):
        _std_table(card["standard"])
    if card["attrs"]:
        _field_table([(a["name"], a["type"], a["origin"], a["chtz"]) for a in card["attrs"]],
                     f"Реквизиты ({len(card['attrs'])})")
    if card["dims"]:
        _field_table([(k, v, "", "") for k, v in card["dims"].items()],
                     f"Измерения ({len(card['dims'])})")
    if card["res"]:
        _field_table([(k, v, "", "") for k, v in card["res"].items()],
                     f"Ресурсы ({len(card['res'])})")

    if card["tabular"] and ts_name:
        match = [t for t in card["tabular"] if t["name"].lower() == ts_name.lower()]
        if not match:
            names = ", ".join(t["name"] for t in card["tabular"])
            con_out.print(Text(f"ТЧ «{ts_name}» у объекта нет. Есть: {names}", style="yellow"))
        else:
            tch = match[0]
            _field_table([(k, v, "", "") for k, v in tch["fields"].items()],
                         f"ТЧ {tch['name']} ({len(tch['fields'])} реквизитов)")
    elif card["tabular"]:
        table = Table(show_header=True, header_style="bold", box=None, pad_edge=False,
                      expand=True, show_edge=False)
        table.add_column("Табличная часть", ratio=3, overflow="fold")
        table.add_column("рекв.", width=5, justify="right", style="dim")
        table.add_column("происхождение", ratio=2, overflow="fold")
        for tch in card["tabular"]:
            table.add_row(Text(tch["name"]), str(len(tch["fields"])),
                          _origin_text(tch["origin"]))
        con_out.print(Panel(table, border_style="blue", title_align="left",
                            title=f"Табличные части ({len(card['tabular'])})"))
        con_out.print(Text(f"состав ТЧ: /мета {card['name']} --тч {card['tabular'][0]['name']}",
                           style="dim"))
    if card["forms"]:
        con_out.print(Text("формы: " + ", ".join(card["forms"][:15])
                           + (f" и ещё {len(card['forms']) - 15}" if len(card["forms"]) > 15 else ""),
                           style="dim"))
    if card["others"]:
        con_out.print(Text("прочее: " + ", ".join(card["others"][:15]), style="dim"))


def show_req(arg: str) -> None:
    """`/req подстрока` — в каких объектах конфигурации есть реквизит с таким именем."""
    arg = (arg or "").strip()
    if not arg:
        con_out.print(Text("укажите часть имени реквизита: /req Код · /req Наименование", style="yellow"))
        return
    hits = config_meta.attr_search(arg)
    if not hits:
        con_out.print(Text(f"реквизитов с «{arg}» в кэше метаданных нет "
                           f"(типовая ERP + доработки {project_config.extension_label()})", style="yellow"))
        return
    table = Table(show_header=True, header_style="bold", box=None, pad_edge=False,
                  expand=True, show_edge=False)
    table.add_column("Объект", ratio=2, overflow="fold")
    table.add_column("Где", ratio=3, overflow="fold")
    for h in hits:
        table.add_row(Text(f"{config_meta.CAT_LABELS.get(h['cat'], h['cat'])}.{h['name']}"
                           f"  [{h['src']}]", overflow="fold"),
                      Text("\n".join(h["found"][:8]), overflow="fold"))
    con_out.print(Panel(table, border_style="cyan", title_align="left",
                        title=f"Реквизит «{arg}»: объектов {len(hits)}"))
    con_out.print(Text("состав объекта: /мета <ИмяОбъекта>", style="dim"))


def handle_command(line: str) -> bool:
    """True — команда обработана, False — это вопрос."""
    global OFFLINE, PAGED
    line = apply_alias(line)
    m = re.match(r"^/([A-Za-zА-Яа-яЁё_]+)", line)
    if m:                      # русские двойники команд, которых нет в общем aliases
        alias = TUI_ALIASES.get(m.group(1).lower().replace("ё", "е"))
        if alias:
            line = alias + line[m.end():]
    low = line.lower()
    if low in ("/q", "/quit", "/exit", "выход"):
        raise SystemExit(0)
    if low in ("/help", "/?", "помощь"):
        con_out.print(Panel(HELP, border_style="cyan", title_align="left"))
        return True
    if low in ("/cls", "/clear", "cls"):
        con_out.clear()
        return True
    if low == "/offline":
        OFFLINE = True
        # локальные эмбеддинги: поиск работает без провайдера и без интернета
        os.environ["KB_EMBED"] = "local"
        con_out.print(Text("режим: только поиск (модель не вызывается)", style="yellow"))
        return True
    if low == "/online":
        OFFLINE = False
        os.environ.pop("KB_EMBED", None)
        con_out.print(Text("режим: поиск + ответ модели", style="green"))
        return True
    if low == "/page":
        PAGED = not PAGED
        con_out.print(Text("выдача по одному фрагменту: Enter — дальше, f — полный текст, "
                           "a — все, q — стоп" if PAGED else "выдача всех фрагментов сразу",
                           style="green"))
        return True
    if low == "/meta" or low.startswith("/meta "):
        show_meta(line.split(maxsplit=1)[1].strip() if " " in line else "")
        return True
    if low == "/req" or low.startswith("/req "):
        show_req(line.split(maxsplit=1)[1].strip() if " " in line else "")
        return True
    if low == "/шире" or low.startswith("/шире"):
        show_wider(line.split(maxsplit=1)[1].strip() if " " in line else "")
        return True
    if low == "/id" or low.startswith("/id "):
        show_chunk_by_id(line.split(maxsplit=1)[1].strip() if " " in line else "")
        return True
    if low.startswith(("/дальше", "/ещё", "/еще", "/next", "/следующие")):
        show_next()
        return True
    if low.startswith(("/open", "/о", "/док", "/документ")):
        word = line.split(maxsplit=1)
        open_source(word[1].strip() if len(word) > 1 else "")
        return True
    if low.startswith(("/чанки", "/chunks", "/чтзчанки", "/слои")):
        # режим «всё по одному ЧТЗ»: сводная карточка доработки, кэш метаданных,
        # текст ЧТЗ по разделам и обсуждения — каждым слоем можно открыть через /id N
        rest = line.split(maxsplit=1)[1].strip() if " " in line else ""
        codes = fr_card.codes_in(rest) or ([fr_card.norm_code(rest)] if rest else [])
        if not codes:
            con_out.print(Text("укажите код ЧТЗ или ФР: /чанки МВА06 · /чанки СКЛ03",
                               style="yellow"))
            return True
        for code in codes[:3]:
            if con_out.is_terminal:
                # сразу интерактивный просмотр (листание, [О] документ, [Ч]/[Л]), без «напиши /open»
                browse_chtz(code)
                continue
            ov = fr_card.chtz_overview(code)
            code_shown = ov.get("code") or code
            body = fr_card.format_overview(ov)
            con_out.print(Panel(Text(body, overflow="fold"), border_style="blue",
                                title=f"Слои ЧТЗ {code_shown}", title_align="left"))
            if ov.get("url"):
                print_links([(f"ЧТЗ {code_shown}", ov["url"])])
            doc_path = _source_file({"source": "project", "chtz": code_shown})
            if doc_path:
                con_out.print(Text(f"документ: {os.path.basename(doc_path)} · "
                                   f"/open {code_shown} — открыть в Word", style="dim"))
        return True
    if low.startswith("/fr"):
        rest = line[3:].strip()
        codes = fr_card.codes_in(rest) or ([fr_card.norm_code(rest)] if rest else [])
        if not codes:
            con_out.print(Text("укажите код: /fr ПРД43", style="yellow"))
            return True
        for code in codes[:4]:
            card = fr_card.build(code)
            text = fr_card.to_text(card, max_discussions=5)
            # ссылки берём из данных карточки, а не из текста: в тексте URL уже заменён на «↗»
            urls = []
            chtz = card.get("chtz") or {}
            if chtz.get("url"):
                urls.append((f"ЧТЗ {chtz.get('code') or ''}".strip(), chtz["url"]))
            for m in chtz.get("mentioned") or []:
                if m.get("url"):
                    urls.append((f"упомянуто в ЧТЗ {m.get('code') or ''}".strip(), m["url"]))
            for d in card.get("discussions") or []:
                if d.get("url"):
                    urls.append((f"{d.get('date') or ''} {d.get('origin') or ''}".strip(), d["url"]))
            body = URL_RE.sub("↗", text)            # в тексте остаётся метка, а не длинный URL
            con_out.print(Panel(Text(body, overflow="fold"),
                                border_style="magenta", title=f"Карточка {code}", title_align="left"))
            print_links(urls)
            card_id = card.get("chtz_card_id")
            chtz_code = (card.get("chtz") or {}).get("code") or ""
            hint = []
            if card_id:
                hint.append(f"/id {card_id} — состав доработки (карточка ЧТЗ)")
            if chtz_code:
                hint.append(f"/чанки {chtz_code} — все слои ЧТЗ: карточка, объекты, текст, обсуждения")
                hint.append(f"/open {chtz_code} — открыть документ ЧТЗ в Word")
            if hint:
                con_out.print(Text("  " + " · ".join(hint), style="dim"))
        return True
    if low.startswith("/where") or low.startswith("/attr"):
        rest = line.split(maxsplit=1)[1].strip() if " " in line else ""
        codes = fr_card.codes_in(rest) or ([fr_card.norm_code(rest)] if rest else [])
        if not codes:
            con_out.print(Text("укажите код: /where СЕБ07", style="yellow"))
            return True
        for code in codes[:3]:
            attrs = doc_attrs.attrs_for_code(code)
            con_out.print(Panel(Text(doc_attrs.format_attrs(code, attrs), overflow="fold"),
                                border_style="green", title=f"Где в интерфейсе: {code}",
                                title_align="left"))
            print_links([(f"ЧТЗ {a['chtz']}", a["url"]) for a in attrs if a.get("url")])
        return True
    if low.startswith("/obj"):
        rest = line[4:].strip()
        codes = fr_card.codes_in(rest) or ([fr_card.norm_code(rest)] if rest else [])
        if not codes:
            con_out.print(Text("укажите код: /obj СКЛ03", style="yellow"))
            return True
        for code in codes[:3]:
            info = code_objects.objects_for_code(code)
            con_out.print(Panel(Text(code_objects.format_objects(info), overflow="fold"),
                                border_style="cyan", title=f"Объекты {code}", title_align="left"))
            print_links([(f"ЧТЗ {r['chtz']}", r["url"]) for r in info["chtz_rows"] if r.get("url")])
        return True
    if low == "/scope" or low.startswith(("/scope ", "/срез", "/фильтр", "/только")):
        set_scope(line.split(maxsplit=1)[1].strip() if " " in line else "")
        return True
    if low == "/c" or low.startswith(("/c ", "/chunk", "/текст", "/фрагмент")):
        show_chunk(line.split(maxsplit=1)[1].strip() if " " in line else "")
        return True
    if low.startswith(("/analyze", "/анализ")):
        analyze_last(line.split(maxsplit=1)[1].strip() if " " in line else "")
        return True
    if low.startswith("/research"):
        rest = line.split(maxsplit=1)[1].strip() if " " in line else ""
        if not rest:
            con_out.print(Text("напишите вопрос: /исследование какие результаты оценки "
                               "предусмотрены программой", style="yellow"))
        else:
            research_question(rest)
        return True
    if low.startswith("/find"):
        rest = line[5:].strip()
        if rest:
            plain_search(rest, k=8)
        return True
    return False


OBJECT_WORDS = ("объект", "список", "затрагива", "доработ", "что меняем", "состав")
WHERE_WORDS = ("раздел интерфейс", "в каком разделе", "где в интерфейсе", "где находится",
               "расположен", "путь в меню", "в каком меню", "навигац")


def ask_question(question: str) -> None:
    global HISTORY, OFFLINE, LAST_QUERY
    started = time.time()
    LAST_QUERY = question          # подсветка в /c идёт по последнему запросу
    codes = fr_card.codes_in(question)
    verified = ""
    if codes and any(w in question.lower() for w in WHERE_WORDS):
        for code in codes[:2]:
            attrs = doc_attrs.attrs_for_code(code)
            if attrs:
                con_out.print(Panel(Text(doc_attrs.format_attrs(code, attrs), overflow="fold"),
                                    border_style="green",
                                    title=f"Где в интерфейсе: {code}", title_align="left"))
                print_links([(f"ЧТЗ {a['chtz']}", a["url"]) for a in attrs if a.get("url")])
                verified = doc_attrs.format_attrs(code, attrs)
    if codes and any(w in question.lower() for w in OBJECT_WORDS):
        for code in codes[:2]:
            info = code_objects.objects_for_code(code)
            if info["objects"] or info["detailed"]:
                con_out.print(Panel(Text(code_objects.format_objects(info), overflow="fold"),
                                    border_style="cyan", title=f"Полный список объектов {code}",
                                    title_align="left"))
                print_links([(f"ЧТЗ {r['chtz']}", r["url"]) for r in info["chtz_rows"] if r.get("url")])
    if OFFLINE:
        plain_search(question)
        return
    history = dialog_context.filter_history(HISTORY, question)
    try:
        result = ask_mod.ask(question, k=K, history=history, model=config.ANSWER_MODEL,
                             verified=verified or None, **scopes.params(SCOPE))
    except Exception as e:                       # нет сети / провайдер недоступен
        con_out.print(Text(f"синтез ответа недоступен ({type(e).__name__}) — нет связи с провайдером "
                           "модели. Поиск локальный, он работает: показываю фрагменты. "
                           "Дальше сессия идёт в режиме «только поиск» (/online вернёт синтез).",
                           style="yellow"))
        OFFLINE = True
        plain_search(question)
        return
    result.setdefault("elapsed", time.time() - started)
    show_answer(result)
    try:
        con = store.connect()
        store.add_dialog(con, chat_id=0, user_id=0, question=question,
                         answer=result.get("answer", ""))
        HISTORY = store.last_dialog(con, chat_id=0, user_id=0, limit=2)
        con.close()
    except Exception:
        pass


def analyze_last(hint: str = "") -> None:
    """Разбор моделью УЖЕ показанной выдачи: /analyze [уточнение].

    Поиск не повторяется — иначе модель получает другие фрагменты, и номера источников
    в ответе расходятся с тем, что пользователь видит на экране (/c S3 показал бы чужой текст).
    """
    global LAST_GROUPS, HISTORY
    if not LAST_HITS:
        con_out.print(Text("нечего разбирать: сначала задайте вопрос или /find, "
                           "затем /анализ", style="yellow"))
        return
    question = LAST_QUERY or ""
    started = time.time()
    history = dialog_context.filter_history(HISTORY, question)
    con_out.print(Text(f"разбираю моделью выдачу по запросу: {question[:90]}…"
                       if len(question) > 90 else
                       f"разбираю моделью выдачу по запросу: {question}", style="dim"))
    try:
        result = ask_mod.answer_from_hits(list(LAST_HITS), question,
                                          model=config.ANSWER_MODEL, history=history,
                                          hint=hint or None)
    except Exception as e:                   # нет сети / провайдер недоступен
        con_out.print(Text(f"анализ недоступен ({type(e).__name__}: {e}) — нет связи с "
                           f"провайдером модели; фрагменты остаются доступны через /c N",
                           style="yellow"))
        return
    result.setdefault("elapsed", time.time() - started)
    show_answer(result)
    try:
        con = store.connect()
        store.add_dialog(con, chat_id=0, user_id=0, question=question,
                         answer=result.get("answer", ""))
        HISTORY = store.last_dialog(con, chat_id=0, user_id=0, limit=2)
        con.close()
    except Exception:
        pass


def research_question(question: str) -> None:
    """`/исследование` — план, поиски по аспектам и ответ по разделам.

    План и прогресс печатаются по ходу: исследование идёт десятки секунд, и
    молчащий экран читается как зависание. Ответ и источники показывает
    `show_answer` — та же вёрстка, что у обычного вопроса.
    """
    from . import research as research_mod
    if not research_mod.enabled():
        con_out.print(Text("режим «исследование» выключен в профиле (research.enabled)",
                           style="yellow"))
        return
    global HISTORY, LAST_QUERY
    started = time.time()
    LAST_QUERY = question

    def emit(name: str, payload: dict) -> None:
        if name == "plan":
            con_out.print(Panel(Text(research_mod.format_plan(payload), overflow="fold"),
                                border_style="cyan", title="План исследования",
                                title_align="left"))
        elif name == "progress":
            note = " · уточнение" if payload.get("refine") else ""
            con_out.print(Text(f"  ищу {payload.get('i')}/{payload.get('n')}: "
                               f"«{payload.get('q')}»{note}", style="dim"))

    try:
        result = research_mod.run(question, k=K, lang=config.synth_language(),
                                  emit=emit, **scopes.params(SCOPE))
    except Exception as e:                   # нет сети / провайдер модели недоступен
        con_out.print(Text(f"исследование недоступно ({type(e).__name__}: {e}) — "
                           f"поиск локальный, он работает: /find {question}",
                           style="yellow"))
        return
    if result.get("coverage"):
        con_out.print(Text(research_mod.format_coverage(result["coverage"],
                                                        result.get("aspects_ok"),
                                                        result.get("aspects_total")),
                           style="dim"))
    result.setdefault("elapsed", time.time() - started)
    show_answer(result)
    try:
        con = store.connect()
        store.add_dialog(con, chat_id=0, user_id=0, question=question,
                         answer=result.get("answer", ""))
        HISTORY = store.last_dialog(con, chat_id=0, user_id=0, limit=2)
        con.close()
    except Exception:
        pass


def warmup_local_model() -> None:
    """Поднять локальную bge-m3 при старте, а не на первом вопросе.

    Загрузка 568-МБ ONNX-модели занимает ~2,5 с и столько же RAM — если делать это
    лениво, первый вопрос в офлайне ждёт её дольше, чем идёт сам поиск. Прогрев идёт
    в отдельном потоке: баннер и команды (/obj, /fr) доступны сразу.
    """
    import threading
    from . import embed as embed_mod
    if embed_mod.backend() != "local":
        return
    con_out.print(Text("прогреваю локальную модель bge-m3 (CPU)…", style="dim"))

    def _run() -> None:
        try:
            embed_mod.embed_texts(["прогрев локальной модели"])
            # о готовности не сообщаем: печать из фонового потока перебивает строку ввода,
            # а к моменту первого вопроса модель и так загружена
        except Exception as e:
            con_out.print(Text(f"локальная модель не поднялась: {type(e).__name__}: {e}",
                               style="yellow"))

    threading.Thread(target=_run, daemon=True, name="bge-warmup").start()


def main() -> int:
    global SCOPE
    if OFFLINE:
        # локальные эмбеддинги: поиск работает без провайдера и без интернета
        os.environ.setdefault("KB_EMBED", "local")
    if os.environ.get("KB_SCOPE"):
        scope, err = scopes.resolve(os.environ["KB_SCOPE"])
        if not err:
            SCOPE = scope
    con_out.print(Panel(
        Text.from_markup(f"[bold]База знаний {project_config.project_name()}[/bold]\n"
                         "печатайте вопрос и нажмите Enter · [cyan]/help[/cyan] — команды · "
                         "[cyan]/q[/cyan] — выход\n"
                         "режим: [yellow]только поиск[/yellow] · "
                         "[cyan]/анализ[/cyan] — разбор выдачи моделью · "
                         "[cyan]/c N[/cyan] — полный текст фрагмента · "
                         "[cyan]/scope[/cyan] — срез поиска · "
                         "[cyan]/online[/cyan] — авто-ответ модели\n"
                         f"срез: [bold]{scopes.label(SCOPE)}[/bold]"),
        border_style="cyan", title_align="left"))
    warmup_local_model()
    while True:
        try:
            line = input("\nВы: ").strip()
        except (EOFError, KeyboardInterrupt):
            con_out.print(Text("\nдо связи", style="dim"))
            return 0
        if not line:
            continue
        # запрос печатаем жёлтым и отделяем линией: эхо input() остаётся белым и сливается
        # с ответом. В пайпе prompt input() уже ушёл в stdout — второй раз не печатаем
        if con_out.is_terminal:
            con_out.file.write("\x1b[1A\x1b[2K")     # стереть строку, оставленную input()
            con_out.file.flush()
            con_out.print(Text(f"Вы: {line}", style="bold yellow"), overflow="fold")
            con_out.print(Rule(style="yellow"))
        try:
            if handle_command(line):
                continue
            # карточка — только если запрос состоит ИЗ ОДНОГО кода («ЗКП37», «ЗКП 37»)
            # и срез не задан. В срезе код — обычный поисковый запрос: на «/срез почта» +
            # «ааб04» нужны письма с упоминанием, а не карточка требования.
            only_code = fr_card.codes_in(line)
            if len(only_code) == 1 and SCOPE is None:
                residual = re.sub(r"[А-ЯЁA-Z]{2,4}[\s._-]?\d{1,3}(?:[._]\d{1,2})?", " ",
                                  line, flags=re.I)
                if not re.search(r"[А-Яа-яA-Za-z]", residual):
                    handle_command(f"/fr {only_code[0]}")
                    continue
            ask_question(line)
        except SystemExit:
            con_out.print(Text("до связи", style="dim"))
            return 0
        except Exception as e:
            con_out.print(Text(f"ошибка: {type(e).__name__}: {e}", style="red"))


if __name__ == "__main__":
    raise SystemExit(main())
