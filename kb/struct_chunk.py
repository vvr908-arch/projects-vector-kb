# -*- coding: utf-8 -*-
"""Структурный чанкинг проектных документов (ЧТЗ, отчёты моделирования, регламенты).

Почему не «по 1000 символов»: такой рез рвёт таблицы и отрывает значения от заголовков,
а строка-атрибут («Расположение: Финансовый результат → …») размывается в большом куске
текста и перестаёт находиться по вопросу «где это в интерфейсе». В итоге факт в документе
есть, а поиск его не достаёт.

Правила:
  • делим по абзацам (пустая строка или одиночный \\n), а не по счётчику символов;
  • **таблица — отдельный чанк** (≥2 подряд строк с разделителем « | » или «\\t»);
  • **строка-атрибут** «Ключ: значение» (Наименование, Расположение, Отборы, …) — отдельный
    короткий чанк: он самодостаточен и должен находиться точно;
  • заголовок раздела запоминается и префиксуется к тексту чанка («[Раздел: …]») и кладётся
    в meta.section — так чанк отвечает не только «что», но и «в каком разделе»;
  • соседние абзацы склеиваются до target_chars, но не через границу раздела/таблицы.
"""
from __future__ import annotations

import re

ATTR_KEYS = (
    "наименование", "расположение", "отборы", "отбор", "период", "тип", "вид", "версия",
    "код", "ссылка", "ответственный", "автор", "исполнитель", "макет", "форма", "команда",
    "раздел", "подсистема", "путь", "назначение",
)
HEADER_HINTS = (
    "раздел", "структура", "требования", "требуемые доработки", "описание реализации",
    "описание", "назначение", "макет", "поля", "поля отчета", "отборы", "механизм",
    "перечень", "регистрация изменений", "список терминов", "лист согласования",
    "функциональные разрывы", "результат", "пример", "алгоритм", "ограничения", "итоги",
)
TABLE_SEP = re.compile(r"\s\|\s|\t")
ATTR_LINE = re.compile(r"^(?P<key>[А-ЯЁA-Z][А-ЯЁа-яёA-Za-z ]{2,28}):\s*(?P<val>.+)$")
NUMBERED = re.compile(r"^(?:\d+(?:\.\d+)*\.?|[IVX]+\.)\s+\S")
LIST_START = re.compile(r"^(?:[·•\-–—*]|\d+[).]\s|Рисунок|Рис\.|Таблица)")
# строки-инструкции похожи на заголовки (короткие, без точки), но раздел не открывают
INSTR_START = re.compile(
    r"^(?:поместить|получить|вывести|нажать|указать|заполнить|сформировать|проверить|"
    r"открыть|выбрать|установить|добавить|перейти|создать|результат|данные|значение|"
    r"если|для этого|далее|затем)\b", re.I)


SMALL_CHUNK_CHARS = 40    # обрывок короче — не отдельный чанк
SMALL_TABLE_ROWS = 5      # небольшую таблицу вообще не трогаем
LARGE_TABLE_ROWS = 8      # начиная с этого размера — ещё и отдельный чанк
MAX_TABLE_ROWS = 60


def _is_table_line(line: str) -> bool:
    return bool(TABLE_SEP.search(line)) and len(line) > 20


def _is_header(line: str) -> bool:
    s = line.strip()
    if not s or len(s) > 90:
        return False
    if "|" in s or "\t" in s:          # строка таблицы, а не заголовок раздела
        return False
    if INSTR_START.match(s):           # инструкция, а не заголовок раздела
        return False
    if s.rstrip().endswith(":"):       # «Макет:» — метка поля, не раздел
        return False
    if s.endswith((".", ";", ":", "?")) and not s.endswith(":"):
        return False
    if LIST_START.match(s):
        return False
    low = s.lower().strip(" .:")
    if NUMBERED.match(s) and len(s) < 90:
        # «64.4 in 2009 to 43.4 in 2013).6» — это предложение, а не пункт: после номера
        # идёт строчное слово или строка кончается цифрой в скобках
        num = re.match(r"^(?:\d+(?:\.\d+)*\.?|[IVX]+\.)", s)
        rest = s[num.end():].strip() if num else ""
        if rest[:1].isupper() and not re.search(r"\)\s*\d", s):
            return True
    if any(low.startswith(h) or low == h for h in HEADER_HINTS):
        return True
    # КАПС-строка без точки — почти наверняка заголовок
    letters = [c for c in s if c.isalpha()]
    return bool(letters) and sum(1 for c in letters if c.isupper()) / len(letters) > 0.7


def _table_caption(lines: list[str], start: int) -> str:
    """Подпись таблицы — строка перед ней («Таблица 3. …», «Отчёт о …»)."""
    j = start - 1
    while j >= 0 and not lines[j].strip():
        j -= 1
    if j < 0:
        return ""
    prev = lines[j].strip()
    if "|" in prev or "\t" in prev or len(prev) > 140:
        return ""
    low = prev.lower()
    if low.startswith(("таблица", "рисунок", "рис.")):
        return prev
    if not prev.endswith((".", ";")) and not _is_header(prev):
        return prev          # короткая подпись без точки
    return ""


def _table_cols(rows: list[str]) -> list[str]:
    """Шапка таблицы. Для таблиц «ключ | значение» шапки нет — возвращаем пусто."""
    if not rows:
        return []
    widths = [len(TABLE_SEP.split(r)) for r in rows]
    if widths and sum(1 for w in widths if w == 2) / len(widths) >= 0.8:
        return []                       # это пары «ключ — значение», не таблица с шапкой
    first = rows[0]
    cols = [c.strip().strip('"«»') for c in TABLE_SEP.split(first)]
    if len(cols) < 2:                 # шапка разъехалась по нескольким строкам
        for row in rows[:3]:
            parts = [c.strip() for c in TABLE_SEP.split(row)]
            if len(parts) > len(cols):
                cols = parts
    return [c for c in cols if c and len(c) < 60][:10]


def _attr_lines(block: str) -> list[tuple[str, str]]:
    out = []
    for line in block.split("\n"):
        m = ATTR_LINE.match(line.strip())
        if not m:
            continue
        key = m.group("key").strip().lower()
        if any(key == k or key.startswith(k + " ") for k in ATTR_KEYS):
            out.append((m.group("key").strip(), m.group("val").strip()))
    return out


def _doc_name(blocks: list[dict]) -> str:
    """Название документа/отчёта: первая строка-«Наименование», иначе первый заголовок."""
    for b in blocks:
        for line in b["text"].split("\n"):
            m = ATTR_LINE.match(line.strip())
            if m and m.group("key").strip().lower().startswith("наименование"):
                return m.group("val").strip().strip("«»\"")
    for b in blocks:
        if b["kind"] == "header" and len(b["text"]) < 90:
            return b["text"].strip()
    return ""


def _split_long(text: str, target: int) -> list[str]:
    """Абзац длиннее target — режем по предложениям (не по символам)."""
    sents = re.split(r"(?<=[.!?…;])\s+", text)
    out, buf, n = [], [], 0
    for s in sents:
        if len(s) > target:                 # «предложение» длиннее лимита (таблица/список)
            if buf:
                out.append(" ".join(buf))
                buf, n = [], 0
            cur = ""
            for word in s.split():
                if len(cur) + len(word) + 1 > target and cur:
                    out.append(cur)
                    cur = ""
                cur = f"{cur} {word}".strip()
            if cur:
                out.append(cur)
            continue
        if n + len(s) > target and buf:
            out.append(" ".join(buf))
            buf, n = [], 0
        buf.append(s)
        n += len(s) + 1
    if buf:
        out.append(" ".join(buf))
    return out


def _split_by_size(text: str, limit: int, size) -> list[str]:
    """Нарезать текст до лимита (в токенах или символах) по предложениям, затем по словам."""
    sents = re.split(r"(?<=[.!?…;])\s+", text)
    out, buf, cur = [], [], 0
    for s in sents:
        pieces = [s] if size(s) <= limit else _wrap_words(s, limit, size)
        for piece in pieces:
            n = size(piece)
            if buf and cur + n > limit:
                out.append(" ".join(buf))
                buf, cur = [], 0
            buf.append(piece)
            cur += n
    if buf:
        out.append(" ".join(buf))
    return out


def _wrap_words(text: str, limit: int, size) -> list[str]:
    out, cur = [], ""
    for word in text.split():
        cand = f"{cur} {word}".strip()
        if cur and size(cand) > limit:
            out.append(cur)
            cur = word
        else:
            cur = cand
    if cur:
        out.append(cur)
    return out


def chunk_document(text: str, target_chars: int = 800, hard_max: int = 1400,
                   count_tokens=None, target_tokens: int = 420,
                   hard_max_tokens: int = 500) -> list[dict]:
    """Разбить документ на структурные чанки.

    Возвращает список {text, section, kind} где kind ∈ {'text','table','attr','header'}.
    """
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    blocks: list[dict] = []
    headings: list[str] = []
    section = ""
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        stripped = line.strip()

        if not stripped:
            i += 1
            continue

        # таблица: подряд идущие строки с разделителем
        if _is_table_line(stripped):
            tbl = []
            start = i
            while i < n and _is_table_line(lines[i].strip()):
                tbl.append(lines[i].strip())
                i += 1
            caption = _table_caption(lines, start)
            cols = _table_cols(tbl)
            table_no = sum(1 for b in blocks if b["kind"] == "table") + 1
            # таблица ОСТАЁТСЯ в тексте: вырывать её из абзаца нельзя — текст теряет смысл
            blocks.append({"kind": "text", "section": section, "text": "\n".join(tbl)})
            if len(tbl) >= LARGE_TABLE_ROWS:
                # большая таблица дополнительно индексируется отдельным чанком,
                # чтобы находились запросы по её содержимому
                blocks.append({"kind": "table", "section": section, "text": "\n".join(tbl),
                               "caption": caption, "cols": cols, "table_no": table_no})
            continue

        if _is_header(stripped):
            section = stripped
            headings.append(stripped)
            i += 1                      # отдельного чанка нет: заголовок живёт в префиксе
            continue

        # абзац до пустой строки (или до таблицы/заголовка)
        para = [stripped]
        i += 1
        while i < n:
            nxt = lines[i].strip()
            if not nxt or _is_table_line(nxt) or _is_header(nxt):
                break
            para.append(nxt)
            i += 1
        blocks.append({"kind": "text", "section": section, "text": "\n".join(para)})

    # атрибуты («Наименование:», «Расположение:», «Отборы:») собираем в ОДИН паспорт
    # документа: это свойства документа целиком, а не содержание раздела, где строка
    # оказалась. Отдельные чанки-атрибуты дублировали друг друга и путали привязку.
    doc_name = _doc_name(blocks)
    passport: list[tuple[str, str, str]] = []       # (ключ, значение, раздел, где записано)
    expanded: list[dict] = []
    for b in blocks:
        if b["kind"] != "text":
            expanded.append(b)
            continue
        attrs = _attr_lines(b["text"])
        if not attrs:
            expanded.append(b)
            continue
        keep = [ln for ln in b["text"].split("\n")
                if not any(ln.strip().startswith(k + ":") for k, _ in attrs)]
        if keep and len("\n".join(keep).strip()) > SMALL_CHUNK_CHARS:
            expanded.append({"kind": "text", "section": b["section"],
                             "text": "\n".join(keep)})
        for key, val in attrs:
            if any(key.lower() == k.lower() for k, _, _ in passport):
                continue                            # первое вхождение полнее
            passport.append((key, val.strip().rstrip("."), b["section"]))

    # склейка абзацев в чанки, без перехода через границу раздела
    out: list[dict] = []
    buf: list[str] = []
    buf_section = None
    buf_len = 0

    def flush() -> None:
        nonlocal buf, buf_len, buf_section
        if buf:
            out.append({"kind": "text", "section": buf_section or "",
                        "text": "\n".join(buf)})
        buf, buf_len, buf_section = [], 0, None

    for b in expanded:
        body = b["text"].strip()
        if not body:
            continue
        if b["kind"] == "table":
            flush()
            # у таблицы в тексте чанка — подпись и шапка: без них таблица «безымянная»
            cap = b.get("caption") or ""
            cols = b.get("cols") or []
            head = f"Таблица {b.get('table_no', '')}".strip()
            if cap:
                head += f" «{cap}»"
            if cols:
                head += f" (колонки: {', '.join(cols)})"
            elif b["kind"] == "table":
                head += " (пары «ключ — значение»)"
            out.append({"kind": "table", "section": b["section"],
                        "caption": cap, "cols": cols, "table_no": b.get("table_no"),
                        "text": f"{head}.\n{b['text']}" if head else b["text"]})
            continue
        if buf_section is not None and b["section"] != buf_section:
            flush()
        def _size(t: str) -> int:
            return count_tokens(t) if count_tokens else len(t)

        limit_hard = hard_max_tokens if count_tokens else hard_max
        limit_target = target_tokens if count_tokens else target_chars
        # режем только то, что реально не влезает в лимит модели
        if _size(body) > limit_hard:
            pieces = _split_by_size(body, limit_hard, _size)
        else:
            pieces = [body]
        for p in pieces:
            if buf and buf_len + _size(p) > limit_target:
                flush()
            buf.append(p)
            buf_len += _size(p)
            buf_section = b["section"]
    flush()

    # паспорт документа: свойства всего документа одним чанком
    if passport:
        parts = []
        if doc_name:
            parts.append(doc_name.rstrip(" .«»\"") + ".")
        for key, val, _sec in passport:
            parts.append(f"{key}: {val}.")
        text = " ".join(parts)
        if any(k.lower().startswith("расположение") for k, _, _ in passport):
            text += (" Раздел интерфейса, путь в меню, навигация: где находится документ "
                     "в разделах программы.")
        out.append({"kind": "passport", "section": "", "text": text})

    # один-единственный «навигационный» чанк: перечень разделов документа.
    # Отдельные чанки-заголовки вредны (пустые по смыслу, но с высоким косинусом),
    # а список разделов реально отвечает на вопрос «что за структура у документа».
    uniq: list[str] = []
    for h in headings:
        if h not in uniq:
            uniq.append(h)
    if len(uniq) >= 2:
        out.append({"kind": "toc", "section": "",
                    "text": "Разделы документа: " + "; ".join(uniq[:20]) + "."})

    # титул («Частное техническое задание / ЧТЗ КАВ08 СЕБ07 …») дублирует префикс
    # каждого чанка — самостоятельной ценности у него нет
    if out and out[0]["kind"] == "text":
        first = " ".join(out[0]["text"].split()).lower()
        name = " ".join(_doc_name(blocks).split()).lower()
        if name and len(first) < 160 and name[:40] in first:
            out.pop(0)

    # страховка: ни один чанк не длиннее hard_max (иначе эмбеддинг размывается)
    fixed: list[dict] = []
    for c in out:
        if len(c["text"]) <= hard_max:
            fixed.append(c)
            continue
        for piece in _split_long(c["text"], hard_max):
            fixed.append({**c, "text": piece})
    return fixed


def doc_header(chtz: str = "", fr: str = "", topic: str = "", doc_name: str = "") -> str:
    """Заголовок документа для каждого чанка: «ЧТЗ КАВ08 ФР СЕБ07 Оценка товарного выпуска».

    Без него чанк про «Расположение: …» не находится по коду ФР: код есть только в
    метаданных чанка, а не в тексте, и вектор запроса «отчёт СЕБ07» за него не цепляется.
    """
    parts = []
    if chtz:
        parts.append(f"ЧТЗ {chtz}")
    if fr:
        parts.append(f"ФР {fr}")
    title = (topic or "").strip()
    if title:
        # «КАВ08 СЕБ07 Оценка товарного выпуска» → оставляем содержательную часть
        for code in (chtz, *str(fr).replace(",", " ").split()):
            if code:
                title = title.replace(code, " ")
        title = " ".join(title.split())
        if title:
            parts.append(title)
    if not parts and doc_name:
        parts.append(doc_name)
    return ". ".join(parts)


MIN_CHUNK = 45          # короче — это обрывок таблицы/подписи, а не смысловой чанк


def chunk_texts(chunks: list[dict], header: str = "") -> list[str]:
    """Текст чанка: заголовок документа + раздел + тело (метаданные наследуются)."""
    out = []
    for c in chunks:
        sec = (c.get("section") or "").strip()
        pre = []
        if header:
            pre.append(header)
        if sec and c["kind"] != "header":
            pre.append(f"Раздел: {sec}")
        prefix = ("[" + " · ".join(pre) + "]\n") if pre else ""
        out.append(prefix + c["text"])
    return out


if __name__ == "__main__":
    import sys
    from pathlib import Path

    path = Path(sys.argv[1])
    doc = path.read_text(encoding="utf-8")
    chunks = chunk_document(doc)
    kinds = {}
    for c in chunks:
        kinds[c["kind"]] = kinds.get(c["kind"], 0) + 1
    print(f"{path.name}: {len(chunks)} чанков, {kinds}")
    for c in chunks:
        if "Расположение" in c["text"] or c["kind"] == "table":
            print(f"\n--- {c['kind']} | {c['section'][:40]}\n{c['text'][:300]}")
