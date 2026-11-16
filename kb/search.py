"""Гибридный поиск: FTS5 (BM25) + вектор, слияние RRF, фильтры по метаданным.

Если в вопросе упомянут код ФР/ФТ/ЧТЗ, поиск сначала ограничивается этим кодом;
при пустом результате автоматически повторяется без ограничения.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
from datetime import datetime

import numpy as np

from . import abbrev, config, embed, metadata, project_config, store, textutil


def norm_word(value: str) -> str:
    """Слово в той же форме, в какой оно лежит в `text_lemma` (лемма, нижний регистр)."""
    return textutil.lemmatize(value or "").strip().lower()


def _filter_ids(con, source=None, chtz=None, bp=None, ft=None, fr=None,
                origin=None, author=None, doc_id=None, codes=None,
                lemma_like=None, folder=None, project=None,
                date_from=None, date_to=None) -> list[int] | None:
    where, params = [], []
    if source:
        if isinstance(source, (list, tuple, set)):
            # срез «переписка» — сразу несколько корпусов: source IN (…)
            values = [s for s in source if s]
            where.append("source IN (" + ",".join("?" * len(values)) + ")")
            params += values
        else:
            where.append("source = ?"); params.append(source)
    if chtz:
        where.append("chtz = ?"); params.append(chtz.upper())
    if bp:
        # код БП (ЗКП, ПРД…) фильтруем строго по bp_code; название («Продаж») — подстрокой,
        # иначе `--bp ЗКП` цеплял фрагменты, где ЗКП лишь упомянут в заголовке ЧТЗ
        bp_code = str(bp).strip().upper()
        if bp_code in (metadata.refs().get("bp") or {}):
            where.append("bp_code = ?"); params.append(bp_code)
        else:
            where.append("search_lc LIKE ?"); params.append(f"%{str(bp).strip().lower()}%")
    if fr:
        where.append("(',' || fr_codes || ',') LIKE ?"); params.append(f"%,{fr.upper()},%")
    if ft:
        where.append("(',' || ft_codes || ',') LIKE ?"); params.append(f"%,{ft.upper()},%")
    if origin:
        where.append("search_lc LIKE ?"); params.append(f"%{origin.lower()}%")
    if author:
        where.append("search_lc LIKE ?"); params.append(f"%{author.lower()}%")
    if lemma_like:
        # по леммам, а не по тексту: text_lemma уже в нижнем регистре,
        # а lower() в SQLite кириллицу не понижает — «ПМИ» через LOWER(text) не нашлось бы
        where.append("text_lemma LIKE ?"); params.append(f"%{norm_word(lemma_like)}%")
    if folder:
        # направление письма живёт в meta_json (INBOX/SENT): JSON1 есть в сборке sqlite3
        where.append("json_extract(meta_json, '$.folder') = ?"); params.append(folder)
    if project and project != "*":
        # метка проекта есть у каждого фрагмента; project="!<метка>" — «всё, кроме этого проекта»
        expr = "json_extract(meta_json, '$.project')"
        if project.startswith("!"):
            where.append(f"(json_extract(meta_json, '$.project') IS NULL OR {expr} <> ?)")
            params.append(project[1:])
        else:
            where.append(f"({expr} = ?)")
            params.append(project)
    if doc_id:
        where.append("doc_id = ?"); params.append(doc_id)
    if codes:
        # через нормализованную таблицу chunk_codes (индекс по code): прежний вариант
        # `(',' || fr_codes || ',') LIKE '%,КОД,%'` сканировал таблицу и стоил 4.5 с.
        # Код ищем в двух записях: как в запросе («ЗКП05», «ПРД.01.07») и нормализованным
        # («ЗКП.5», «ПРД.1.7») — в `codes` коды процессов хранятся во второй форме
        parts, cparams = [], []
        for code in codes:
            raw = str(code).strip().upper()
            norm = metadata.codes_norm(raw)
            forms = [raw] + [n for n in norm if n != raw]
            parts.append("id IN (SELECT chunk_id FROM chunk_codes WHERE code IN ("
                         + ",".join("?" * len(forms)) + "))")
            cparams += forms
        where.append("(" + " OR ".join(parts) + ")")
        params += cparams
    if date_from or date_to:
        # дата документа/сообщения живёт в meta_json.date_from (ISO). Корпуса без даты
        # (ЧТЗ, моделирование, база доработок) под это условие не попадают — вызывающий
        # обязан сказать об этом пользователю (см. cli.cmd_search → notes).
        expr = "substr(json_extract(meta_json, '$.date_from'), 1, 10)"
        if date_from and date_to:
            where.append(f"{expr} BETWEEN ? AND ?")
            params += [date_from, date_to]
        elif date_from:
            where.append(f"{expr} >= ?")
            params.append(date_from)
        else:
            where.append(f"{expr} <= ?")
            params.append(date_to)
    if not where:
        return None
    sql = "SELECT id FROM chunks WHERE " + " AND ".join(where)
    return [r[0] for r in con.execute(sql, params)]


LAST_TIMINGS: dict = {}   # замер последнего поиска: нужно для разбора медленных ответов

_TABLE_LINE = re.compile(r"^(Таблица\s+\d+.*|\(колонки:.*\))$", re.IGNORECASE)


MAIL_SOURCES = ("email", "email_thread", "chat", "meeting")


def _length_weight(text: str, source: str | None = None) -> float:
    """Вес полезности: штраф за пустышку + небольшой бонус за строки данных.

    Замер по «глоссарию»: подпись на 145 символов даёт cos 0.586, содержательный чанк
    на 1809 символов — 0.493, потому что короткий текст дословно повторяет заголовок.
    Чистый «бонус за длину» переставлял шаги ПМИ, поэтому поощряем не объём, а число
    строк с данными.

    ВАЖНО: в переписке короткий текст — норма (реплика письма в 300 символов), а строк
    с «|» там нет вовсе. Штрафовать её как «огрызок таблицы» нельзя: письма с высоким
    косинусом вылетали из выдачи с весом 0.20.
    """
    body = text or ""
    n = len(body.strip())
    if (source or "") in MAIL_SOURCES:
        return 1.0
    rows = sum(1 for ln in body.splitlines() if "|" in ln and len(ln.strip()) > 12)
    # огрызок таблицы — только если табличные строки реально есть (1-2 штуки при малом объёме)
    if n < 500 and 1 <= rows <= 2:
        return 0.20
    if n < 500 and rows == 3:
        return 0.55
    if n < 120:
        base = 0.40
    elif n < 250:
        base = 0.60
    elif n < 400:
        base = 0.85
    else:
        base = 1.0
    return base + min(rows, 12) * 0.05      # до +0.60 за наполненные строки таблицы


def _is_substantive(text: str) -> bool:
    """Полноценный ли фрагмент: в нём есть на что смотреть, а не две строки таблицы.

    Мини-глоссарий на 3 термина («ПФ | Печатная форма», «ТЧ | Табличная часть»)
    формально не пустой, но ответа не даёт — в выдаче он читается как шляпа.
    Прозаические документы (отчёт об обследовании, протокол, текст ЧТЗ) таблиц не имеют
    вовсе: раньше фильтр считал их «шляпой» поголовно (1238 чанков из 1240), и документ
    не мог попасть в выдачу, даже когда ранжирование ставило его высоко.
    """
    body = text or ""
    rows = sum(1 for ln in body.splitlines() if "|" in ln and len(ln.strip()) > 12)
    n = len(body.strip())
    if rows >= 5 or (rows >= 3 and n >= 400):
        return True
    return n >= 600 and len(body.split()) >= 80


_REF_SECTION = re.compile(
    r"термины и сокращ|список сокращ|сокращения и обозначения|перечень терминов|"
    r"условные обозначения|сокращения,? используемые", re.I)
_REF_TOC = re.compile(r"\bоглавление\b|\bсодержание\b", re.I)


_REF_CACHE: dict[int, float] = {}      # hash(text) → вес: функция зовётся на каждый кандидат


def _reference_weight(text: str) -> float:
    """Штраф за справочные чанки: глоссарии и оглавления.

    Они плотно набиты ключевыми словами и потому выигрывают у описания процесса и по
    лексике, и по косинусу — но ответа на вопрос «как устроен процесс» не содержат.
    Замер до правки: на запрос про склад верх выдачи занимали «Термины и сокращения»
    из отчёта об обследовании и из казначейства (cos 0.46–0.54), профильный раздел
    09_sklad с cos 0.59 стоял восьмым. Глоссарий виноват не релевантностью, а тем, что
    дословно повторяет вопрос списком определений.

    Реестры и перечни НЕ штрафуются (решение пользователя): реестр ФР/ФТ часто и есть
    ответ на «есть ли требование X», и понижать его нельзя. Поэтому структурная
    эвристика тоже ограничена глоссарием — пара «короткий термин | короткое
    определение»; у реестра вторая колонка несёт полный текст требования и длинная.

    Отключается `KB_REF_DOWNWEIGHT=0` — для диагностики и вопросов вида
    «что дословно написано в списке сокращений».

    Стоимость: зовётся для каждого кандидата (тысячи на запрос), поэтому сначала идут
    дешёвые проверки подстрокой, а результат кэшируется по хеншу текста.
    """
    key = hash(text)
    cached = _REF_CACHE.get(key)
    if cached is not None:
        return cached
    body = text or ""
    head = body[:400].lower()
    weight = 1.0
    if "термин" in head or "сокращ" in head or "обозначени" in head:
        if _REF_SECTION.search(head):
            weight = 0.55
    if weight == 1.0 and ("оглавлен" in head[:200] or "содержани" in head[:200]):
        if _REF_TOC.search(head[:200]):
            weight = 0.50
    if weight == 1.0 and body.count("|") >= 12:
        # структурный признак глоссария: строки — пары «термин | расшифровка», обе ячейки
        # короткие. У реестра вторая колонка длинная, он под это правило не попадает
        rows = [ln for ln in body.splitlines() if ln.count("|") >= 2 and len(ln.strip()) > 12]
        if len(rows) >= 6:
            pairs = 0
            for ln in rows:
                cells = [c.strip() for c in ln.strip().strip("|").split("|")]
                if len(cells) == 2 and len(cells[0]) <= 24 and len(cells[1]) <= 160:
                    pairs += 1
            if pairs / len(rows) >= 0.7:
                weight = 0.70
    _REF_CACHE[key] = weight
    return weight


def _mail_date(ch: dict):
    """Дата письма (или последнего письма цепочки) из meta_json."""
    src = ch.get("source") or ""
    if src not in ("email", "email_thread"):
        return None
    try:
        meta = json.loads(ch.get("meta_json") or "{}")
    except (TypeError, ValueError):
        return None
    raw = ""
    if src == "email_thread":
        # у цепочки свежесть определяет ПОСЛЕДНЕЕ письмо: обсуждение, идущее до ноября,
        # не должно попадать в группу «прошлогодние» из-за первого письма в декабре 2025
        raw = str(meta.get("date_to") or meta.get("date_from") or "").strip()
    else:
        raw = str(meta.get("date_from") or "").strip()
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")[:26])
    except ValueError:
        return None


def _is_mail_source(source) -> bool:
    """Срез по почте: одиночный корпус или список, где есть письма."""
    if isinstance(source, (list, tuple, set)):
        return "email" in source
    return (source or "") == "email"


def _recency_weight(ch: dict) -> float:
    """Свежесть письма: в переписке более новое сообщение важнее старого.

    Дата берётся из meta_json.date_from (её же показывает search.describe). Шкала ступенчатая,
    а не плавная: результат должен быть предсказуемым — «письмо этого месяца выше письма
    прошлого года при сопоставимой релевантности», а не «чуть-чуть свежее».
    """
    src = ch.get("source") or ""
    if src not in ("email", "email_thread"):
        return 1.0
    dt = _mail_date(ch)
    if dt is None:
        return 1.0
    now = datetime.now(dt.tzinfo) if dt.tzinfo else datetime.now()
    days = max(0, (now - dt).days)
    # веса подобраны под требование «свежее письмо выше»: полтора-двухлетней давности
    # переписка не должна перебивать письмо этого месяца при сопоставимой релевантности
    if days <= 30:
        return 2.20
    if days <= 90:
        return 1.80
    if days <= 180:
        return 1.45
    if days <= 365:
        return 1.15
    if days <= 730:
        return 0.90
    return 0.75


def _recency_bucket(ch: dict) -> int:
    """Группа свежести для сортировки почты: 0 — до 90 дней, 1 — до года, 2 — старее.

    Внутри группы порядок задаёт релевантность, между группами — возраст: пользователь
    ожидает, что в срезе «почта» актуальная переписка стоит выше прошлогодней, а не
    перемешана по косинусу.
    """
    src = ch.get("source") or ""
    if src not in ("email", "email_thread"):
        return 1
    dt = _mail_date(ch)
    if dt is None:
        return 1
    now = datetime.now(dt.tzinfo) if dt.tzinfo else datetime.now()
    days = max(0, (now - dt).days)
    if days <= 90:
        return 0
    if days <= 365:
        return 1
    return 2


def _richness(ch: dict) -> tuple[int, int]:
    """Содержательность чанка: (строки с данными, длина) — для выбора из соседей."""
    body = ch.get("text") or ""
    rows = sum(1 for ln in body.splitlines() if "|" in ln and len(ln.strip()) > 12)
    return rows, len(body.strip())


def _data_signature(text: str) -> set[str]:
    """Строки с данными — для схлопывания одинаковых таблиц-глоссариев из разных ЧТЗ."""
    body = re.sub(r"^\[[^\]]*\]\s*", "", text or "")
    rows = {re.sub(r"\s+", " ", ln.strip()).lower()
            for ln in body.splitlines() if "|" in ln and len(ln.strip()) > 10}
    return rows


def _is_same_table(a: set[str], b: set[str]) -> bool:
    """Одна и та же таблица в двух чанках: коэффициент Жаккара >= 0.8.

    Считать «пересечение / меньший набор» нельзя: содержательная часть таблицы (11 строк)
    и другой глоссарий (9 строк) с пятью общими терминами давали 75 % и объявлялись
    дублями, из-за чего чанк с данными выпадал. Жаккар (пересечение / объединение)
    такую пару не схлопывает (5/15 = 0.33), а настоящие повторы глоссариев — да.
    """
    if len(a) < 2 or len(b) < 2:
        return False
    return len(a & b) / len(a | b) >= 0.8


def is_shell_chunk(text: str) -> bool:
    """Чанк-пустышка: оглавление документа или шапка таблицы без строк данных.

    docx-чанкер режет таблицы по абзацам, поэтому первая часть таблицы иногда состоит
    только из названия («Таблица 3. | Сокращение | Значение») — попадая в выдачу, такой
    фрагмент выглядит как «одни заголовки». Оглавление («Разделы документа: …») — тоже
    навигационный чанк, а не содержимое.
    """
    body = re.sub(r"^\[[^\]]*\]\s*", "", (text or "")).strip()
    if not body:
        return True
    if body.startswith("Разделы документа:"):
        return True
    if "Таблица" not in body:
        return False
    rest = [ln.strip() for ln in body.splitlines() if ln.strip() and not _TABLE_LINE.match(ln.strip())]
    return sum(len(ln) for ln in rest) < 25


def _hybrid_once(con, query: str, k: int, *, source, chtz, bp, ft, fr, origin,
                 author, doc_id, codes, threshold, lemma_like=None, folder=None,
                 per_doc_limit: int = 2, project=None,
                 date_from=None, date_to=None) -> list[dict]:
    import time as _t
    t_start = _t.perf_counter()
    marks: dict[str, float] = {}
    def _mark(name: str) -> None:
        marks[name] = round((_t.perf_counter() - t_start) * 1000, 1)
    allowed = _filter_ids(con, source, chtz, bp, ft, fr, origin, author, doc_id, codes,
                          lemma_like, folder, project, date_from, date_to)
    _mark("filter")
    allowed_set = set(allowed) if allowed is not None else None
    if allowed_set is not None and not allowed_set:
        return []

    # 1. лексический список (лемматизированный FTS5, BM25); сначала строгий AND, затем OR
    # пул кандидатов держим умеренным: расширение лексики тянет случайные частичные
    # совпадения и сдвигает точные попадания (шаг ПМИ 35 уезжал с 1-го места на 4-е)
    # пул кандидатов держим как есть: расширение лексики тянет случайные частичные
    # совпадения и сдвигает точные попадания (шаг ПМИ 35 уезжал с 1-го места на 4-е)
    pool = max(k * 8, 200)
    q_lemma = textutil.lemmatize(query)
    # код с точкой («ААБ04.1», «ПРД173.1») в FTS-токенах разваливается на части, поэтому
    # ищем его точной фразой: без этого письма и цепочки по коду не находятся вовсе
    # код из ЗАПРОСА нужен в обоих проходах: и когда фильтруем по разметке (codes задан),
    # и когда ищем по тексту. Раньше здесь стояло «если not codes» — и в проходе с фильтром
    # по разметке поиск по коду из текста отключался целиком (буcт не работал вообще)
    codes_q = metadata.codes_in_query(query)
    lex_ids: list[int] = []
    code_ids: list[int] = []
    if codes_q:
        for code in codes_q:
            # код в индексе разложен лемматизатором на токены («ПРД.01.12» → «прд 01 12»),
            # поэтому фраза "ПРД01.12" не находит НИЧЕГО: ищем последовательностью лемм.
            # Проверено: «описание БП ПРД.01.12» — 0 совпадений старым способом, 8 новым.
            variants = [code]
            lemma_phrase = _code_phrase(code)
            if lemma_phrase and lemma_phrase != code.lower():
                variants.append(lemma_phrase)
            for phrase in variants:
                try:
                    rows = con.execute(
                        "SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH ? ORDER BY rank LIMIT ?",
                        (f'"{phrase}"', k * 4),
                    ).fetchall()
                except Exception:
                    rows = []
                for r in rows:
                    # находка по коду из ТЕКСТА валидна и без разметки: у документов
                    # обследования fr_codes/ft_codes пустые, и фильтр по ним выбрасывал
                    # именно тот чанк, где код написан (id 4010 для «ПРД.01.12»).
                    # Но только когда кодовый фильтр ЕДИНСТВЕННЫЙ: иначе находка по коду
                    # обходит явные фильтры (--bp ЗКП отдавал письмо-резюме без кода БП)
                    only_code = bool(codes) and not (chtz or bp or ft or fr)
                    if (allowed_set is None or r[0] in allowed_set or only_code) \
                            and r[0] not in code_ids:
                        code_ids.append(r[0])
    for expr in ([q_lemma, " OR ".join(q_lemma.split())] if q_lemma else []):
        if not expr:
            continue
        rows = con.execute(
            "SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH ? ORDER BY rank LIMIT ?",
            (expr, k * 8),
        ).fetchall()
        lex_ids = [r[0] for r in rows if allowed_set is None or r[0] in allowed_set]
        if lex_ids:
            break
    if code_ids:                     # точные совпадения кода — первыми в лексическом списке
        lex_ids = code_ids + [c for c in lex_ids if c not in code_ids]

    # 2. векторный список; без доступа к провайдеру эмбеддингов деградируем до лексики
    _mark("lex")
    t_before_embed = _t.perf_counter()
    degraded = False
    try:
        q_vec = embed.embed_one_cached(query)
    except Exception as e:                      # нет сети / нет ключа / провайдер лежит
        q_vec = None
        degraded = True
        print(f"поиск: эмбеддер недоступен ({type(e).__name__}: {e}) — только лексический поиск",
              file=sys.stderr, flush=True)
    t_after_embed = _t.perf_counter()
    mat = store.load_vectors()
    if q_vec is None:
        vec = []
    elif allowed_set is None:
        cos_all = np.asarray(mat @ q_vec)
        order = np.argsort(-cos_all)[: k * 8]
        vec = [(int(i) + 1, float(cos_all[i])) for i in order]
    else:
        idx = np.fromiter(allowed_set, dtype=np.int64) - 1
        idx.sort()
        sub = np.asarray(mat[idx]) @ q_vec
        # пул кандидатов не может быть равен k*8: короткие чанки-подписи дают завышенный
        # косинус и вытесняют содержательные фрагменты ещё ДО переранжирования
        # (1656 на 1809 символов не попадал в топ-48 и потому исчезал из выдачи)
        pool = max(k * 8, 200)
        order = np.argsort(-sub)[:pool]
        vec = [(int(idx[i]) + 1, float(sub[i])) for i in order]
        # резюме цепочек включаем в кандидаты независимо от пула: их сотни, и именно они
        # отвечают на вопрос «о чём договорились в переписке». Без этого длинный (2-4 тыс.
        # символов) резюме честно проигрывает коротким письмам по косинусу и не попадает
        # в шлюз top-200 вовсе (позиция 221 при пуле 200).
        thr_rows = con.execute("select id from chunks where source='email_thread'").fetchall()
        have = {c for c, _ in vec}
        extra = []
        for (tid,) in thr_rows:
            if tid in have or (allowed_set is not None and tid not in allowed_set):
                continue
            extra.append((tid, float(np.dot(np.asarray(mat[tid - 1]), q_vec))))
        if extra:
            vec = sorted(vec + extra, key=lambda x: -x[1])[:max(pool, k * 8 + len(extra))]

    cos_map = dict(vec) if q_vec is not None else {}
    _mark("vec")

    # 1b. редкие термины вопроса (например, «Мерность»): точный поиск по ним с двойным весом
    term_ids: list[int] = []
    rare_terms: list[str] = []
    for t in [x for x in q_lemma.split() if len(x) >= 5]:
        try:
            df = con.execute("SELECT count(*) FROM chunks_fts WHERE chunks_fts MATCH ?",
                             (t,)).fetchone()[0]
        except sqlite3.OperationalError:
            continue
        if 0 < df <= 200:
            rare_terms.append(t)
        if len(rare_terms) >= 6:
            break
    if rare_terms:
        expr = " OR ".join(rare_terms)
        try:
            rows = con.execute(
                "SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH ? ORDER BY rank LIMIT ?",
                (expr, k * 6),
            ).fetchall()
            term_ids = [r[0] for r in rows if allowed_set is None or r[0] in allowed_set]
        except sqlite3.OperationalError:
            term_ids = []

    # 3. слияние RRF
    scores: dict[int, float] = {}
    for rank, cid in enumerate(term_ids):
        # чем больше редких слов вопроса во фрагменте, тем выше его вклад
        row = con.execute("SELECT text_lemma FROM chunks WHERE id=?", (cid,)).fetchone()
        lemma = (row[0] if row else "") or ""
        matched = sum(1 for t in rare_terms if t in lemma) or 1
        scores[cid] = scores.get(cid, 0.0) + (1.2 + 0.6 * matched) / (config.RRF_K + rank + 1)
        if q_vec is not None and cid not in cos_map:
            cos_map[cid] = float(np.asarray(mat[cid - 1]) @ q_vec)
    for rank, cid in enumerate(lex_ids):
        scores[cid] = scores.get(cid, 0.0) + 1.0 / (config.RRF_K + rank + 1)
        if q_vec is not None and cid not in cos_map:
            cos_map[cid] = float(np.asarray(mat[cid - 1]) @ q_vec)
    for rank, (cid, _cs) in enumerate(vec):
        scores[cid] = scores.get(cid, 0.0) + 1.0 / (config.RRF_K + rank + 1)

    ranked = sorted(scores.items(), key=lambda kv: -kv[1])
    _mark("rrf")
    chunks = store.get_chunks(con, [cid for cid, _ in ranked])
    _mark("chunks")

    # курированные источники (база ЧТЗ, кэш метаданных, реестр ФР мастер-файла) поднимаем:
    # они собирались именно для ответов на вопросы о требованиях и объектах,
    # а проза ЧТЗ/переписка отвечает на них фрагментарно
    # KB_BOOST=0 — отключить (диагностика и вопросы «что написано в ЧТЗ»:
    # сводные записи перебивали прозу самого ЧТЗ)
    boost_map: dict[str, float] = {}
    if os.environ.get("KB_BOOST", "1") != "0":
        # веса источников задаются профилем: search.origin_boost
        boost_map = {str(k): float(v)
                     for k, v in ((project_config.get("search.origin_boost") or {}).items())}
    for cid in list(scores):
        factor = boost_map.get((chunks.get(cid) or {}).get("origin", ""))
        if factor:
            scores[cid] *= factor
    # бонус за объём: чанки-подписи и обрывки таблиц дают высокий косинус только потому,
    # что дословно повторяют заголовок; ответ почти всегда в объёмном фрагменте.
    # Свежесть письма — отдельный множитель: в переписке новое сообщение важнее старого.
    for cid in list(scores):
        ch = chunks.get(cid) or {}
        scores[cid] *= _length_weight(ch.get("text") or "", ch.get("source"))
        # глоссарии и оглавления: плотный список терминов дословно повторяет вопрос и
        # вытесняет профильный раздел (см. _reference_weight)
        if os.environ.get("KB_REF_DOWNWEIGHT", "1") != "0":
            scores[cid] *= _reference_weight(ch.get("text") or "")
        scores[cid] *= _recency_weight(ch)
        if ch.get("source") == "email_thread":
            # резюме цепочки — агрегированный слой: одно на всю переписку, и оно отвечает
            # на «о чём договорились». По RRF оно проигрывает сотне писем (одна позиция
            # в списке против нескольких у письма), поэтому даём ему вес
            scores[cid] *= 2.5
            if codes_q:
                # запрос по коду — это «что известно по ААБ04.1»: заглавный чанк цепочки
                # (все письма сразу) полезнее отдельного её раздела, который забирал слот
                try:
                    kind = json.loads(ch.get("meta_json") or "{}").get("kind")
                except Exception:
                    kind = None
                scores[cid] *= 1.5 if kind == "summary" else 0.8
    # 3c. код из запроса: чанк, у которого код стоит в ШАПКЕ (первая строка — раздел
    # «6.2.5 Процесс ПРД.01.12 …»), — это начало описания, его и надо показать первым.
    # Без буста «часть 5 из 8» с плотной таблицей обгоняла «часть 1 из 8» по косинусу.
    code_prio: set[int] = set()
    if codes_q:
        # мягкий буст: код в шапке = начало описания раздела. Именно мягкий, потому что
        # коды БП, ФР и ФТ могут совпадать (СКЛ03 — и процесс, и требование), и жёсткий
        # приоритет вытеснял из выдачи реестры ФР, которые тоже содержат этот код.
        # Вес RRF за позицию ≈ 0.016, поэтому 0.004 поднимает начало описания на 1-2 места.
        for code in codes_q:
            pref = code[:3]
            for cid in code_ids:
                text = (chunks.get(cid) or {}).get("text") or ""
                head = text.split("\n", 1)[0] if text else ""
                if pref in head.upper() and re.search(r"\d", head):
                    low = head.lower()
                    # буст получает только НАЧАЛО описания: «часть 1 из N» или цельный чанк
                    is_start = ("часть 1 из" in low) or ("часть" not in low)
                    # ...и не реестр/оглавление, где тот же код стоит в заголовке строки:
                    # иначе «Реестр ФР: СКЛ05 …» вытесняет описание процесса
                    if "реестр" in low or "оглавление" in low:
                        is_start = False
                    if is_start:
                        code_prio.add(cid)
                        scores[cid] = scores.get(cid, 0.0) + 0.014
    if _is_mail_source(source):
        # почта: свежесть — первый ключ, релевантность — второй (внутри группы)
        ranked = sorted(scores.items(),
                        key=lambda kv: (_recency_bucket(chunks.get(kv[0]) or {}), -kv[1]))
    else:
        ranked = sorted(scores.items(), key=lambda kv: -kv[1])

    # 4. порог, дедупликация соседних чанков, лимит на документ
    out: list[dict] = []
    seen: dict[tuple, dict] = {}
    per_doc: dict[tuple, int] = {}
    taken_sigs: list[tuple[str | None, set[str]]] = []
    thread_taken = 0
    THREAD_LIMIT = 3        # цепочек в выдаче не больше трёх: остальное — письма-первоисточники
    for cid, score in ranked:
        ch = chunks.get(cid)
        if not ch:
            continue
        if is_shell_chunk(ch.get("text") or ""):
            continue          # название таблицы или оглавление без содержимого — шум в выдаче
        cos = cos_map.get(cid, 0.0)
        # точное совпадение кода из запроса порогом не отсекается: косинус тут ни при чём,
        # код — это буквальное попадание (иначе «ПРД.01.12» терял чанк-начало раздела)
        if q_vec is not None and cos < threshold and cid not in code_prio:
            continue                        # в лексическом режиме cos неизвестен — не фильтруем
        key = (ch["source"], ch["doc_id"])
        item = {"id": cid, "score": round(score, 5),
                "cos": (round(cos, 4) if q_vec is not None else None),
                "degraded": degraded, **ch}
        prev = seen.get(key)
        if prev and abs((ch["chunk_no"] or 0) - (prev["chunk_no"] or 0)) <= 1:
            # сосед по документу уже в выдаче. Раньше просто отбрасывали текущий, из-за чего
            # «часть 2 из 2» (короткая) вытесняла «часть 1 из 2» с самими данными.
            # Заменяем только на чанк с БОЛЬШИМ числом строк данных: иначе правило меняло
            # местами равные по типу фрагменты (шаг ПМИ 35 уезжал из-за шага 36 подлиннее)
            richer_now, len_now = _richness(item)
            richer_prev, _ = _richness(prev)
            if richer_now >= 2 and richer_now > richer_prev:
                for idx, kept in enumerate(out):
                    if kept.get("id") == prev.get("id"):
                        out[idx] = item
                        seen[key] = item
                        break
            continue
        if per_doc.get(key, 0) >= per_doc_limit:
            continue
        if ch.get("source") == "email_thread" and thread_taken >= THREAD_LIMIT:
            continue        # резюме и разделы не должны вытеснять сами письма
        # одна и та же таблица в РАЗНЫХ документах (глоссарии «НСИ | …», «ТЧ | …»
        # повторяются в каждом ЧТЗ) — второй экземпляр съедает слот. Внутри одного
        # документа не схлопываем: там это части одной таблицы («часть 1 из 2 / 2 из 2»)
        sig = _data_signature(ch.get("text") or "")
        if sig and any(doc != ch.get("doc_id") and _is_same_table(sig, taken)
                       for doc, taken in taken_sigs):
            continue
        seen[key] = item
        per_doc[key] = per_doc.get(key, 0) + 1
        if sig:
            taken_sigs.append((ch.get("doc_id"), sig))
        out.append(item)
        if ch.get("source") == "email_thread":
            thread_taken += 1
        if len(out) >= k + 20:
            # запас нужен, чтобы правило «из соседей оставляем более содержательный» успело
            # сработать: содержательная часть таблицы часто стоит в ranked сразу за пустой
            break
    LAST_TIMINGS.update({"embed_ms": round((t_after_embed - t_before_embed) * 1000, 1),
                         "search_ms": round((_t.perf_counter() - t_start) * 1000, 1),
                         "marks": marks})
    LAST_TIMINGS.setdefault("passes", []).append(marks)
    # 5. выбрасываем огрызки, если полноценных фрагментов хватает.
    # Лучше показать 2-3 содержательных, чем 6, где четыре — по два-три термина:
    # «полупустая шляпа» в выдаче раздражает сильнее, чем короткий список.
    strong = [h for h in out if _is_substantive(h.get("text") or "")]
    if len(strong) >= 2:
        return strong[:k]
    return out[:k]


def _norm_code(s: str) -> str:
    """Нормализовать запись кода: «ПРД.01.12» и «ПРД0112» → «ПРД.1.12»."""
    m = re.match(r"([А-ЯЁ]{2,5})[.\s\-]?(\d+(?:[.\s\-]\d+)*)", (s or "").upper())
    if not m:
        return ""
    segs = [str(int(x)) for x in re.split(r"[.\s\-]+", m.group(2)) if x.isdigit()]
    return f"{m.group(1)}." + ".".join(segs) if segs else ""


def _code_phrase(code: str) -> str:
    """Код → фраза лемм для FTS: «ПРД01.12» → «прд 01 12».

    Лемматизатор на «ПРД01.12» отдаёт «прд01 12» (префикс слипается с номером), а в
    индексе тот же код лежит как «прд 01 12» — фраза не совпадает, поиск по коду давал 0.
    Поэтому префикс и цифры разводим пробелом ДО лемматизации.
    """
    c = (code or "").strip().upper()
    c = re.sub(r"^([А-ЯЁ]{2,5})[.\s\-]?(\d)", r"\1 \2", c)
    return textutil.lemmatize(c)


def _code_head_hits(con, query: str, k: int, codes: list[str], **params) -> list[dict]:
    """Чанки, у которых код из запроса стоит в ШАПКЕ (первая строка = начало раздела).

    Зачем отдельный проход: при запросе «описание БП ПРД.01.12» нужен чанк-начало
    описания (шапка «6.2.5 Процесс ПРД.01.12 …, часть 1 из 8»), а не его продолжение
    с плотной таблицей — у продолжения косинус выше, и оно вытесняло начало.

    Сравнение — по нормализованному коду и с учётом иерархии: запрос «ПРД.01» находит
    и «ПРД.01», и «ПРД.01.12»; «Реестр ФР: ПРД01 …» в шапке не подходит, потому что
    там код без подпроцесса, а запрос указывает подпроцесс.
    """
    want_all = sorted({c for c in (_norm_code(x) for x in codes) if c}, key=len, reverse=True)
    # из набора «ПРД.1» и «ПРД.1.12» оставляем только специфичный: иначе шапка реестра
    # с общим кодом «ПРД01» проходит проверку и вытесняет описание подпроцесса
    want = [w for w in want_all
            if not any(o != w and o.startswith(w + ".") for o in want_all)]
    if not want:
        return []
    ids: list[int] = []
    for code in codes:
        phrase = textutil.lemmatize(code) or code.lower()
        try:
            rows = con.execute(
                "SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH ? ORDER BY rank LIMIT ?",
                (f'"{phrase}"', max(k * 6, 30)),
            ).fetchall()
        except Exception:
            continue
        ids.extend(r[0] for r in rows)
    if not ids:
        return []
    ids = list(dict.fromkeys(ids))
    chunks = store.get_chunks(con, ids)
    out: list[dict] = []
    for cid in ids:
        ch = chunks.get(cid)
        if not ch:
            continue
        head = (ch.get("text") or "").split("\n", 1)[0]
        heads = {_norm_code(x) for x in re.findall(r"[А-ЯЁ]{2,5}[.\s\-]?\d+(?:[.\s\-]\d+)*",
                                                   head.upper())}
        if any(h and (h == w or h.startswith(w + ".")) for h in heads for w in want):
            out.append({"id": cid, "score": 1.0, "cos": None, "degraded": False, **ch})
        if len(out) >= k:
            break
    return out


def hybrid(query: str, k: int = config.TOP_K, *, source=None, chtz=None, bp=None,
           ft=None, fr=None, origin=None, author=None, doc_id=None, lemma_like=None,
           folder=None, project=None, threshold: float = config.COS_THRESHOLD,
           respect_codes: bool = True, date_from=None, date_to=None) -> list[dict]:
    con = store.connect()
    LAST_TIMINGS.clear()
    LAST_TIMINGS["passes"] = []
    try:
        if project is None:
            project = config.DEFAULT_PROJECT      # по умолчанию — только основной проект
        # аббревиатуры («КП», «ТЧ», «НСИ») дают слабый вектор и не имеют лексической опоры:
        # дописываем расшифровки — замер на срезе ПМИ поднял целевой пункт с 19-го места на 1-е
        query = abbrev.expand(query)
        # в почте и переписке «режим кода» вредит: у писем нет размеченных fr_codes/chtz,
        # и фильтр «своих кодов» срезает выдачу до пары писем. Здесь код — обычный текст.
        mail_scope = _is_mail_source(source) or (
            isinstance(source, (list, tuple, set)) and "chat" in source)
        codes = (metadata.codes_in_query(query)
                 if respect_codes and not (fr or ft or chtz) and not mail_scope else [])
        thr = min(threshold, 0.35) if codes else threshold
        # при явном коде/документе берём больше фрагментов из одного источника
        per_doc = 6 if (codes or doc_id or chtz) else 4
        params = {"source": source, "chtz": chtz, "bp": bp, "ft": ft, "fr": fr,
                  "origin": origin, "author": author, "doc_id": doc_id,
                  "lemma_like": lemma_like, "folder": folder, "project": project,
                  "threshold": thr, "per_doc_limit": per_doc,
                  "date_from": date_from, "date_to": date_to}
        if codes:
            # кодовой части — 40 % слотов: расширение до 70 % поднимало в топ реестры ФР
            # («Реестр ФР: СКЛ05 …»), потому что код у них в заголовке повторяется чаще
            k_code = max(2, int(k * 0.4))
            hits = _hybrid_once(con, query, k_code, codes=codes, **params)
            extra = _hybrid_once(con, query, k, codes=None,
                                 **{**params, "threshold": threshold})
            seen = {h["id"] for h in hits}
            # однотипные записи чужих кодов (паспорта других ЧТЗ) в контекст не берём:
            # они почти дословно повторяют нужный, но вводят в заблуждение кодом/темой
            want = {c.upper() for c in codes}
            def _relevant(h) -> bool:
                own = {(h.get("fr_codes") or "").upper(), (h.get("ft_codes") or "").upper(),
                       (h.get("chtz") or "").upper()}
                blob = f"{h.get('fr_codes') or ''},{h.get('ft_codes') or ''}".upper()
                return any(c in blob or c == (h.get("chtz") or "").upper() for c in want)
            for h in extra:
                if len(hits) >= k:
                    break
                if h["id"] in seen:
                    continue
                # чужие паспорта/оглавления (документ без нашего кода) — отбрасываем,
                # если своих код-содержащих фрагментов уже достаточно
                if len([x for x in hits if _relevant(x)]) >= 2 and not _relevant(h):
                    continue
                hits.append(h)
                seen.add(h["id"])
        else:
            hits = _hybrid_once(con, query, k, codes=None, **params)
        if not hits and codes:
            hits = _hybrid_once(con, query, k, codes=None, **params)
        return hits
    finally:
        con.close()


def describe(ch: dict) -> str:
    """Человекочитаемая подпись фрагмента с метаданными.

    Для письма порядок частей — часть смысла: адресаты, дата и вложения идут ДО кодов ФР
    и метки источника, иначе в узкой таблице TUI или в сообщении бота их срезает обрезка
    по длине (`label[:120]`), и письмо выглядит «без адресата и даты».
    """
    parts = [ch.get("doc_title") or ch.get("doc_id") or "?"]
    source = ch.get("source")
    if ch.get("page"):
        parts.append(f"стр. {ch['page']}")

    if source == "email":
        try:
            meta = json.loads(ch.get("meta_json") or "{}")
        except (TypeError, ValueError):
            meta = {}
        if meta.get("date_from"):
            parts.append(str(meta["date_from"])[:16].replace("T", " "))
        to = [str(x) for x in (meta.get("to") or []) if x]
        cc = [str(x) for x in (meta.get("cc") or []) if x]
        if to:
            shown = ", ".join(to[:2]) + (f" и ещё {len(to) - 2}" if len(to) > 2 else "")
            parts.append(f"кому: {shown}")
        if cc:
            shown = ", ".join(cc[:1]) + (f" и ещё {len(cc) - 1}" if len(cc) > 1 else "")
            parts.append(f"копия: {shown}")
        atts = [str(a.get("name") or "") for a in (meta.get("attachments") or []) if isinstance(a, dict)]
        atts = [a for a in atts if a]
        if atts:
            shown = ", ".join(a[:40] for a in atts[:2]) + (f" и ещё {len(atts) - 2}" if len(atts) > 2 else "")
            parts.append(f"вложений {len(atts)}: {shown}")
        origin = (ch.get("origin") or "").strip()
        if origin:
            parts.append(origin)
        if ch.get("fr_codes"):
            parts.append(f"ФР {ch['fr_codes']}")
        if ch.get("chtz"):
            parts.append(f"ЧТЗ {ch['chtz']}")
        if meta.get("url"):
            parts.append("есть ссылка")
        if ch.get("author"):
            parts.append(f"от: {ch['author']}")
        return ", ".join(parts)

    if ch.get("chtz"):
        parts.append(f"ЧТЗ {ch['chtz']}")
    if ch.get("fr_codes"):
        parts.append(f"ФР {ch['fr_codes']}")
    if ch.get("ft_codes"):
        parts.append(f"ФТ {ch['ft_codes']}")
    origin = (ch.get("origin") or "").strip()
    if origin and origin != "Excel":
        parts.append(origin)
    if ch.get("bp_name"):
        parts.append(ch["bp_name"])
    if source in ("chat", "meeting"):
        try:
            meta = json.loads(ch.get("meta_json") or "{}")
        except (TypeError, ValueError):
            meta = {}
        if meta.get("date_from"):
            parts.append(str(meta["date_from"])[:16].replace("T", " "))
        ref = meta.get("from") or meta.get("from_msg")
        if ref and source == "chat":
            parts.append(f"msg {ref}")
        if meta.get("url"):
            parts.append("есть запись")
    if ch.get("author"):
        parts.append(ch["author"])
    return ", ".join(parts)
