# -*- coding: utf-8 -*-
"""Универсальный пайплайн документов для базы знаний.

Этапы: распознанный текст → очистка мусора → структура → чанки с перекрытием.

Зачем отдельный модуль: сканы и OCR-слои дают пословный текст без разметки — таблицы
сливаются в кашу, на каждой странице повторяется колонтитул, заголовки не отличаются
от абзацев. Нарезка «по страницам» превращает такой документ в нечитаемый набор кусков
(на отчёте об обследовании: 29 % объёма — колонтитулы, 421 чанк из 1240 начинался
с середины фразы, таблицы не восстановлены вовсе).

Два входа:
  • `pages_from_pdf()` — PDF со слоем (в т.ч. навешенным OCR): строки из координат слов;
  • `blocks_from_html_page()` — HTML-страницы с layout-разметкой (data-label=
    "Page-Header" | "Page-Footer" | "Table" | "Section-Header" | "Text" …). Второй путь
    точнее: колонтитулы размечены, таблицы приходят настоящим `<table>` с rowspan/colspan.

Выход обоих путей одинаков — блоки, из которых `sections_from_blocks()` собирает
структуру, а `chunk_sections()` режет чанки с перекрытием и метаданными.
"""
from __future__ import annotations

import re
from collections import Counter

# ---------------------------------------------------------------- токены

_TOKENIZER = None


def tokenizer_path() -> str:
    """Путь к tokenizer.json локальной bge-m3: env → профиль → KB_HOME/models."""
    import os
    from . import project_config
    env = os.environ.get("KB_TOKENIZER")
    if env:
        return env
    found = project_config.path_of("embeddings.local_dir")
    base = found or (project_config.home() / "models" / "bge-m3-onnx")
    return str(base / "tokenizer.json")


def _tokenizer():
    """Токенизатор bge-m3 из локальной модели (он же режет вход эмбеддера)."""
    global _TOKENIZER
    if _TOKENIZER is None:
        import os

        try:
            from tokenizers import Tokenizer

            path = tokenizer_path()
            _TOKENIZER = Tokenizer.from_file(path) if os.path.exists(path) else False
        except Exception:
            _TOKENIZER = False
    return _TOKENIZER


def token_len(text: str) -> int:
    """Число токенов bge-m3 в тексте.

    Вход эмбеддера ограничен 512 токенами — всё, что длиннее, молча обрезается, и хвост
    чанка не участвует ни в векторе, ни в поиске. Поэтому «влезает ли чанк» надо считать
    в токенах, а не в символах: на русском медиана 3.54 символа на токен, но разброс
    1.5–5.7, и по символам лимит врёт в обе стороны.
    """
    tk = _tokenizer()
    if not tk:
        return max(1, int(len(text) / 3.5))       # оценка, если токенизатора нет
    return len(tk.encode(text, add_special_tokens=False).ids)

# ---------------------------------------------------------------- извлечение (PDF)

def pages_from_pdf(path: str, y_tol: float = 4.0) -> list[dict]:
    """Страницы PDF → строки, склеенные из слов по координатам.

    OCR-слой часто вставлен пословно: get_text('text') отдаёт каждое слово отдельной
    строкой. Поэтому берём get_text('words') и собираем строки по y-центру, а внутри
    строки сортируем по x — только так восстанавливается построчная структура таблиц.
    """
    import pymupdf

    doc = pymupdf.open(path)
    out = []
    for pno, page in enumerate(doc, 1):
        words = page.get_text("words")           # (x0,y0,x1,y1,word,block,line,no)
        out.append({"page": pno, "lines": lines_from_words(words, y_tol=y_tol)})
    doc.close()
    return out


def lines_from_words(words: list[tuple], y_tol: float = 4.0) -> list[dict]:
    """Сгруппировать слова в строки по вертикальному центру."""
    ws = sorted(words, key=lambda w: ((w[1] + w[3]) / 2.0, w[0]))
    lines: list[list[tuple]] = []
    cur: list[tuple] = []
    cur_y: float | None = None
    for w in ws:
        yc = (w[1] + w[3]) / 2.0
        if cur_y is None or abs(yc - cur_y) <= y_tol:
            cur.append(w)
            cur_y = yc if cur_y is None else (cur_y + yc) / 2.0
        else:
            if cur:
                lines.append(cur)
            cur, cur_y = [w], yc
    if cur:
        lines.append(cur)

    out = []
    for ln in lines:
        ln.sort(key=lambda w: w[0])
        out.append({
            "y": round(min(w[1] for w in ln), 1),
            "x0": round(min(w[0] for w in ln), 1),
            "x1": round(max(w[2] for w in ln), 1),
            "text": " ".join(w[4] for w in ln),
            "words": ln,
        })
    return out


# ---------------------------------------------------------------- извлечение (HTML)

SKIP_LABELS = {"Page-Header", "Page-Footer", "Page-Header поглым шрифтом",
               # у картинок текста нет (только alt на английском) — пропускаем;
               # Diagram НЕ пропускаем: внутри осмысленная последовательность шагов
               # процесса, её чистим и держим отдельным слоем (см. clean_diagram_text)
               "Image", "Figure"}


def clean_diagram_text(text: str) -> str:
    """Привести автоописание диаграммы к пригодному для поиска виду.

    Замер по отчёту: 59 описаний, медиана 1394 символа; 36 содержат перечень шагов и кодов
    процессов, которых в тексте документа нет вовсе. Но в них же — mermaid-разметка
    (`graph LR`, `subgraph`, `direction TB`), иероглифы и английские служебные фразы
    («The diagram is…», «An arrow leads to…»). Мусор убираем, смысл оставляем.
    """
    t = text or ""
    # mermaid/EPC-разметка: служебные строки и конструкции
    lines = []
    for ln in t.splitlines():
        s = ln.strip()
        if re.match(r"^(graph|subgraph|direction|style|classDef|class|end)\b", s, re.I):
            continue
        lines.append(s)
    t = " ".join(lines)
    t = re.sub(r"(?i)\b(the diagram|this diagram|an arrow leads|arrow leads|"
               r"control flow|process flow|double circle|checkmark|labeled)\b[^.]*\.", " ", t)
    t = re.sub(r"[\(\[{]+|[\])}]+", " ", t)           # обёртки узлов: B1[...], S1((...))
    t = re.sub(r"-{2,}>|--|->|=>|➔|→", " ", t)         # стрелки
    t = re.sub(r"[\u4e00-\u9fff\u3040-\u30ff]+", " ", t)   # CJK-мусор распознавания
    t = re.sub(r"\s+", " ", t).strip(" .,;:")
    return t


_HOMO = {"a": "а", "c": "с", "e": "е", "o": "о", "p": "р", "x": "х", "y": "у",
         "k": "к", "m": "м", "t": "т", "h": "н", "b": "в", "A": "А", "B": "В",
         "C": "С", "E": "Е", "H": "Н", "K": "К", "M": "М", "O": "О", "P": "Р",
         "T": "Т", "X": "Х", "Y": "У"}


def fix_ocr_homoglyphs(text: str) -> str:
    """Латинские буквы-двойники внутри кириллических слов → кириллица («kliенте»).

    OCR путает алфавиты на похожих глифах: в русском слове появляется латинская «c»
    или «e». Замена по словарю двойников безопасна, потому что применяется только
    к словам, где кириллица УЖЕ есть (латинский термин целиком не трогается).
    Коды («ААБ04.1», «1С», «ЗКП.01.2») пропускаются: там смешение алфавитов законно.
    """
    def one(m):
        w = m.group(0)
        if not (re.search(r"[А-Яа-яЁё]", w) and re.search(r"[A-Za-z]", w)):
            return w
        head = w.rstrip(".,;:!?)]»")
        tail = w[len(head):]
        if re.search(r"\d", head) or head.isupper() and len(head) <= 6:
            return w
        fixed = "".join(_HOMO.get(ch, ch) for ch in head)
        return fixed + tail if not re.search(r"[A-Za-z]", fixed) else w

    t = re.sub(r"[A-Za-zА-Яа-яЁё][A-Za-zА-Яа-яЁё\-]*", one, text)
    t = re.sub(r"\b3[КK][ПP]\b", "ЗКП", t)          # «3КП» вместо «ЗКП»
    return t


def _clean(text: str) -> str:
    t = (text or "").replace("\u00ad", "").replace("\u00a0", " ")
    # иноязычные вставки распознавания (китайские, арабские, деванагари) внутри русского
    # текста: «направ陸續ие», «с新浪квифидами». Смысла не несут, а слово портят — убираем.
    # Внимание: это косметика, искажённое слово остаётся искажённым; лечится только переOCR.
    t = re.sub(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af\u0600-\u06ff\u0900-\u097f]+", " ", t)
    t = fix_ocr_homoglyphs(t)
    t = re.sub(r"[ \t]+", " ", t)
    t = re.sub(r"\s*\n\s*", "\n", t)
    return t.strip()


def strip_junk_text(text: str) -> str:
    """Убрать артефакты распознавания: простыни одного символа, строки без букв.

    В отчёте об обследовании встречаются строки вида «SSSSS…» на 12 тыс. знаков
    (сбой OCR на диаграмме) — без чистки они образуют самый длинный чанк документа
    и портят и эмбеддинг, и выдачу.
    """
    t = re.sub(r"(.)\1{15,}", " ", text or "")        # SSSSSSSS… → пробел
    out = []
    for ln in t.splitlines():
        s = ln.strip()
        if len(s) < 3:
            continue
        letters = sum(ch.isalpha() or ch.isdigit() for ch in s)
        if letters < max(2, len(s) * 0.25):            # одни знаки/точки/палки
            continue
        # разметка диаграмм, которую OCR вытащил как текст: стрелки, идентификаторы
        # блоков, подписи «Task: …». Смысла для поиска нет, а строка раздувает чанк
        # до 1300 токенов и сбивает лимит окна эмбеддера
        if re.search(r"-->|\[BSC|--\s*Да\s*-->|\bB\d+\[|\bTask:|\bsubgraph\b", s):
            continue
        latin = sum(1 for ch in s if ch.isascii() and ch.isalpha())
        cyr = sum(1 for ch in s if ch.isalpha() and not ch.isascii())
        if len(s) > 150 and latin > 3 * max(cyr, 1):
            continue                                   # англоязычный обрывок диаграммы
        # описание диаграммы прозой (OCR перевёл подписи блоков): «An arrow leads to …»,
        # «checkmark) labeled 'Запрос отправлен'» — смысла для поиска не несёт
        if len(s) > 120 and re.search(r"\b(labeled|arrow leads|control flow|process flow|"
                                      r"double circle|the diagram|this diagram)\b", s, re.I):
            continue
        out.append(s)
    return "\n".join(out)


def table_to_markdown(table_el) -> str:
    """`<table>` → строки, разделённые `|`, с учётом colspan/rowspan.

    Без markdown-разделителя `| --- |` и без пустых строк: в нашей выдаче таблица
    не рендерится как markdown (TUI печатает текст, бот — HTML), поэтому разделитель
    (449 строк на отчёт) и строки из пустых ячеек — чистый шум в эмбеддинге.
    """
    trs = table_el.find_all("tr")
    grid: list[list[str]] = []
    carries: dict[tuple[int, int], str] = {}      # (строка, колонка) → текст rowspan
    for ri, tr in enumerate(trs):
        row: list[str] = []
        ci = 0
        for cell in tr.find_all(["th", "td"], recursive=False):
            while (ri, ci) in carries:
                row.append(carries[(ri, ci)])
                ci += 1
            txt = " ".join(_clean(cell.get_text(" ", strip=True)).split())
            cs = int(cell.get("colspan") or 1)
            rs = int(cell.get("rowspan") or 1)
            for _ in range(cs):
                row.append(txt)
                if rs > 1:
                    for r2 in range(ri + 1, ri + rs):
                        carries[(r2, ci)] = txt
                ci += 1
        while (ri, ci) in carries:
            row.append(carries[(ri, ci)])
            ci += 1
        if any(c.strip() for c in row):
            grid.append(row)
    if len(grid) < 2:                              # одна шапка без данных — не таблица
        return ""
    width = max(len(r) for r in grid)
    grid = [r + [""] * (width - len(r)) for r in grid]
    return "\n".join("| " + " | ".join(r) + " |" for r in grid)


def _md_table_rows(lines: list[str]) -> str:
    """markdown-таблица из плоского текста → наш формат «| a | b |» (без строки-разделителя)."""
    rows = []
    for ln in lines:
        cells = [c.strip() for c in ln.strip().strip("|").split("|")]
        if not any(cells):
            continue
        if all(re.fullmatch(r":?-{2,}:?", c) for c in cells if c):
            continue                                   # |---|---| — разделитель markdown
        rows.append("| " + " | ".join(cells) + " |")
    return "\n".join(rows) if len(rows) >= 2 else ""


_MD_HEAD_RE = re.compile(r"^(#{1,6})\s+(\S.*)$")
# страница-«мусор»: модель вместо текста вернула свой разбор (<analyze>) или JSON раскладки
_JUNK_PAGE_RE = re.compile(r"^\s*(?:<analyze>|\[\s*[\[{]|\{\s*\")")
# преамбула распознавателя: «The image has been rotated 90 degrees… Extracted text:»
_OCR_PREAMBLE_RE = re.compile(
    r"^.*?(?:Extracted text:|text in the image is:|Извлечённый текст:)", re.S)


def _plain_text_blocks(text: str, page: int) -> list[dict]:
    """Плоская страница (OCR вернул текст/markdown, а не HTML с `data-label`).

    Такие страницы раньше склеивались в один текстовый блок: заголовки вида
    «# 2.1.7 Процесс …» оставались внутри абзаца, раздел терялся, а таблицы
    уезжали в эмбеддинг простынёй (реально: 06/p10, 08/p25, 05/p15).
    """
    t = _OCR_PREAMBLE_RE.sub("", text or "", count=1)
    blocks: list[dict] = []
    buf: list[str] = []

    def flush() -> None:
        if buf:
            body = " ".join(" ".join(buf).split())
            if body:
                blocks.append({"kind": "text", "text": body, "page": page})
            buf.clear()

    lines = t.splitlines()
    i = 0
    while i < len(lines):
        s = lines[i].strip()
        if not s:
            flush()
            i += 1
            continue
        m = _MD_HEAD_RE.match(s)
        if m:
            flush()
            # без нумерации «# …» — это название диаграммы/таблицы, а не раздел
            head, rest = _heading_from_label(m.group(2).strip())
            if head:
                blocks.append({"kind": "header", "level": _header_level(head),
                               "text": head, "page": page})
                if rest:
                    blocks.append({"kind": "text", "text": rest, "page": page})
            else:
                blocks.append({"kind": "caption", "text": m.group(2).strip(), "page": page})
            i += 1
            continue
        if s.startswith("|"):
            flush()
            run = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                run.append(lines[i])
                i += 1
            md = _md_table_rows(run)
            blocks.append({"kind": "table" if md else "text",
                           "text": md or "\n".join(run), "page": page})
            continue
        head, rest = _heading_from_label(s)
        if head:
            flush()
            blocks.append({"kind": "header", "level": _header_level(head),
                           "text": head, "page": page})
            if rest:
                blocks.append({"kind": "text", "text": rest, "page": page})
            i += 1
            continue
        buf.append(s)
        i += 1
    flush()
    return blocks


def blocks_from_html_page(html: str, page: int) -> list[dict]:
    """HTML страницы → линейный список блоков в порядке документа.

    Колонтитулы отбрасываются по разметке (`data-label="Page-Header"/"Page-Footer"`),
    таблицы превращаются в markdown, Section-Header и h1-h5 — в заголовки с уровнем.
    """
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "lxml")
    for tag in soup.find_all(attrs={"data-label": lambda v: v in SKIP_LABELS if v else False}):
        tag.decompose()

    out: list[dict] = []
    root = soup.body or soup

    # страница без HTML-блоков: OCR вернул текст/markdown (06/p10, 08/p25, 05/p15) — lxml
    # заворачивает такую простыню в один <p>. Без этой ветки страница давала один
    # склеенный абзац: заголовки «# 2.1.7 …» оставались внутри текста, таблицы — простынёй.
    if (not soup.find(attrs={"data-label": True}) and not soup.find("table")
            and len(root.find_all(True, recursive=True)) <= 1):
        text = root.get_text("\n")
        if _JUNK_PAGE_RE.match(text):
            # распознаватель вернул свою «аналитику» вместо текста страницы (03/p15,
            # 04/p19): восстановить нечего, лечится только переOCR
            return []
        return _plain_text_blocks(text, page)

    def walk(node):
        for el in getattr(node, "children", []):
            name = getattr(el, "name", None)
            if name is None:
                continue
            label = el.get("data-label", "") if hasattr(el, "get") else ""
            if label in SKIP_LABELS:
                continue
            if name in ("h1", "h2", "h3", "h4", "h5", "h6"):
                txt = " ".join(_clean(el.get_text(" ", strip=True)).split())
                if txt:
                    out.append({"kind": "header", "level": int(name[1]),
                                "text": txt, "page": page})
                continue
            if name == "table":
                out.append({"kind": "table", "text": table_to_markdown(el), "page": page})
                continue
            if label == "Table":
                tb = el.find("table")
                if tb is not None:
                    out.append({"kind": "table", "text": table_to_markdown(tb), "page": page})
                continue
            if label in ("Caption", "Table-Title", "Figure-Caption"):
                txt = " ".join(_clean(el.get_text(" ", strip=True)).split())
                if txt:
                    head, rest = _heading_from_label(txt)
                    if head:
                        out.append({"kind": "header", "level": _header_level(head),
                                    "text": head, "page": page})
                        if rest:
                            out.append({"kind": "text", "text": rest, "page": page})
                        continue
                    out.append({"kind": "caption", "text": txt, "page": page})
                continue
            if label == "Section-Header":
                txt = " ".join(_clean(el.get_text(" ", strip=True)).split())
                if txt:
                    out.append({"kind": "header", "level": _header_level(txt),
                                "text": txt, "page": page})
                continue
            if label == "Figure-Caption" and el.find_parent(attrs={"data-label": "Figure"}):
                continue                        # подпись уже взята вместе с Figure
            if label == "Diagram":
                txt = clean_diagram_text(el.get_text(" ", strip=True))
                bb = [int(float(x)) for x in str(el.get("data-bbox", "")).split()]
                # блок нужен и при коротком/пустом автоописании: у диаграммы есть bbox,
                # а значит для неё может быть vision-описание (apply_diagram_descriptions)
                if len(txt) >= 80 or len(bb) == 4:
                    out.append({"kind": "diagram", "text": txt, "page": page,
                                "bbox": bb if len(bb) == 4 else None, "gen": "ocr"})
                continue
            if label == "Table-Of-Contents":
                continue                       # оглавление документу не нужно
            if el.find(["table", "h1", "h2", "h3", "h4", "h5"]) or \
                    el.find(attrs={"data-label": True}):
                walk(el)
                continue
            txt = _clean(el.get_text(" ", strip=True))
            txt = " ".join(txt.split())
            if txt:
                head, rest = _heading_from_label(txt)
                if head:
                    out.append({"kind": "header", "level": _header_level(head),
                                "text": head, "page": page})
                    if rest:
                        out.append({"kind": "text", "text": rest, "page": page})
                    continue
                out.append({"kind": "text", "text": txt, "page": page})

    walk(root)
    return out


def _header_level(text: str) -> int:
    """Уровень заголовка по нумерации: «6.3.1 …» → 3, «6.3 …» → 2, «6 …» → 1."""
    m = re.match(r"^(\d+(?:\.\d+)*)\.?\s+\S", text or "")
    if m:
        return min(5, m.group(1).count(".") + 1)
    if re.match(r"^(приложение|раздел|глава)\b", (text or "").lower()):
        return 1
    return 2


# Заголовок, помеченный OCR как Caption/Text. Модель-распознаватель путает стили:
# в отчётах моделирования так размечены десятки подзаголовков «2.1.10 Процесс …»,
# и раздел «прилипал» к предыдущему — путь оставался 2.1.9, а настоящий заголовок
# уходил в текст чанка (id 3053). Путаница систематическая, поэтому лечится здесь,
# а не переOCR: разметку от модели нельзя считать надёжной.
_SECTION_NO_RE = re.compile(r"^\d+(?:\.\d+)+\.?\s+\S")
# «1 Введение», «11 Приложение»: одноуровневая нумерация — заголовок без точки после цифры.
# Короткая строка (≤ 6 слов), иначе под правило попадёт обычный абзац «5 При этом …».
_L1_HEAD_RE = re.compile(r"^\d{1,2}\s+[A-ZА-ЯЁ]")
# подписи-объекты документа: «Таблица 2.9 …», «Рисунок 2-9 …» — не заголовки
_OBJECT_CAPTION = ("таблица", "рисунок", "рис.", "figure", "table", "схема", "диаграмма")


def _heading_from_label(text: str) -> tuple[str, str]:
    """«2.1.5 Процесс СКЛ.04 «…» Данный процесс описывает…» → (заголовок, остаток).

    Остаток — обычный абзац, начинавшийся в том же блоке (OCR часто склеивает
    подзаголовок с первым предложением раздела). Пустые строки — блок не заголовок.
    """
    t = (text or "").strip()
    if not t or len(t) > 200 or t.lower().startswith(_OBJECT_CAPTION):
        return "", ""
    # подзаголовок склеен с первым абзацем раздела: режем по закрывающей кавычке названия
    cut = t.find("»")
    rest = t[cut + 1:].strip() if cut != -1 else ""
    if rest:
        head = t[: cut + 1].strip()
        return (head, rest) if len(head) <= 120 else ("", "")
    if t.endswith((".", ";", ":", "…")):
        return "", ""
    if _SECTION_NO_RE.match(t):
        return t, ""
    if _L1_HEAD_RE.match(t) and len(t) <= 80 and len(t.split()) <= 6:
        return t, ""
    return "", ""


def pages_from_html_dir(pattern: str) -> list[dict]:
    """Все страницы документа из каталога `<doc>/pN.html` → блоки."""
    import glob
    import os

    files = sorted(glob.glob(pattern),
                   key=lambda p: int(re.search(r"p(\d+)\.html$", p).group(1)))
    pages = []
    for f in files:
        pno = int(re.search(r"p(\d+)\.html$", f).group(1))
        html = open(f, encoding="utf-8").read()
        pages.append({"page": pno, "blocks": blocks_from_html_page(html, pno)})
    return pages


# ---------------------------------------------------------------- очистка

def _norm_key(text: str) -> str:
    """Ключ сравнения строк: без цифр страниц, регистра и лишних пробелов."""
    t = re.sub(r"\d+", "#", (text or "").lower())
    return re.sub(r"\s+", " ", t).strip()


def strip_running_headers(pages: list[dict], min_share: float = 0.30,
                          max_len: int = 120) -> dict:
    """Убрать колонтитулы: строки, повторяющиеся на многих страницах документа.

    Универсально, без хардкода логотипов: колонтитул — короткая строка, встречающаяся
    минимум на `min_share` страниц. Цифры в ключе заменяются на '#', поэтому
    «128 / 1bit.ru» и «141 / 1bit.ru» считаются одним шаблоном.
    """
    if not pages:
        return {"removed_keys": [], "removed_lines": 0, "removed_chars": 0, "pages": 0}
    total = len(pages)
    cnt: Counter = Counter()
    for p in pages:
        seen = set()
        for ln in p.get("lines") or []:
            if len(ln["text"]) > max_len:
                continue
            k = _norm_key(ln["text"])
            if k and k not in seen:
                seen.add(k)
                cnt[k] += 1
    limit = max(3, int(total * min_share))
    bad = {k for k, c in cnt.items() if c >= limit}

    removed_lines = removed_chars = 0
    for p in pages:
        keep = []
        for ln in p.get("lines") or []:
            k = _norm_key(ln["text"])
            if len(ln["text"]) <= max_len and k in bad:
                removed_lines += 1
                removed_chars += len(ln["text"])
                continue
            keep.append(ln)
        p["lines"] = keep
    return {"removed_keys": sorted(bad), "removed_lines": removed_lines,
            "removed_chars": removed_chars, "pages": total}


def strip_repeated_blocks(pages: list[dict], min_share: float = 0.30,
                          max_len: int = 120) -> dict:
    """То же для блоков HTML: снять повторяющиеся короткие строки (колонтитул без метки)."""
    cnt: Counter = Counter()
    for p in pages:
        seen = set()
        for b in p.get("blocks") or []:
            if b["kind"] != "text" or len(b["text"]) > max_len:
                continue
            k = _norm_key(b["text"])
            if k and k not in seen:
                seen.add(k)
                cnt[k] += 1
    limit = max(3, int(len(pages) * min_share))
    bad = {k for k, c in cnt.items() if c >= limit}
    removed = 0
    for p in pages:
        keep = []
        for b in p.get("blocks") or []:
            if b["kind"] == "text" and len(b["text"]) <= max_len and _norm_key(b["text"]) in bad:
                removed += 1
                continue
            keep.append(b)
        p["blocks"] = keep
    return {"removed_blocks": removed, "patterns": len(bad)}


# ---------------------------------------------------------------- структура

def sections_from_blocks(pages: list[dict], default_title: str = "") -> list[dict]:
    """Блоки → разделы по заголовкам (с путём заголовков и диапазоном страниц)."""
    sections: list[dict] = []
    path: list[tuple[int, str]] = []
    cur = {"title": default_title, "path": "", "blocks": [], "pages": set()}

    def close():
        if cur["blocks"]:
            sections.append({**cur, "pages": sorted(cur["pages"])})

    for p in pages:
        pno = p["page"]
        for b in p.get("blocks") or []:
            if b["kind"] in ("header", "heading"):
                close()
                lvl = b.get("level") or 2
                path = [(l, t) for (l, t) in path if l < lvl] + [(lvl, b["text"])]
                cur = {"title": b["text"],
                       "path": " → ".join(t for _, t in path),
                       "blocks": [], "pages": {pno}}
                continue
            cur["blocks"].append(b)
            cur["pages"].add(pno)
    close()
    return sections


# ---------------------------------------------------------------- нарезка

def _split_row(row: str, max_tokens: int) -> list[str]:
    """Сверхдлинная строка markdown-таблицы — по ЯЧЕЙКАМ, а не по словам.

    В отчёте встречаются строки на 1300 токенов (таблица из 12 колонок, свёрнутая OCR
    в одну строку). Резка такой строки по словам давала чанки, начинающиеся с обрывка
    ячейки («учёте | Способы отражения зарплаты | …»).
    """
    cells = [c.strip() for c in row.strip().strip("|").split("|")]
    if len(cells) < 2:
        return [row]
    out, buf = [], []
    for c in cells:
        cand = "| " + " | ".join(buf + [c]) + " |"
        if buf and token_len(cand) > max_tokens:
            out.append("| " + " | ".join(buf) + " |")
            buf = [c]
        else:
            buf.append(c)
    if buf:
        out.append("| " + " | ".join(buf) + " |")
    return out


def _split_long_text(text: str, target_tokens: int, max_tokens: int) -> list[str]:
    """Длинный блок — по элементам списка и предложениям, лимиты в ТОКЕНАХ.

    Блок-список на 1800 символов («• …; • …») уходил одним куском: точка с запятой
    не граница предложения, поэтому подводка к списку вылетала отдельным чанком-сиротой.
    """
    if token_len(text) <= max_tokens:
        return [text]
    units: list[str] = []
    for i, piece in enumerate(re.split(r"\s*•\s*", text)):
        piece = piece.strip()
        if not piece:
            continue
        # маркер списка возвращаем: без него кусок читается как обрывок предыдущей фразы
        # и начинается со строчной буквы
        if i > 0:
            piece = "• " + piece
        if token_len(piece) <= max_tokens:
            units.append(piece)
            continue
        buf = ""
        for sent in re.split(r"(?<=[.!?])\s+", piece):
            if buf and token_len(buf) + token_len(sent) + 1 > target_tokens:
                units.append(buf.strip())
                buf = sent
            else:
                buf = (buf + " " + sent).strip()
        if buf:
            units.append(buf.strip())
    return units or [text]


def split_table(md: str, max_tokens: int) -> list[str]:
    """Резать markdown-таблицу по строкам, повторяя шапку в каждом куске.

    Таблица не должна рваться посреди строки: без шапки кусок теряет смысл колонок
    (в отчёте об обследовании таблицы по 10-20 колонок и до 400 строк).
    """
    lines = md.splitlines()
    if token_len(md) <= max_tokens or len(lines) < 2:
        return [md]
    head, body = lines[:1], lines[1:]           # шапка колонок — первая строка (без | --- |)
    out: list[str] = []
    buf: list[str] = []
    used = token_len("\n".join(head))
    for r in body:
        if token_len(r) > max_tokens:              # строка сама больше окна — по ячейкам
            if buf:
                out.append("\n".join(head + buf))
                buf, used = [], token_len("\n".join(head))
            for piece in _split_row(r, max_tokens):
                out.append("\n".join(head + [piece]))
            continue
        rt = token_len(r) + 1
        if buf and used + rt > max_tokens:
            out.append("\n".join(head + buf))
            buf, used = [], token_len("\n".join(head))
        buf.append(r)
        used += rt
    if buf:
        out.append("\n".join(head + buf))
    return out


def _tail_sentences(body: str, share: float) -> str:
    """Хвост предыдущего чанка для перекрытия — только ЦЕЛЫЕ предложения.

    Обрезка по символам рвала слова: следующий чанк начинался с «формационных систем
    Заказчика;» — обрывок «информационных». Перекрытие полезно только на границе фразы,
    иначе оно само создаёт мусор в начале чанка.
    """
    share = max(0.0, min(share, 0.5))
    limit = int(len(body) * share)
    if limit < 120 or limit >= len(body):
        return ""
    tail = body[-limit:]
    m = re.search(r"(?<=[.!?])\s+", tail)
    return tail[m.end():].strip() if m else ""


def _hard_split(text: str, max_tokens: int) -> list[str]:
    """Добить чанк до лимита в токенах: по строкам, длинную строку — по словам.

    Нужна не из-за нормального текста (предложение в отчёте — медиана 22 токена), а из-за
    двух вещей: (1) OCR вытаскивает разметку диаграмм одной строкой до 1300 токенов —
    `B1 -- Да --> B3[BSC…]`; (2) склейка «короткий буфер + таблица» может перескочить
    лимит. Без добивки такой чанк выходит за окно эмбеддера (512) и хвост не индексируется.
    """
    if token_len(text) <= max_tokens:
        return [text]
    units: list[str] = []
    for line in text.splitlines():
        if token_len(line) <= max_tokens:
            units.append(line)
            continue
        if line.strip().startswith("|") and line.count("|") >= 3:
            units.extend(_split_row(line, max_tokens))     # таблицу — по ячейкам
            continue
        buf = ""
        for w in line.split():
            if buf and token_len(buf + " " + w) > max_tokens:
                units.append(buf)
                buf = w
            else:
                buf = (buf + " " + w).strip()
        if buf:
            units.append(buf)
    out: list[str] = []
    buf = ""
    for u in units:
        if buf and token_len(buf + "\n" + u) > max_tokens:
            out.append(buf)
            buf = u
        else:
            buf = (buf + "\n" + u).strip() if buf else u
    if buf:
        out.append(buf)
    return out or [text]


def _restore_codes(new_text: str, old_text: str) -> str:
    """Вернуть коды, которые vision-OCR «прочитал» по-своему.

    Модель путает похожие буквы в кодах («СКП.05» → «СКЛ.05»). Признак ошибки: код
    есть в новом тексте, но отсутствует в исходном, а в исходном есть код с тем же
    номером и отличием в одну букву. Тогда возвращаем исходный — он подтверждён
    десятком других вхождений и текстовым слоем.
    """
    CODE = r"[А-ЯЁ]{2,5}\.\d+(?:\.\d+)*"
    old_codes = set(re.findall(CODE, old_text or ""))
    if not old_codes:
        return new_text

    def near(a: str, b: str) -> bool:
        if len(a) != len(b):
            return False
        return sum(1 for x, y in zip(a, b) if x != y) == 1

    mapping: dict[str, str] = {}
    for k in set(re.findall(CODE, new_text)):
        if k in old_codes:
            continue
        same_num = [o for o in old_codes if o.split(".", 1)[1] == k.split(".", 1)[1]]
        cand = [o for o in same_num if near(o, k)]
        if len(cand) == 1:
            mapping[k] = cand[0]
    for bad, good in mapping.items():
        new_text = re.sub(rf"(?<![\w.]){re.escape(bad)}(?![\w])", good, new_text)
    return new_text


def _norm_table(text: str) -> str:
    """Таблица из vision-OCR → наш вид: строки обрамлены `| … |`, без `| --- |`."""
    lines = []
    for ln in (text or "").splitlines():
        s = ln.strip()
        if not s:
            continue
        cells = [c.strip() for c in s.strip("|").split("|")]
        if cells and all(re.fullmatch(r":?-{2,}:?", c) for c in cells if c):
            continue                            # разделитель markdown — мусор
        lines.append("| " + " | ".join(cells) + " |")
    if len(lines) < 2:
        return ""
    return "\n".join(lines)


def known_bp_codes() -> set[str]:
    """Коды бизнес-процессов проекта из индекса (`chunks.bp_code`) — эталон для сверки."""
    import sqlite3

    from kb import config
    try:
        con = sqlite3.connect(f"file:{config.DB_PATH}?mode=ro", uri=True)
        rows = con.execute("select distinct bp_code from chunks "
                           "where bp_code is not null and bp_code != ''").fetchall()
        con.close()
        return {r[0].strip().upper() for r in rows if r[0]}
    except Exception:                          # база недоступна — работаем без эталона
        return set()


def known_full_codes() -> set[str]:
    """Полные коды процессов (`СКЛ.05`, `ЗКП.01.2`) из текста индекса — для разбора конфликтов.

    Нужны, когда короткого кода мало: «СКП» отличается на одну букву и от «СКЛ», и от «ЗКП».
    Тогда решает номер: если в проекте есть `СКЛ.05`, а `ЗКП.05` нет — «СКП.05» это «СКЛ.05».
    """
    import sqlite3

    from kb import config
    try:
        con = sqlite3.connect(f"file:{config.DB_PATH}?mode=ro", uri=True)
        out: set[str] = set()
        for (t,) in con.execute("select text from chunks where source != 'email_thread'"):
            out.update(re.findall(r"(?<![А-ЯЁA-Za-z])([А-ЯЁ]{2,5}\.\d+(?:\.\d+)*)",
                                  t or ""))
        con.close()
        return out
    except Exception:
        return set()


def _is_subseq(short: str, long: str) -> bool:
    """Все буквы `short` идут в `long` по порядку («ТП» ⊂ «ТПП», «СЛ» ⊂ «СКЛ»)."""
    it = iter(long)
    return all(ch in it for ch in short)


def apply_code_fixes(pages: list[dict], mapping: dict[str, str] | None = None,
                     known: set[str] | None = None,
                     full_codes: set[str] | None = None) -> dict:
    """Заменить путаемые коды процессов во ВСЕХ блоках страниц («СКП» → «СКЛ»).

    Когда известно, что такого кода в проекте нет, переOCR не нужен: замена кода —
    операция над текстом. Меняется только код в позиции `КОД.NN`, чтобы не задеть
    слово с теми же буквами. Диаграммы тоже правятся: их автоописание содержит коды.

    Режим без `mapping` (авто): префикс кода, которого нет в справочнике проекта
    (`known_bp_codes()`), но который отличается на одну букву от существующего,
    считается ошибкой распознавания и заменяется. Если кандидатов несколько
    («СКП» → «СКЛ» или «ЗКП»), конфликт решается по номеру: остаётся тот, чей полный
    код реально встречается в проекте (`known_full_codes()`).
    """
    if mapping is None:
        known = known if known is not None else known_bp_codes()
        if not known:
            return {}
        seen: set[str] = set()
        nums: dict[str, set[str]] = {}
        for p in pages:
            for b in p.get("blocks", []):
                for m in re.finditer(r"(?<![А-ЯЁA-Za-z0-9])([А-ЯЁ0-9]{2,5})\.\s?(\d+(?:\.\d+)*)",
                                     b.get("text") or ""):
                    seen.add(m.group(1))
                    nums.setdefault(m.group(1), set()).add(m.group(2))
        mapping: dict[str, str] = {}
        cands_by_pref: dict[str, list[str]] = {}
        insert_prefs: dict[str, list[str]] = {}
        digit_prefs: dict[str, list[str]] = {}
        for pref in sorted(seen):
            if pref in known:
                continue
            # замена буквы: «СКП» → «СКЛ», «ПЕМ» → «РЕМ» (та же длина, одно отличие)
            cand = [k for k in known if len(k) == len(pref)
                    and sum(1 for x, y in zip(k, pref) if x != y) == 1]
            if len(cand) == 1:
                mapping[pref] = cand[0]
            elif len(cand) > 1:
                cands_by_pref[pref] = cand
            # выпавшая буква: «ТП» → «ТПП» — принимается ТОЛЬКО с подтверждением по полным
            # кодам проекта («ТПП.02» есть, «ТП.02» нет): по одному соседству можно
            # угадать любую аббревиатуру
            ins = [k for k in known if len(k) == len(pref) + 1 and _is_subseq(pref, k)]
            if ins and pref.isalpha():
                insert_prefs[pref] = ins
            # цифра-гомоглиф в начале кода: «3КП» → «ЗКП» (OCR читает З как 3 и наоборот)
            if pref[:1].isdigit():
                for d, ch in (("3", "З"), ("0", "О"), ("4", "Ч"), ("6", "Б")):
                    if pref[0] == d and ch + pref[1:] in known:
                        digit_prefs[pref] = [ch + pref[1:]]
                        break
        if cands_by_pref or insert_prefs or digit_prefs:
            full = full_codes if full_codes is not None else known_full_codes()
            for pref, cands in cands_by_pref.items():
                score = {k: sum(1 for n in nums.get(pref, ()) if f"{k}.{n}" in full)
                         for k in cands}
                best = max(score, key=score.get)
                if score[best] > 0 and list(score.values()).count(score[best]) == 1:
                    mapping[pref] = best
            for pref, cands in insert_prefs.items():
                score = {k: sum(1 for n in nums.get(pref, ()) if f"{k}.{n}" in full)
                         for k in cands}
                best = max(score, key=score.get)
                if score[best] > 0 and list(score.values()).count(score[best]) == 1:
                    mapping[pref] = best
            for pref, cands in digit_prefs.items():
                # гомоглиф принимается без сверки номеров: различие ровно в одной
                # цифре-букве (З/3), номер кода не меняется
                mapping[pref] = cands[0]
    if not mapping:
        return {}
    stats: dict[str, int] = {f"{k}→{v}": 0 for k, v in mapping.items()}
    # 0. склейка кода, разорванного пробелом: «П РД.01.07» — это «ПРД.01.07», если
    # «П»+«РД» даёт известный префикс, а сам «РД» в справочнике отсутствует. Делать ДО
    # замен: иначе «РД» уйдёт в «ПРД» и получится удвоение «П ПРД»
    known_pref = known if known is not None else known_bp_codes()
    stats["склеено разрывов"] = 0
    if known_pref:
        split_re = re.compile(
            r"(?<![А-ЯЁA-Za-z])([А-ЯЁ])\s+([А-ЯЁ]{2,5})(?=\.\s?\d|\d)")
        def _glue(m: re.Match) -> str:
            head, tail = m.group(1), m.group(2)
            if tail in known_pref or not head + tail in known_pref:
                return m.group(0)          # не код-разрыв: «в ПРД.01» или «П РЕМ.04»
            stats["склеено разрывов"] += 1
            return head + tail
        for p in pages:
            for b in p.get("blocks", []):
                text = b.get("text") or ""
                if text:
                    glued = split_re.sub(_glue, text)
                    if glued != text:
                        b["text"] = glued
    for p in pages:
        for b in p.get("blocks", []):
            text = b.get("text") or ""
            if not text:
                continue
            new = text
            for bad, good in mapping.items():
                # код в позиции `КОД.NN`; пробел после точки допустим («СКП. 08»), но
                # одиночная буква через пробел перед кодом — это разрезанный код
                # («| П РД.01.04 |»), такую позицию не трогаем: получилось бы «П ПРД»
                pat = rf"(?<![А-ЯЁA-Za-z])(?<![А-ЯЁ]\s){re.escape(bad)}(?=\.\s?\d)"
                new, n = re.subn(pat, good, new)
                stats[f"{bad}→{good}"] += n
                # код без точки: «разрыв СКП23» — префикс прямо перед номером
                pat2 = rf"(?<![А-ЯЁA-Za-z])(?<![А-ЯЁ]\s){re.escape(bad)}(?=\d)"
                new, n2 = re.subn(pat2, good, new)
                stats[f"{bad}→{good}"] += n2
            if new != text:
                b["text"] = new
    return stats


def apply_page_overrides(pages: list[dict], overrides: dict,
                         restore_codes: bool = False, doc: str = "") -> dict:
    """Подменить текст переOCR-нутых страниц (`scripts/reocr_pages.py`).

    Ключ записи — `doc:page`, а привязка к документу обязательна: номера страниц в отчётах
    совпадают, и «страница 28» без документа подменяла 28-ю страницу КАЖДОГО отчёта при
    пересборке (в 05_prodazhi так появились коды ЗКП из отчёта об обследовании).
    Записи без поля `doc` (старый формат) применяются, только если документ не задан.

    Блоки диаграмм сохраняются из исходного OCR: их описывает отдельный механизм
    (`apply_diagram_descriptions`), и vision-OCR страницы их намеренно пропускает.
    Остальные блоки страницы (текст, таблицы, заголовки, подписи) заменяются целиком —
    частичная подмена оставила бы рядом и правильный, и испорченный вариант.

    `restore_codes=False` по умолчанию: vision читает КАРТИНКУ, то есть первоисточник,
    а исходный текстовый слой — уже испорченный OCR. Возврат кода «как было» откатывал
    правильное чтение на неправильное (стр.164: на схеме «СКЛ.05», в слое «СКП.05»).
    Изменённые коды поэтому только перечисляются в отчёте — решает человек.
    """
    if not overrides:
        return {"pages": 0, "code_changes": []}
    applied = 0
    code_changes: list[dict] = []
    for p in pages:
        ov = overrides.get(f"{doc}:{p.get('page')}") if doc else None
        if not ov:
            ov = overrides.get(str(p.get("page"))) or overrides.get(p.get("page"))
        if not ov:
            continue
        if doc and isinstance(ov, dict) and ov.get("doc") and ov["doc"] != doc:
            continue                       # запись относится к другому документу
        blocks = ov["blocks"] if isinstance(ov, dict) and "blocks" in ov else ov or []
        if not blocks:
            continue
        keep = [b for b in p.get("blocks", []) if b.get("kind") == "diagram"]
        old_text = " ".join(b.get("text") or "" for b in p.get("blocks", [])
                            if b.get("kind") != "diagram")
        new: list[dict] = []
        for b in blocks:
            text = _clean(b.get("text") or "")
            if not text:
                continue
            if restore_codes:
                text = _restore_codes(text, old_text)
            kind = b.get("kind") or "para"
            page_no = p.get("page")
            if kind == "table":
                text = _norm_table(text)
                if not text:
                    continue
                new.append({"kind": "table", "text": text, "page": page_no})
            elif kind in ("heading", "header"):
                # структурный разбор понимает только `header`: с `heading` переOCR-заголовок
                # молча уходил в текст, и раздел снова «прилипал» к предыдущему
                new.append({"kind": "header", "text": text,
                            "level": max(1, min(5, int(b.get("level") or 2))),
                            "page": page_no})
            elif kind == "note":
                new.append({"kind": "caption", "text": text, "page": page_no})
            else:
                new.append({"kind": "para", "text": text, "page": page_no})
        old_codes = set(re.findall(r"[А-ЯЁ]{2,5}\.\d+(?:\.\d+)*", old_text))
        new_codes = set(re.findall(r"[А-ЯЁ]{2,5}\.\d+(?:\.\d+)*",
                                   " ".join(b.get("text") or "" for b in new)))
        if old_codes != new_codes:
            code_changes.append({"page": p.get("page"),
                                 "removed": sorted(old_codes - new_codes),
                                 "added": sorted(new_codes - old_codes)})
        p["blocks"] = new + keep
        applied += 1
    return {"pages": applied, "code_changes": code_changes}


def apply_diagram_descriptions(pages: list[dict], descriptions: dict,
                               doc: str = "") -> dict:
    """Подменить автоописания диаграмм (OCR) на сгенерированные vision-моделью.

    Ключ — документ + страница + bbox: описание относится к конкретной картинке, а не к
    странице (на одной странице бывает несколько диаграмм). Документ в ключе обязателен:
    вёрстка отчётов однотипна, и `page:bbox` из другого документа совпадает буквально —
    без проверки `doc` чанк получил бы описание чужой диаграммы.
    Записи без поля `doc` — наследие первого прогона, применяются как раньше (все страницы).
    """
    by_key = {}
    for d in descriptions:
        rdoc = d.get("doc") or ""
        if rdoc and doc and rdoc != doc:
            continue
        by_key[f"{d['page']}:{','.join(map(str, d['bbox']))}"] = d
    replaced = missing = 0
    for p in pages:
        for b in p.get("blocks") or []:
            if b.get("kind") != "diagram":
                continue
            bb = b.get("bbox")
            if not bb:
                missing += 1
                continue
            d = by_key.get(f"{p['page']}:{','.join(map(str, bb))}")
            if d and len(d.get("description") or "") >= 200:
                b["text"] = d["description"]
                b["gen"] = "vision"
                b["notation"] = d.get("notation", "")
                replaced += 1
            else:
                missing += 1
    return {"replaced": replaced, "ocr_left": missing, "total": replaced + missing}


def chunk_sections(sections: list[dict], *, target_tokens: int = 450,
                   max_tokens: int = 500, overlap: float = 0.15, doc: str = "") -> list[dict]:
    """Разделы → чанки по правилам ЧТЗ, лимиты — в токенах bge-m3.

    • окно эмбеддера 512 токенов: цель `target_tokens`, жёсткий максимум `max_tokens`
      (500 — с запасом на служебный префикс, который добавляет эмбеддер);
    • таблица живёт с абзацем-подводкой; длинная режется по строкам, в каждом куске
      повторяются название таблицы (caption) и шапка колонок;
    • перекрытие — целыми предложениями, только у полноценных чанков;
    • шапка: «<документ> · Раздел: <путь>, часть N из M» — как у ЧТЗ.
    """
    chunks: list[dict] = []
    for sec in sections:
        sec_path = sec["path"] or sec["title"]
        # формат шапки как у ЧТЗ: [<документ> · Раздел: <путь>, часть N из M]
        base_head = f"{doc} · Раздел: {sec_path}" if doc else f"Раздел: {sec_path}"
        # шапка тоже уходит в эмбеддер — резервируем под неё место в окне модели
        reserve = token_len(base_head) + 15
        body_max = max(220, max_tokens - reserve)
        body_target = max(200, target_tokens - reserve)
        sec_chunks: list[dict] = []
        buf = ""
        diagram_items: list[str] = []
        diagram_ocr_items: list[str] = []
        tables = 0
        carry = ""
        last_caption = ""
        last_text = ""

        def flush():
            nonlocal buf, tables, carry
            body = buf.strip()
            if not body:
                return
            # добивка до лимита: длинное предложение или строка таблицы могли вывести
            # чанк за окно эмбеддера (512 токенов)
            parts = _hard_split(body, body_max) if token_len(body) > body_max else [body]
            for pi, part in enumerate(parts):
                sec_chunks.append({"body": part, "tables": tables if pi == 0 else 0})
            # перекрытие только для полноценных чанков: хвост короткого чанка — это почти
            # весь его текст, и в следующем чанке он читается как дубль (id 3801/3802)
            carry = _tail_sentences(body, overlap) if token_len(body) >= 200 else ""
            buf, tables = "", 0

        for b in sec["blocks"]:
            piece = b["text"]
            if b["kind"] == "diagram":
                # описания диаграмм копим отдельно: это единственный источник
                # последовательности шагов процесса — держим их отдельным чанком с меткой,
                # чтобы не размывать текстовые чанки раздела. Описания от vision-модели и
                # автоописания OCR идут разными слоями: качество разное, метка это говорит
                if b.get("gen") == "vision":
                    diagram_items.append(piece)
                else:
                    diagram_ocr_items.append(piece)
                continue
            if b["kind"] == "caption":
                last_caption = piece.strip()
            if b["kind"] != "table":
                piece = strip_junk_text(piece)
                if not piece:
                    continue
                if b["kind"] == "text":
                    last_text = piece
                for seg in _split_long_text(piece, body_target, body_max):
                    bt, st = token_len(buf), token_len(seg)
                    if buf and bt + st > body_target:
                        # короткий буфер не выносим отдельным чанком: подводка без своего
                        # содержимого бесполезна и дублируется следующим чанком
                        if bt >= 120 or bt + st > body_max:
                            flush()
                            buf = (carry + "\n" + seg).strip() if carry else seg
                        else:
                            buf = (buf + "\n" + seg).strip()
                    else:
                        buf = (buf + "\n" + seg).strip() if buf else seg
                continue

            tables += 1
            parts = split_table(piece, body_max)
            for k, part in enumerate(parts, 1):
                # название таблицы дублируем всегда, когда кусок открывает новый чанк
                # или таблица разрезана; без caption — подводящий абзац
                if len(parts) > 1 or not buf:
                    label = last_caption or (last_text[:180] if last_text else "")
                    if label:
                        suffix = f" · часть {k} из {len(parts)}" if len(parts) > 1 else ""
                        part = f"[{label}{suffix}]\n{part}"
                if buf and token_len(buf) + token_len(part) > body_max \
                        and token_len(buf) >= 120:
                    flush()
                    buf = carry
                buf = (buf + "\n" + part).strip() if buf else part
                if token_len(buf) >= body_max:
                    flush()
        flush()

        # описания диаграмм — отдельные чанки в конце раздела, с явной меткой природы текста.
        # ОДНА диаграмма = один чанк: две диаграммы в одном чанке размывают вектор и путают
        # выдачу (пользователь ищет конкретную схему, а получает набор из четырёх)
        for label, items in (("[описание диаграммы]", diagram_items),
                             ("[описание диаграммы, распознано автоматически]", diagram_ocr_items)):
            for txt in items:
                for part in _hard_split(txt, body_max):
                    sec_chunks.append({"body": f"{label}\n{part}", "tables": 0})

        # сироты: короткий чанк приклеиваем к соседу — сам по себе он читается как
        # обрывок (определение из глоссария, одна строка «Учет … не ведется»)
        merged: list[dict] = []
        for ch in sec_chunks:
            if merged and token_len(merged[-1]["body"]) < 120 and \
                    token_len(merged[-1]["body"]) + token_len(ch["body"]) <= body_max:
                merged[-1]["body"] += "\n" + ch["body"]
                merged[-1]["tables"] += ch["tables"]
                continue
            if merged and token_len(ch["body"]) < 120 and \
                    token_len(merged[-1]["body"]) + token_len(ch["body"]) <= body_max:
                merged[-1]["body"] += "\n" + ch["body"]
                merged[-1]["tables"] += ch["tables"]
                continue
            merged.append(dict(ch))
        sec_chunks = merged

        total = len(sec_chunks)
        for i, ch in enumerate(sec_chunks, 1):
            # счётчик частей — как у ЧТЗ: «, часть N из M» в конце шапки раздела
            suffix = f", часть {i} из {total}" if total > 1 else ""
            chunks.append({"text": f"[{base_head}{suffix}]\n{ch['body']}",
                           "section": sec_path, "pages": sec["pages"],
                           "tables": ch["tables"], "part_no": i, "part_total": total})

    for ch in chunks:
        ch["chars"] = len(ch["text"])
    return chunks
