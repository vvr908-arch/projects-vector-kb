# -*- coding: utf-8 -*-
"""Одно лицо — один ключ.

Имена приходят из четырёх корпусов в четырёх форматах: Telegram пишет «Василий Малов»,
титул ЧТЗ — «Малов В.А.», реестр — «Малов В.», почта — «Малов Василий Александрович»
в поле отображаемого имени. Сравнение по строке даёт четыре разных человека, поэтому
отбор «все фрагменты Малова» находил то почту, то чат, то ЧТЗ — но никогда всё сразу.

Ключ личности — фамилия + первая буква имени (`малов|в`). Отчество в ключ не входит:
в корпусах оно есть не всегда, а «Малов В.» и «Малов В.А.» — заведомо один человек.
Если в проекте окажутся два человека с одинаковыми фамилией и первой буквой имени,
их разводит поле `aliases` таблицы `person` (ручная правка), а не переингест.
"""
import json
import re
from pathlib import Path


# Частые русские имена: нужны, чтобы отличить «Имя Фамилия» (Telegram) от
# «Фамилия Имя» (титул). Список намеренно короткий — только те, что встречаются
# в корпусах проекта; незнакомое имя трактуется как «первое слово — фамилия».
RU_NAMES = set("""
александр алексей анатолий андрей антон аркадий артём артем борис вадим валентин
валерий василий виктор виталий владимир владислав всеволод вячеслав геннадий георгий
герман глеб григорий даниил денис дмитрий евгений егор иван игорь илья кирилл
константин лев леонид максим марк матвей михаил никита николай олег павел пётр петр
роман ростислав руслан сергей станислав степан тимофей тимур фёдор федор филипп
эдуард юрий яков ярослав
""".split())

RU_FEMALE = set("""
александра алёна алена алла анастасия ангелина анна антонина валентина валерия вера
виктория галина дарья диана евгения екатерина елена елизавета жанна зинаида инна
ирина карина ксения лариса лидия любовь людмила маргарита марина мария надежда
наталья наталия нина оксана ольга полина раиса светлана соня софья таисия тамара
татьяна ульяна эльвира эмма юлия яна
""".split())

ROLE_WORDS = {"ооо", "ао", "зао", "пао", "ип", "груп", "группа", "компания", "отдел",
              "департамент", "служба", "управление", "unknown", "none", "null"}

_DIGITS = re.compile(r"\s+\d{4,}$")          # хвост id упоминания Confluence
_EMAIL = re.compile(r"[\w.+-]+@[\w.-]+\.\w+")
_BRACKETS = re.compile(r"[<>\"'«»()\[\]]")


def clean_name(raw) -> str:
    """Строка → человеческое имя: без адреса, id, кавычек и мусорных ролей."""
    s = str(raw or "").strip()
    if not s:
        return ""
    s = _EMAIL.sub(" ", s)
    s = _BRACKETS.sub(" ", s)
    s = _DIGITS.sub("", s)
    s = " ".join(s.split())
    if s.lower() in ROLE_WORDS or len(s) < 2:
        return ""
    return s


def tokens(name: str) -> list[str]:
    return [t for t in re.split(r"[\s,;]+", name) if t]


def _as_list(value) -> list:
    """Поле метаданных как список: у чата `from` — номер сообщения (int), у письма — адрес."""
    if isinstance(value, (list, tuple, set)):
        return [v for v in value if v]
    if isinstance(value, str) and value.strip():
        return [value]
    return []


def _is_initial(tok: str) -> bool:
    t = tok.strip(".")
    return 1 <= len(t) <= 2 and t.isalpha() and t.isupper()


def person_key(raw) -> str:
    """`малов|в` — ключ личности; пустая строка, если из строки имя не извлечь."""
    name = clean_name(raw)
    if not name:
        return ""
    toks = tokens(name)
    if not toks:
        return ""
    surname = first = ""
    if len(toks) >= 2 and _is_initial(toks[1]):
        # «Малов В.» / «Малов В.А.» — фамилия первой, инициалы после
        surname, first = toks[0], toks[1]
    elif len(toks) >= 2:
        low = [t.lower() for t in toks]
        if low[0] in RU_NAMES or low[0] in RU_FEMALE:
            # «Василий Малов» — имя первым
            first, surname = toks[0], toks[1]
        else:
            surname, first = toks[0], toks[1]
    else:
        return ""
    surname_n = (surname or "").lower().replace("ё", "е")
    if len(surname_n) < 2 or surname_n in ROLE_WORDS:
        return ""
    letter = (first or "").lstrip(".")[:1].lower().replace("ё", "е")
    if not letter.isalpha():
        return ""
    return f"{surname_n}|{letter}"


def display_name(raw) -> str:
    """Самое информативное написание из встреченных — «Малов В.А.» лучше «Малов В.»."""
    return clean_name(raw)


def score_name(name: str) -> tuple[int, int]:
    """Насколько написание полно: инициал с отчеством информативнее одиночного."""
    toks = tokens(name)
    letters = sum(len(t.strip(".")) for t in toks[1:])
    return (letters, len(name))


def build(con, dry_run: bool = False) -> dict:
    """Собрать `person` и измерение `person` в `chunk_codes` по всем корпусам."""
    from kb import store  # локально: модуль используется и как скрипт

    per_chunk: dict[int, set[str]] = {}
    names: dict[str, dict] = {}          # key → {variants:set, sources:set, n:int}

    def note(cid: int, raw, src: str) -> None:
        text = str(raw or "")
        if "," in text:
            # «Владислав Рожевский, Мария Михайлова» — склейка участников эпизода:
            # разбираем на людей, иначе склейка попадёт в варианты написания и станет
            # «каноническим именем» человека
            for part in text.split(","):
                note(cid, part, src)
            return
        key = person_key(raw)
        if not key:
            return
        name = display_name(raw)
        slot = names.setdefault(key, {"variants": set(), "sources": set(), "n": 0})
        if name:
            slot["variants"].add(name)
        slot["sources"].add(src)
        slot["n"] += 1
        per_chunk.setdefault(int(cid), set()).add(key)

    rows = con.execute("SELECT id, source, author, meta_json FROM chunks").fetchall()
    for cid, src, author, meta_json in rows:
        base = "chat" if src == "chat" else ("email" if str(src).startswith("email") else src)
        try:
            meta = json.loads(meta_json or "{}")
        except (TypeError, ValueError):
            meta = {}
        note(cid, author, base)
        for p in _as_list(meta.get("participants")):
            note(cid, p, base)
        for field in ("author", "analyst", "sender_name"):
            if meta.get(field):
                note(cid, meta[field], base)
        for field in ("to", "cc", "from"):
            for addr in _as_list(meta.get(field)):
                note(cid, addr, base)

    print(f"людей найдено: {len(names)}, фрагментов с людьми: {len(per_chunk)}")
    if dry_run:
        top = sorted(names.items(), key=lambda kv: -kv[1]["n"])[:12]
        for key, slot in top:
            print(f"  {key:>22} · {slot['n']:>5} · {sorted(slot['variants'])[:4]}")
        return {"people": len(names), "chunks": len(per_chunk)}

    con.execute("DELETE FROM chunk_codes WHERE kind = 'person'")
    con.execute("DELETE FROM person")
    payload = []
    for cid, keys in per_chunk.items():
        for key in keys:
            payload.append((cid, "person", key))
    con.executemany("INSERT OR IGNORE INTO chunk_codes(chunk_id, kind, code) VALUES (?,?,?)",
                    sorted(payload))
    for key, slot in names.items():
        variants = sorted(slot["variants"], key=score_name, reverse=True)
        con.execute("INSERT OR REPLACE INTO person(key, name, aliases, sources) "
                    "VALUES (?,?,?,?)",
                    (key, variants[0] if variants else key,
                     json.dumps(variants, ensure_ascii=False),
                     ",".join(sorted(slot["sources"]))))
    con.commit()
    store.rebuild_fts  # noqa: B018 — FTS не зависит от людей, напоминание, что не трогаем
    return {"people": len(names), "chunks": len(per_chunk), "links": len(payload)}


def keys_of(value) -> list[str]:
    """Ключи для строки или списка имён — то, что приходит из фильтра «автор»."""
    items = value if isinstance(value, (list, tuple, set)) else [value]
    out = []
    for it in items:
        for part in str(it or "").split(","):
            k = person_key(part)
            if k and k not in out:
                out.append(k)
    return out


def resolve(con, value) -> list[tuple[str, str]]:
    """Написание → [(key, каноническое имя)]; незнакомое имя остаётся строковым."""
    out = []
    for key in keys_of(value):
        row = con.execute("SELECT key, name FROM person WHERE key = ?", (key,)).fetchone()
        out.append((key, row[1] if row else key))
    return out


if __name__ == "__main__":
    from kb import store

    conn = store.connect()
    try:
        import argparse
        ap = argparse.ArgumentParser(description="Собрать таблицу людей и связи с фрагментами")
        ap.add_argument("--dry-run", action="store_true")
        ap.add_argument("--who", help="проверить написание: человек ли это и какой ключ")
        args = ap.parse_args()
        if args.who:
            print(args.who, "→", person_key(args.who) or "не распознано")
        else:
            print(build(conn, dry_run=args.dry_run))
    finally:
        conn.close()
