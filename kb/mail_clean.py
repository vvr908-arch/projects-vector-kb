# -*- coding: utf-8 -*-
"""Очистка текста письма перед эмбеддингом: подписи, дисклеймеры, цитаты.

Зачем: 60 % писем несут «С уважением, … должность … Первый БИТ …» — одинаковый хвост
у тысяч писем сближает векторы и размывает смысловую часть, ровно как шапка колонок
в реестрах Excel. Остатки Outlook-цитат («От:/Отправлено:/Кому:») дают ещё шум.

Правила намеренно консервативные: режем только явные маркеры и только если блок от
маркера до СЛЕДУЮЩЕЙ ГРАНИЦЫ (шапка цитаты, конец письма) короткий — иначе рискуем
выбросить содержательный текст.

Две ловушки, из-за которых прежняя версия оставляла подпись в индексе:

1. Outlook склеивает тире со словами подписи: строка ``-- С уважением,`` не ловилась ни
   ``--\\s*$`` (нужен конец строки на дефисах), ни ``с уважением`` (нужно начало строки).
   В исходящих это большинство писем — маркер не находился вовсе.
2. Порог «хвост ≤ 12 строк» считался до КОНЦА документа. Но подпись кончается там, где
   начинается шапка цитаты: после неё идут ``От:/Отправлено:/Кому:`` и десятки строк
   цитаты, поэтому резка отменялась. Теперь хвост считается до границы блока.
"""
from __future__ import annotations

import re

# маркеры начала подписи (в начале строки, регистр не важен);
# необязательные дефисы впереди — формат Outlook «-- С уважением,»
SIGNATURE_MARKERS = re.compile(
    r"^\s*(?:-{1,2}\s*$|—\s*$|_{2,}\s*$"
    r"|-{1,2}\s+(?=(?:с уважением|с наилучшими|пожеланиями|best regards|kind regards|"
    r"regards|отправлено с|sent from))"
    r"|с уважением|с наилучшими пожеланиями|best regards|kind regards|"
    r"regards,|отправлено с|sent from my|спасибо,\s*$|thanks,\s*$)",
    re.I | re.M)

# начало блока цитаты предыдущей переписки
QUOTE_MARKERS = re.compile(
    r"^\s*(?:от:\s|from:\s|отправлено:\s|sent:\s|кому:\s|to:\s|тема:\s|subject:\s|"
    r"копия:\s|cc:\s|"
    r"-{2,}\s*(?:original message|исходное сообщение|пересылаемое сообщение)|"
    r"_{5,}\s*$|пишет:\s*$|wrote:\s*$)",
    re.I | re.M)

# бесспорные разделители цитаты/пересылки.
# Вторая ветвь — формат Gmail: «16 сент. 2025 г., в 14:37, Иван <…> написал(а):»,
# где маркер стоит в КОНЦЕ строки, а не в начале (прежний шаблон его не видел).
QUOTE_HARD = re.compile(
    r"^\s*(?:-{2,}\s*(?:original message|исходное сообщение)|_{10,}\s*$|"
    r"(?:пишет|wrote)\s*:\s*$)"
    r"|.*(?:написал\s*\(а\)|написал|написала|написали)\s*:\s*$",
    re.I | re.M)

# дисклеймеры и служебные хвосты
DISCLAIMER_MARKERS = re.compile(
    r"^\s*(?:настоящее сообщение|this message (?:and any|is intended)|"
    r"данное письмо|сообщение может содержать|please consider the environment|"
    r"пожалуйста, подумайте об окружающей среде)", re.I | re.M)

MAX_TAIL_LINES = 12          # дисклеймер не бывает длиннее; иначе маркер — часть текста
MAX_SIGNATURE_LINES = 26     # подпись с реквизитами бывает длинной: двуязычная шапка Hörmann —
                             # 23–25 непустых строк; блок всё равно ограничен границей цитаты
MIN_TEXT = 80                # ниже этого письмо не индексируем (как и раньше)


def _lines(text: str) -> list[str]:
    return text.replace("\r\n", "\n").replace("\r", "\n").split("\n")


def cut_block(lines: list[str], start: int, max_tail: int = MAX_TAIL_LINES) -> list[str]:
    """Отрезать хвост от start, если он короткий (до конца текста); иначе оставить как есть."""
    tail = [ln for ln in lines[start:] if ln.strip()]
    if len(tail) <= max_tail:
        return lines[:start]
    return lines


FORWARD_SPLIT = re.compile(
    r"^\s*-{2,}\s*(?:пересылаемое сообщение|forwarded message|исходное сообщение|"
    r"original message|начало пересылаемого сообщения)\s*-*\s*$", re.I | re.M)

# строка-«закрывашка» пересылки (в письмах Outlook встречается как отдельный мусорный ряд)
END_FORWARD = re.compile(
    r"^\s*-{2,}\s*(?:конец пересылаемого сообщения|конец пересылки|"
    r"end of forwarded message)\s*-*\s*$", re.I)


def own_addresses() -> tuple[str, ...]:
    """Наши адреса (кого считаем «в копии»): sources.mail.own_addresses профиля."""
    from . import project_config
    return tuple(str(a) for a in (project_config.source("mail").get("own_addresses") or ()))


OWN_ADDRESSES: tuple[str, ...] = own_addresses()


RECIP_LINE = re.compile(r"^\s*(?:кому|копия|скрытая копия|to|cc|bcc)\s*:", re.I)
HEADER_LINE = re.compile(
    r"^\s*(?:от|from|отправлено|sent|дата|date|кому|to|копия|cc|скрытая копия|bcc|тема|subject)\s*:",
    re.I)
DATE_LINE = re.compile(r"^\s*\d{1,2}\.\d{1,2}\.\d{2,4}[,;]?\s")


def first_forward_header(block: str, max_chars: int = 900) -> str:
    """Шапка ПЕРВОГО пересылаемого письма (От/Кому/Копия/Тема/Дата), без вложенных цитат.

    Важно: ниже в блоке обычно идут цитаты более ранних писем той же темы — там наш адрес
    часто есть, и проверка по всему блоку даёт ложное «мы были в копии» (режется именно то
    письмо, которое переслали).
    """
    out: list[str] = []
    for raw in block.splitlines():
        line = raw.strip()
        if not line:
            continue
        if re.match(r"^-{2,}", line) and not HEADER_LINE.match(line):
            continue                    # сама строка «-------- Пересылаемое сообщение --------»
        if HEADER_LINE.match(line) or DATE_LINE.match(line) or "(" in line and "@" in line and len(out) < 4:
            out.append(line)
            if sum(len(x) + 1 for x in out) > max_chars:
                break
            continue
        break                       # началось тело письма — шапка закончилась
    return "\n".join(out)


def forward_info(text: str, subject: str = "") -> dict | None:
    """Данные пересылаемого письма — чтобы связать пересылку с исходником в поиске."""
    if not _is_forward(subject, text):
        return None
    m = FORWARD_SPLIT.search(text)
    block = text[m.end():] if m else text
    header = first_forward_header(block)
    info: dict = {"header": header[:400]}
    for line in header.splitlines():
        low = line.lower()
        if low.startswith(("тема:", "subject:")):
            info["subject"] = line.split(":", 1)[1].strip()[:200]
        elif low.startswith(("от:", "from:")):
            info["from"] = line.split(":", 1)[1].strip()[:160]
        elif low.startswith(("кому:", "to:")):
            info["to"] = line.split(":", 1)[1].strip()[:300]
        elif low.startswith(("копия:", "cc:")):
            info["cc"] = line.split(":", 1)[1].strip()[:300]
        elif DATE_LINE.match(line) or low.startswith(("дата:", "date:")):
            info["date"] = line.split(",", 1)[0].strip()[:40]
    return info


def we_were_copied(block: str, own: tuple[str, ...] = OWN_ADDRESSES) -> bool:
    """Был ли наш адрес в получателях/копии ИМЕННО пересылаемого письма.

    Смотрим только шапку первого письма: «мы в копии» в глубине цитат не означает,
    что пересылаемое письмо у нас уже есть.
    """
    header = first_forward_header(block)
    recip = "\n".join(ln for ln in header.splitlines() if RECIP_LINE.match(ln))
    if not recip:
        return False
    return any(addr.lower() in recip.lower() for addr in own if addr)


def _is_forward(subject: str, text: str) -> bool:
    subj = (subject or "").strip().lower()
    if subj.startswith(("fwd", "fw", "перес", "пересыл")):
        return True
    return bool(FORWARD_SPLIT.search(text or ""))


SEP_QUOTE = re.compile(r"^\s*-{5,}\s*$|^\s*_{5,}\s*$|^\s*(?:от|from|отправлено|sent)\s*:", re.I | re.M)


def norm_subject(subject: str) -> str:
    s = re.sub(r"^\s*(?:re|fw|fwd|перес|пересыл)\s*:\s*", "", (subject or "").strip(), flags=re.I)
    return re.sub(r"\s+", " ", s).strip().lower()


def split_forward(text: str) -> tuple[str, str, str]:
    """(своя часть, пересылаемое письмо, хвост вложенных цитат)."""
    m = FORWARD_SPLIT.search(text)
    if not m:
        return text, "", ""
    head = text[:m.start()]
    rest = text[m.end():]
    nxt = None
    for rx in (FORWARD_SPLIT, SEP_QUOTE):
        mm = rx.search(rest)
        if mm and (nxt is None or mm.start() < nxt):
            nxt = mm.start()
    if nxt is None:
        return head, rest, ""
    return head, rest[:nxt], rest[nxt:]


def _clean_tail(text: str) -> str:
    """Пересылаемая часть: только мусор (HTML-остатки, пустые разделители), без обрезки."""
    out = []
    for ln in _lines(text):
        stripped = ln.strip()
        if stripped in ("&nbsp;", "&amp;nbsp;", "&gt;", "&lt;"):
            continue
        if set(stripped) <= set("-—_* "):
            continue
        if END_FORWARD.match(stripped):
            continue
        out.append(ln.rstrip())
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


def quote_start(lines: list[str]) -> int | None:
    """Индекс строки, с которой начинается цитата предыдущей переписки.

    Шапка цитаты подтверждается соседями: одиночная строка «От: …» в теле письма —
    это текст, а не цитата. Требуем ≥ 2 других шапки/даты в следующих 12 строках.
    Строка 0 тоже проверяется: письмо, начинающееся с шапки цитаты (ingest уже срезал
    свою часть), — это остаток цитаты, а не содержание.
    """
    for i, ln in enumerate(lines):
        if QUOTE_HARD.match(ln):
            return i
        if HEADER_LINE.match(ln):
            window = lines[i + 1:i + 13]
            hits = sum(1 for x in window if HEADER_LINE.match(x) or DATE_LINE.match(x))
            if hits >= 2:
                return i
    return None


def _tail_start(lines: list[str], pattern: re.Pattern, boundary: int | None,
                max_tail: int) -> int | None:
    """Первый маркер, у которого блок до границы короткий (значит это правда подпись).

    Именно первый, а не последний: письма нередко несут подпись дважды (HTML- и текстовая
    часть письма), и резка по последней оставляла первую в индексе.
    """
    end = boundary if boundary is not None else len(lines)
    for i in range(1, end):
        if pattern.match(lines[i]):
            block = [x for x in lines[i:end] if x.strip()]
            if len(block) <= max_tail:
                return i
    return None


def _clean_plain(text: str, cut_quote: bool = True) -> str:
    """Чистка обычного письма: подпись и дисклеймер, при cut_quote — и цитата.

    cut_quote=False нужен для «FW:»-писем без разделителя пересылки: там ниже подписи
    лежит вставленное письмо коллеги, и резать его как цитату значит потерять содержание.
    """
    lines = _lines(text)

    # граница «своего» блока: начало шапки цитаты; после неё резать нечего
    boundary = quote_start(lines) if cut_quote else None

    cuts: list[int] = []
    if boundary is not None:
        cuts.append(boundary)
    sig = _tail_start(lines, SIGNATURE_MARKERS, boundary, MAX_SIGNATURE_LINES)
    if sig is not None:
        cuts.append(sig)
    dis = _tail_start(lines, DISCLAIMER_MARKERS, boundary, MAX_TAIL_LINES)
    if dis is not None:
        cuts.append(dis)
    if cuts:
        lines = lines[:min(cuts)]

    out = []
    for ln in lines:
        stripped = ln.strip()
        # HTML-остатки и мусорные разделители
        if stripped in ("&nbsp;", "&amp;nbsp;", "|", "&gt;", "&lt;"):
            continue
        if stripped and set(stripped) <= set("-—_* "):
            continue
        if END_FORWARD.match(stripped):
            continue
        out.append(ln.rstrip())
    cleaned = "\n".join(out)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def clean_mail_text(text: str, subject: str = "",
                    own: tuple[str, ...] = OWN_ADDRESSES,
                    corpus_subjects: set[str] | None = None) -> str:
    """Тело письма без подписи, дисклеймера и цитаты предыдущей переписки.

    ВАЖНО: для пересылок (Fwd/«Пересылаемое сообщение») пересылаемый блок СОХРАНЯЕТСЯ —
    там внутренняя переписка заказчика с коллегами, это содержание, а не дубль.
    """
    if not text:
        return ""
    if _is_forward(subject, text):
        head, first, tail = split_forward(text)
        if not first.strip() and not tail.strip():
            # тема «FW:», но разделителя пересылки в теле нет — это обычное письмо
            # (прежнее поведение возвращало текст как есть, и подпись оставалась в индексе).
            # Цитату НЕ режем: без маркера неясно, где кончается своё письмо и начинается
            # вставленное чужое — его содержимое важнее, чем экономия на подписи.
            return _clean_plain(text, cut_quote=False)
        parts = []
        if head.strip():
            parts.append(clean_mail_text(head, subject=""))
        if first.strip():
            parts.append(_clean_tail(first))      # пересылаемое письмо — всегда целиком
        # хвост вложенных цитат: режем только если тема уже есть в корпусе отдельными письмами
        if tail.strip():
            keep = True
            if corpus_subjects is not None:
                keep = norm_subject(subject) not in corpus_subjects
            if keep:
                parts.append(_clean_tail(tail))
        return "\n\n".join(p for p in parts if p)
    return _clean_plain(text, cut_quote=True)
