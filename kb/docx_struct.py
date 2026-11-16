# -*- coding: utf-8 -*-
"""Чанкинг ЧТЗ по реальной структуре docx, а не по эвристикам из txt.

Зачем: в docx разделы размечены стилями (`Heading 1/2/3`), подписи — `Caption`,
таблицы — объектами Table. Эвристика по плоскому тексту этого не видит и рвёт документ
не там, где кончается смысл (подзаголовок «Порядок формирования отчета» оставался внутри
предыдущего раздела).

Правила:
  • границы чанков — по заголовкам, путь разделов в префиксе («H1 → H2 → H3»);
  • раздел целиком в один чанк, если он влезает в лимит токенов модели; иначе режется;
  • таблица остаётся в тексте (чтобы абзац не терял смысл), а если она большая —
    дополнительно идёт отдельным чанком, и в тексте на её месте стоит сноска
    «[Таблица N (строк): шапка — вынесена отдельным чанком]»;
  • реквизиты документа (первая таблица «ключ — значение») собираются в чанк-паспорт.
"""
from __future__ import annotations

import re
from pathlib import Path

HEADING_PREFIX = ("heading", "заголовок")
# шаблонные блоки документа — требований не несут, в индекс не идут
NOISE = ("от заказчика", "должность / роль в проекте", "расшифровка подписи",
         "лист согласования", "регистрация изменений")
LARGE_TABLE_ROWS = 8
SMALL = 60          # символов: обрывок не тянет на чанк


def _is_heading(p) -> int:
    """Уровень заголовка по стилю (0 — не заголовок)."""
    name = (p.style.name or "").lower()
    if not name.startswith(HEADING_PREFIX):
        return 0
    m = re.search(r"(\d+)", name)
    return int(m.group(1)) if m else 1


W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _para_text(p_el) -> str:
    """Текст одного абзаца, включая отслеживаемые вставки (w:ins) и гиперссылки.

    python-docx (paragraph.text) читает только прямые w:r и теряет w:ins — а именно так
    в ЧТЗ лежат правки, выделенные жёлтым. Пробелы внутри абзаца нормализуем, но границы
    абзацев сохраняем: в ячейках это отдельные строки, и склеивать их нельзя.
    """
    parts = []
    for node in p_el.iter():
        if node.tag == W + "t" and node.text:
            parts.append(node.text)
        elif node.tag == W + "tab":
            parts.append(" ")
    return " ".join("".join(parts).split())


def _xml_text(el) -> str:
    """Текст блока: абзацы через перевод строки, внутри абзаца — нормализованные пробелы."""
    paras = [t for p in el.iter(W + "p") if (t := _para_text(p))]
    if paras:
        return "\n".join(paras)
    parts = []
    for node in el.iter():
        if node.tag == W + "t" and node.text:
            parts.append(node.text)
        elif node.tag == W + "tab":
            parts.append(" ")
    return " ".join("".join(parts).split())


def _cell_is_numbered(cell) -> bool:
    """Ячейка с автонумерацией Word (w:numPr): номер не хранится в тексте."""
    return "<w:numPr" in cell._tc.xml


def _table_rows(tbl) -> list[list[str]]:
    rows = []
    numbered_cols: set[int] = set()
    for ri, r in enumerate(tbl.rows):
        cells = [_xml_text(c._tc) for c in r.cells]
        if ri == 0:
            # определяем колонки с автонумерацией: в шапке «№», в данных numPr без текста
            for ci, cell in enumerate(r.cells):
                if _cell_is_numbered(cell) or cells[ci].strip() in ("№", "N", "No"):
                    numbered_cols.add(ci)
        # автонумерацию (№) НЕ восстанавливаем: номера строк в чанке не нужны,
        # колонка просто выпадет как пустая (см. _drop_empty_columns)
        # объединённые ячейки дублируются — схлопываем подряд идущие одинаковые
        out = []
        for c in cells:
            if not out or out[-1] != c:
                out.append(c)
        rows.append(out)
    return rows


def _drop_empty_columns(rows: list[list[str]], has_header: bool) -> list[list[str]]:
    """Убрать колонки, пустые во ВСЕХ строках данных.

    В ЧТЗ у таблиц часто есть колонка «№», которая в данных не заполнена. Если её
    выкинуть только из строк — шапка и тело разъезжаются (в шапке «№» есть, в теле нет).
    Поэтому колонка убирается либо везде, либо нигде.
    """
    if not rows:
        return rows
    width = max(len(r) for r in rows)
    body = rows[1:] if has_header else rows
    keep = []
    for i in range(width):
        filled = any(i < len(r) and r[i].strip() for r in body)
        if filled:
            keep.append(i)
    if len(keep) == width:
        return rows
    return [[r[i] if i < len(r) else "" for i in keep] if len(keep) else r for r in rows]


def _render_table(rows: list[list[str]], has_header: bool = True) -> str:
    """Строки таблицы с сохранением позиций колонок (пустые ячейки — «—»)."""
    rows = _drop_empty_columns(rows, has_header)
    out = []
    for r in rows:
        # переносы внутри ячейки сохраняли смысл, но ломают табличный формат «a | b»:
        # внутри ячейки превращаем их в «; », между строками — оставляем переводом строки
        cells = [(c.strip().replace("\n", "\n    ") or "—") for c in r]
        if any(c != "—" for c in cells):
            out.append(" | ".join(cells))
    return "\n".join(out)


def _is_header_row(tbl, idx: int = 0) -> bool:
    """Шапка таблицы: обычно жирная, с заливкой или капсом.

    Нет шапки только в редких случаях — например, таблица реквизитов на титуле ЧТЗ.
    """
    if idx >= len(tbl.rows):
        return False
    row = tbl.rows[idx]
    for cell in row.cells:
        if "w:shd" in cell._tc.xml:
            return True
        for para in cell.paragraphs:
            for run in para.runs:
                rpr = run._element.rPr
                if rpr is not None and rpr.find(W + "b") is not None:
                    return True
    texts = [c.text.strip() for c in row.cells if c.text.strip()]
    if texts and all(t == t.upper() and any(ch.isalpha() for ch in t) for t in texts):
        return True
    return False


def _table_head(rows: list[list[str]], has_header: bool = True) -> str:
    if not rows or not has_header:
        return ""
    return ", ".join(c for c in rows[0] if c)[:120]


def parse_docx(path: str | Path) -> list[dict]:
    """Последовательность блоков: {kind, level, text, section, table_no}."""
    from docx import Document
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    doc = Document(str(path))
    blocks: list[dict] = []
    stack: list[tuple[int, str]] = []       # (уровень, заголовок)
    table_no = 0
    last_caption = ""
    last_text = ""

    def path_str() -> str:
        return " → ".join(t for _, t in stack)

    for child in doc.element.body.iterchildren():
        if child.tag.endswith("}p"):
            p = Paragraph(child, doc)
            text = _xml_text(p._p)
            if not text:
                continue
            lvl = _is_heading(p)
            style = (p.style.name or "").lower()
            if lvl:
                while stack and stack[-1][0] >= lvl:
                    stack.pop()
                stack.append((lvl, text))
                blocks.append({"kind": "heading", "level": lvl, "text": text,
                               "section": path_str()})
                last_caption = ""
                continue
            if style.startswith("caption"):
                last_caption = text
                blocks.append({"kind": "caption", "text": text, "section": path_str()})
                continue
            if any(w in text.lower() for w in NOISE):
                continue
            last_text = text
            blocks.append({"kind": "text", "text": text, "section": path_str()})
        elif child.tag.endswith("}tbl"):
            tbl = Table(child, doc)
            rows = _table_rows(tbl)
            if not rows:
                continue
            flat = " ".join(" ".join(r) for r in rows).lower()
            if any(w in flat for w in NOISE):
                continue
            table_no += 1
            blocks.append({"kind": "table", "rows": rows, "table_no": table_no,
                           "caption": last_caption, "lead": last_text,
                           "has_header": _is_header_row(tbl),
                           "section": path_str()})
            last_caption = ""
            last_text = ""
    return blocks


def _size(text: str, count_tokens) -> int:
    return count_tokens(text) if count_tokens else len(text)


def _split(text: str, limit: int, count_tokens) -> list[str]:
    if _size(text, count_tokens) <= limit:
        return [text]
    sents = re.split(r"(?<=[.!?…;])\s+", text)
    out, buf, cur = [], [], 0
    for s in sents:
        parts = [s]
        if _size(s, count_tokens) > limit:
            parts, word_buf, wcur = [], [], 0
            for w in s.split():
                pieces = [w] if _size(w, count_tokens) <= limit else [w[:limit]]
                for piece in pieces:
                    n = _size(piece, count_tokens)
                    if word_buf and wcur + n > limit:
                        parts.append(" ".join(word_buf))
                        word_buf, wcur = [], 0
                    word_buf.append(piece)
                    wcur += n
            if word_buf:
                parts.append(" ".join(word_buf))
        for piece in parts:
            n = _size(piece, count_tokens)
            if buf and cur + n > limit:
                out.append(" ".join(buf))
                buf, cur = [], 0
            buf.append(piece)
            cur += n
    if buf:
        out.append(" ".join(buf))
    return out


def _header(chtz: str, fr: str, topic: str) -> str:
    """Заголовок документа для каждого чанка: привязка к ЧТЗ и ФР."""
    parts = []
    if chtz:
        parts.append(f"ЧТЗ {chtz}")
    if fr:
        parts.append(f"ФР {fr}")
    title = (topic or "").strip()
    for code in ([chtz] if chtz else []) + [x.strip() for x in str(fr).split(",") if x.strip()]:
        if code:
            title = title.replace(code, " ")
    title = " ".join(title.split())
    if title:
        parts.append(title)
    return ". ".join(parts)


def chunk_docx(path: str | Path, count_tokens=None, target_tokens: int = 380,
               hard_max_tokens: int = 460, chtz: str = "", fr: str = "",
               topic: str = "") -> list[dict]:
    """Чанки по разделам docx. Возвращает [{text, section, kind}]."""
    blocks = parse_docx(path)
    out: list[dict] = []
    buf: list[str] = []
    buf_section = ""
    buf_len = 0

    def flush() -> None:
        nonlocal buf, buf_len, buf_section
        if buf:
            out.append({"kind": "text", "section": buf_section, "text": "\n".join(buf)})
        buf, buf_len, buf_section = [], 0, ""

    for b in blocks:
        sec = b.get("section") or ""
        if b["kind"] == "heading":
            flush()
            buf_section = sec
            continue                     # заголовок живёт в префиксе раздела
        if b["kind"] == "caption":
            # подпись — это осмысленный текст («Рисунок …», «Таблица …»): оставляем в потоке
            if buf_section != sec and buf:
                flush()
            buf_section = sec
            buf.append(b["text"])
            buf_len += _size(b["text"], count_tokens)
            continue
        if b["kind"] == "table":
            rows = b["rows"]
            rendered = _render_table(rows)
            has_header = b.get("has_header", True)
            # сначала убираем колонки без данных (напр. «№» с автонумерацией Word),
            # и только потом берём шапку — иначе шапка и тело разъезжаются
            rows = _drop_empty_columns(rows, has_header)
            head = _table_head(rows, has_header)
            cap = f" «{b['caption']}»" if b.get("caption") else ""
            # если таблица влезает вместе с предшествующим текстом — держим их вместе:
            # таблица почти всегда иллюстрирует абзац перед ней, порознь смысл теряется
            if buf and buf_section == sec:
                # заголовок таблицы нужен и когда она остаётся внутри текста
                # тело рендерится целиком со шапкой — перечислять колонки не нужно (дубль)
                inline_title = f"Таблица {b['table_no']}{cap}."
                cand = "\n".join(buf + [inline_title, rendered])
                if _size(cand, count_tokens) <= (hard_max_tokens if count_tokens else 1500):
                    buf.append(inline_title)
                    buf.append(rendered)
                    buf_len += _size(inline_title + "\n" + rendered, count_tokens)
                    continue
            large = len(rows) >= LARGE_TABLE_ROWS
            if large and head:
                table_title = f"Таблица {b['table_no']}{cap} (колонки: {head})."
                title = table_title
                lead = (b.get("lead") or "").strip()
                # таблица без собственного заголовка: фраза перед ней — часть её смысла.
                # Переносим её в чанк таблицы и убираем из предыдущего чанка: там она
                # обрывается на двоеточии и создаёт ложное ожидание перечисления.
                if lead and len(lead) <= 250:
                    title = f"{lead}\n{title}"
                    # фраза могла попасть в буфер отдельным абзацем или внутрь склейки
                    removed = False
                    for j in range(len(buf) - 1, -1, -1):
                        if buf[j].strip() == lead.strip():
                            buf.pop(j)
                            removed = True
                            break
                    if not removed and buf and lead.strip() in buf[-1]:
                        buf[-1] = buf[-1].replace(lead.strip(), "").strip()
                        if not buf[-1]:
                            buf.pop()
                    buf_len = _size("\n".join(buf), count_tokens)
                # сноски не ставим: для векторизации они бесполезны, поиск и так
                # вернёт чанк таблицы следующей записью
                flush()
                body_rows = rows[1:] if has_header else rows
                # сначала нарезаем на части, чтобы знать их общее количество
                parts: list[list[str]] = []
                part: list[str] = []
                for r in body_rows:
                    rendered_row = " | ".join((c.strip().replace("\n", "\n    ") or "—") for c in r)
                    cand = title + "\n" + "\n".join(part + [rendered_row])
                    if part and _size(cand, count_tokens) > hard_max_tokens:
                        parts.append(part)
                        part = []
                    part.append(rendered_row)
                if part:
                    parts.append(part)
                total = len(parts)
                lead_part = title[: len(title) - len(table_title)].strip() if title != table_title else ""
                for pi, part_rows in enumerate(parts, 1):
                    head_txt = title
                    if total > 1:
                        body_title = (f"Таблица {b['table_no']}, часть {pi} из {total}"
                                      f"{cap} (колонки: {head})." if head else
                                      f"Таблица {b['table_no']}, часть {pi} из {total}{cap}.")
                        # вводная фраза относится к таблице, а не к её первой части
                        head_txt = f"{lead_part}\n{body_title}" if (lead_part and pi == 1) else body_title
                    out.append({"kind": "table", "section": sec, "table_no": b["table_no"],
                                "caption": b.get("caption") or "", "part": pi,
                                "text": head_txt + "\n" + "\n".join(part_rows)})
                continue
            # не влезла вместе с текстом, но и выносить не обязательно — начинаем новый чанк
            # (заголовок таблицы обязателен всегда: иначе таблица «безымянная»)
            flush()
            buf_section = sec
            head_txt = f"Таблица {b['table_no']}{cap}."
            lead = (b.get("lead") or "").strip()
            if lead and len(lead) <= 250:
                head_txt = f"{lead}\n{head_txt}"
                for j in range(len(buf) - 1, -1, -1):
                    if buf[j].strip() == lead.strip():
                        buf.pop(j)
                        break
            buf.append(head_txt)
            buf.append(rendered)
            buf_len = _size(head_txt + "\n" + rendered, count_tokens)
            continue

        text = b["text"]
        if b["section"] != sec and buf:
            flush()
        buf_section = sec
        # склеиваем до ЖЁСТКОГО лимита (с запасом под префикс ~40 токенов): рвать
        # смысловой блок на «мягком» пороге незачем — 328+123 токена влезают вместе
        soft = (hard_max_tokens - 40) if count_tokens else 1400
        for piece in _split(text, hard_max_tokens if count_tokens else 1400, count_tokens):
            if buf and buf_len + _size(piece, count_tokens) > soft:
                flush()
                buf_section = sec
            buf.append(piece)
            buf_len += _size(piece, count_tokens)
    flush()

    # паспорт документа: первая таблица «ключ — значение» + заголовки верхнего уровня
    pass_rows = None
    for b in blocks:
        if b["kind"] == "table":
            rows = b["rows"]
            if rows and all(len(r) <= 2 for r in rows) and len(rows) >= 3:
                pass_rows = rows
                break
    # паспорт: реквизиты из первой таблицы + атрибуты из текста документа
    # («Наименование: …», «Расположение: …» живут в теле раздела, а не в таблице)
    ATTR_KEYS = ("наименование", "расположение", "отборы", "тип", "вид", "период",
                 "макет", "форма", "раздел", "подсистема", "путь")
    attr_pairs: list[tuple[str, str]] = []
    for b in blocks:
        if b["kind"] != "text":
            continue
        for line in (b.get("text") or "").split("\n"):
            m = re.match(r"^([А-ЯЁA-Z][А-ЯЁа-яёA-Za-z ]{2,28}):\s*(.+)$", line.strip())
            if not m:
                continue
            key, val = m.group(1).strip(), m.group(2).strip().rstrip(".")
            if any(key.lower().startswith(k) for k in ATTR_KEYS):
                if not any(key.lower() == k.lower() for k, _ in attr_pairs):
                    attr_pairs.append((key, val))
    pass_items = [f"{r[0]}: {r[1]}" for r in (pass_rows or []) if len(r) >= 2]
    pass_items += [f"{k}: {v}" for k, v in attr_pairs]
    if pass_items:
        txt = "Реквизиты документа: " + "; ".join(pass_items)
        if any(k.lower().startswith("расположение") for k, _ in attr_pairs):
            txt += " Раздел интерфейса, путь в меню, навигация: где находится документ."
        out.append({"kind": "passport", "section": "", "text": txt})

    # оглавление одним чанком
    heads = [b["text"] for b in blocks if b["kind"] == "heading"]
    uniq = []
    for h in heads:
        if h not in uniq:
            uniq.append(h)
    if len(uniq) >= 2:
        out.append({"kind": "toc", "section": "",
                    "text": "Разделы документа: " + "; ".join(uniq[:25]) + "."})

    # склейка соседних мелких чанков одного раздела: разрыв ради лимита, который
    # на самом деле не достигается, только теряет смысл
    merged: list[dict] = []
    soft = (hard_max_tokens - 40) if count_tokens else 1300
    for c in out:
        if merged:
            prev = merged[-1]
            same_sec = (prev.get("section") or "") == (c.get("section") or "")
            both_fine = prev["kind"] in ("text", "table") and c["kind"] in ("text", "table")
            total = _size(prev["text"] + "\n" + c["text"], count_tokens)
            if same_sec and both_fine and total <= soft:
                prev["text"] = prev["text"] + "\n" + c["text"]
                prev["kind"] = "text" if "text" in (prev["kind"], c["kind"]) else "table"
                prev["tables"] = (prev.get("tables") or 0) + (1 if c["kind"] == "table" else 0)
                continue
        merged.append(c)
    out = merged

    # наследование метаданных документа: без префикса чанк не находится по коду ЧТЗ/ФР
    head = _header(chtz, fr, topic)
    # сколько чанков приходится на каждый раздел — чтобы пометить «часть N из M»
    sec_counts: dict[str, int] = {}
    for c in out:
        s = (c.get("section") or "").strip()
        if s and c["kind"] in ("text", "table"):
            sec_counts[s] = sec_counts.get(s, 0) + 1
    seen: dict[str, int] = {}
    for c in out:
        pre = []
        if head:
            pre.append(head)
        sec = (c.get("section") or "").strip()
        if sec and c["kind"] in ("text", "table"):
            seen[sec] = seen.get(sec, 0) + 1
            if sec_counts.get(sec, 1) > 1:
                pre.append(f"Раздел: {sec}, часть {seen[sec]} из {sec_counts[sec]}")
            else:
                pre.append(f"Раздел: {sec}")
        if pre:
            c["text"] = "[" + " · ".join(pre) + "]\n" + c["text"]

    # лимит модели 512 токенов: префикс с длинным путём раздела может «съесть» запас,
    # поэтому проверяем итог и при превышении режем по предложениям (с тем же префиксом)
    if count_tokens:
        fixed: list[dict] = []
        for c in out:
            if count_tokens(c["text"]) <= 512:
                fixed.append(c)
                continue
            m = re.match(r"^(\[[^\]]+\]\n)", c["text"])
            prefix, body = (m.group(1), c["text"][m.end():]) if m else ("", c["text"])
            budget = 512 - (count_tokens(prefix) if prefix else 0) - 8
            for piece in _split(body, budget, count_tokens):
                fixed.append({**c, "text": prefix + piece})
        out = fixed
    return out


if __name__ == "__main__":
    import sys

    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from kb import local_embed

    if len(sys.argv) < 2:
        raise SystemExit("укажите файл: python -m kb.docx_struct <путь.docx>")
    p = sys.argv[1]
    chunks = chunk_docx(p, count_tokens=local_embed.count_tokens)
    kinds: dict[str, int] = {}
    for c in chunks:
        kinds[c["kind"]] = kinds.get(c["kind"], 0) + 1
    toks = [local_embed.count_tokens(c["text"]) for c in chunks]
    print(f"чанков: {len(chunks)} {kinds}; токены: макс {max(toks)}, сумма {sum(toks)}")
    for i, c in enumerate(chunks):
        print(f"\n#{i} {c['kind']} · {local_embed.count_tokens(c['text'])} ток. · "
              f"раздел: {c['section'][:60] or '—'}")
        print("  " + " ".join(c["text"].split())[:180])
