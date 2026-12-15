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

from . import (abbrev, config, exclusions, embed, metadata, people, project_config,
               query_intent, store, textutil)


def norm_word(value: str) -> str:
    """Слово в той же форме, в какой оно лежит в `text_lemma` (лемма, нижний регистр)."""
    return textutil.lemmatize(value or "").strip().lower()


def _source_clause(source) -> tuple[str, list]:
    """SQL-предикат по источникам: `confluence*` — все пространства Confluence.

    Корпус Confluence разбит на `confluence:<SPACE>` (пространство = источник), поэтому
    срез «Confluence» не может сравниваться с одной строкой: он должен ловить любое
    пространство. Звёздочка в конце значения = префикс.
    """
    values = [s for s in (source if isinstance(source, (list, tuple, set)) else [source]) if s]
    if not values:
        return "", []
    parts, params = [], []
    exact = [str(v) for v in values if not str(v).endswith("*")]
    prefixes = [str(v)[:-1] for v in values if str(v).endswith("*")]
    if exact:
        parts.append("source IN (" + ",".join("?" * len(exact)) + ")")
        params += exact
        if any(str(v) == "email" for v in exact):
            # «Почта» = письма И резюме их цепочек: цепочка не отдельный корпус, а уровень
            # иерархии почты (см. service._mail_docs). Без этого срез «почта» отсекал
            # резюме цепочек, и найденный разговор выглядел половинчатым.
            parts.append("source = ?")
            params.append("email_thread")
        # иерархия источников: `confluence` → все `confluence:*`, `confluence:PROJ`
        # → пространство И его под-источники (страницы-реестры `confluence:PROJ:pageid`).
        # Без этого срез/чип пространства не находил чанки вынесенных реестров.
        for value in exact:
            parts.append("source LIKE ? ESCAPE '\\'")
            params.append(value.replace("\\", "\\\\").replace("%", "\\%")
                          .replace("_", "\\_") + ":%")
    for pref in prefixes:
        parts.append("source LIKE ? ESCAPE '\\'")
        params.append(pref.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%")
    return "(" + " OR ".join(parts) + ")", params


def _under_clause(under) -> tuple[str, list]:
    """Предикат «подчинённые источники»: чаты Telegram и разделы/реестры Confluence.

    Токены: `chat:<doc_id>` (чат по doc_id), `section:<путь>` (раздел Confluence, включает
    вложенные), `doc:<doc_id>` (страница-реестр). Несколько токенов объединяются по ИЛИ —
    это единый фильтр вместо отдельных «все чаты» и «все разделы».
    """
    items = [u for u in (under if isinstance(under, (list, tuple, set)) else [under]) if u]
    parts, ps = [], []
    for item in items:
        kind, _, value = str(item).partition(":")
        value = value.strip()
        if not value:
            continue
        if kind in ("chat", "file"):
            # чат Telegram и файл реестрового источника адресуются doc_id
            parts.append("doc_id = ?")
            ps.append(value)
        elif kind == "doc":
            parts.append("json_extract(meta_json,'$.page_id') = ?")
            ps.append(value)
        elif kind == "section":
            parts.append("(json_extract(meta_json,'$.sections') = ?"
                         " OR json_extract(meta_json,'$.sections') LIKE ?"
                         " OR json_extract(meta_json,'$.section') = ?)")
            ps += [value, value + " / %", value]
    if not parts:
        return "", []
    return "(" + " OR ".join(parts) + ")", ps


def _docs_clause(docs) -> tuple[str, list]:
    """Предикат «только эти документы»: `источник\\x1fключ_документа`.

    Ключ — как у узла дерева (`service.locate`): у книг ПМИ/Excel — `meta.file`,
    у почты — цепочка писем, у остальных — `doc_id`. Значения объединяются по ИЛИ
    (выбрано несколько документов), внутри одного источника — через `IN`, чтобы
    `source` не повторялся в каждом слагаемом: на 62 тыс. фрагментов это заметно.
    """
    from .doc_titles import key_expr

    items = [d for d in (docs if isinstance(docs, (list, tuple, set)) else [docs])
             if d and str(d).strip()]
    groups: dict[str, list[str]] = {}
    for item in items:
        source, _, key = str(item).partition("\x1f")
        if not key:                       # пришёл голый ключ без источника
            source, key = "", str(item)
        key = key.strip()
        if key:
            groups.setdefault(source.strip(), []).append(key)
    parts, ps = [], []
    for source, keys in groups.items():
        marks = ",".join("?" * len(keys))
        expr = key_expr(source)
        if source in ("email", "email_thread"):
            parts.append(f"(source IN ('email','email_thread') AND {expr} IN ({marks}))")
            ps += keys
        elif source:
            parts.append(f"(source = ? AND {expr} IN ({marks}))")
            ps += [source, *keys]
        else:
            parts.append(f"({expr} IN ({marks}))")
            ps += keys
    if not parts:
        return "", []
    return "(" + " OR ".join(parts) + ")", ps


def _filter_where(con, source=None, chtz=None, bp=None, ft=None, fr=None,
                  origin=None, author=None, doc_id=None, codes=None,
                  lemma_like=None, folder=None, project=None,
                  date_from=None, date_to=None, has_attachments=None,
                  space=None, section=None, under=None,
                  author_role=None, docs=None):
    """WHERE-часть фильтров поиска → (условия, параметры).

    Общая для `_filter_ids` (поиск) и для отбора источников в скрининге «Анализа»:
    там нужен не список id фрагментов, а какие источники вообще подходят под фильтры.
    """
    where, params = [], []
    # Исключённые (устаревшие, с ошибками) источники, файлы и фрагменты не отдаём НИКОГДА
    # и ни при каких фильтрах: это не пользовательский отбор, а состояние базы.
    # Условие ставим только когда исключения реально есть: иначе каждый поиск платил бы
    # сверкой со всей таблицей, а список разрешённых id перестал бы быть None.
    if con.execute("SELECT EXISTS(SELECT 1 FROM exclusion)").fetchone()[0]:
        exclusions.ensure_fresh(con)
        where.append(exclusions.where_sql())
    if source:
        pred, src_params = _source_clause(source)
        if pred:
            where.append(pred); params += src_params
    if space:
        where.append("json_extract(meta_json, '$.space') = ?"); params.append(space)
    if section:
        # Раздел/подраздел Confluence. Путь приходит либо строкой («Видео Встреч /
        # Управляющий комитет»), либо списком уровней: приводим к строке и берём и сам
        # раздел, и всё, что глубже него — иначе подраздел пришлось бы выбирать по листу.
        path = (" / ".join(str(x) for x in section) if isinstance(section, (list, tuple))
                else str(section)).strip()
        if path == "__none__":
            # фрагменты без раздела — только Confluence (у прочих корпусов sections пуст)
            where.append("(source LIKE 'confluence%' AND "
                         "IFNULL(json_extract(meta_json,'$.sections'),'')='')")
        else:
            where.append("(json_extract(meta_json,'$.sections') = ?"
                         " OR json_extract(meta_json,'$.sections') LIKE ?"
                         " OR json_extract(meta_json,'$.section') = ?)")
            params += [path, path + " / %", path]
    if under:
        pred, ups = _under_clause(under)
        if pred:
            where.append(pred); params += ups
    if docs:
        # отбор по конкретным документам (из дерева панели) — отдельно от источников:
        # «весь корпус» + «три документа» это разные вопросы к базе
        pred, dps = _docs_clause(docs)
        if pred:
            where.append(pred); params += dps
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
        # Участник — НЕЗАВИСИМО от источника: одно имя должно находить и письма, и
        # реплики Telegram. Раньше чат искался только по метке в тексте, а почта —
        # только по author/sender_name, поэтому «Волгина» давала в TG и в почте разные
        # наборы. Проверяются все места, где может стоять имя:
        #   author        — колонка (у чата — участники эпизода, у письма — адрес);
        #   sender_name   — имя отправителя письма;
        #   participants  — JSON-список участников эпизода (чат, встреча);
        #   to / cc       — адресаты письма: участник переписки — и автор, и получатель;
        #   text          — метка реплики «[дд.мм чч:мм Имя]» (чат, транскрипт).
        # Тело письма сюда не входит: упоминание имени — ещё не участие.
        names = [a for a in (author if isinstance(author, (list, tuple, set)) else [author])
                 if a and str(a).strip()]
        # Одно лицо в разном написании: «Малов В.», «Малов В.А.», «Малов Василий» —
        # один ключ `малов|в`. Без этого отбор по одному варианту не находил ни почту
        # (там полное имя), ни ЧТЗ (там инициалы), ни чат (там «Имя Фамилия»).
        pkeys = people.keys_of(names)
        person_pred, person_params = None, []
        if pkeys:
            marks_sql = ",".join("?" * len(pkeys))
            person_pred = ("id IN (SELECT chunk_id FROM chunk_codes"
                           f" WHERE kind = 'person' AND code IN ({marks_sql}))")
            person_params = list(pkeys)
        parts, ps = [], []
        for a in names:
            needle = str(a).strip()
            if author_role == "author":
                # только собственные сообщения: метка реплики «[дд.мм чч:мм Имя]» в тексте
                # (чат, транскрипт) либо отправитель письма. Участие в разговоре сюда
                # не входит — иначе «мои сообщения» смешивались бы с «я был в чате».
                parts.append("(text LIKE ?"
                             " OR IFNULL(json_extract(meta_json,'$.sender_name'),'') LIKE ?)")
                ps += [f"%{needle}]%", f"%{needle}%"]
                continue
            if author_role == "member":
                # только присутствие: участники эпизода, адресаты письма. Текст не смотрим —
                # упоминание имени в чужой реплике участием не является.
                parts.append("(IFNULL(author,'') LIKE ?"
                             " OR IFNULL(json_extract(meta_json,'$.participants'),'') LIKE ?"
                             " OR IFNULL(json_extract(meta_json,'$.to'),'') LIKE ?"
                             " OR IFNULL(json_extract(meta_json,'$.cc'),'') LIKE ?)")
                ps += [f"%{needle}%"] * 4
                continue
            parts.append("(IFNULL(author,'') LIKE ?"
                         " OR IFNULL(json_extract(meta_json,'$.sender_name'),'') LIKE ?"
                         " OR IFNULL(json_extract(meta_json,'$.participants'),'') LIKE ?"
                         " OR IFNULL(json_extract(meta_json,'$.to'),'') LIKE ?"
                         " OR IFNULL(json_extract(meta_json,'$.cc'),'') LIKE ?"
                         " OR text LIKE ?)")
            ps += [f"%{needle}%"] * 5 + [f"%{needle}]%"]
        if person_pred:
            # связь «человек ↔ фрагмент» собрана по всем корпусам сразу, поэтому один
            # ключ приносит и письма (полное имя), и чат («Имя Фамилия»), и ЧТЗ («Фамилия И.О.»).
            # В режиме «только свои сообщения» личность автора документа тоже считается
            # авторством: у ЧТЗ в тексте нет метки реплики, зато есть автор на титуле.
            if author_role == "author":
                parts.append(f"(source = 'chtz' AND {person_pred})")
            else:
                parts.append(person_pred)
            ps += person_params
        if parts:
            where.append("(" + " OR ".join(f"({p})" for p in parts) + ")")
            params += ps
    if lemma_like:
        # по леммам, а не по тексту: text_lemma уже в нижнем регистре,
        # а lower() в SQLite кириллицу не понижает — «ПМИ» через LOWER(text) не нашлось бы
        where.append("text_lemma LIKE ?"); params.append(f"%{norm_word(lemma_like)}%")
    if folder:
        # направление письма живёт в meta_json (INBOX/SENT): JSON1 есть в сборке sqlite3
        where.append("json_extract(meta_json, '$.folder') = ?"); params.append(folder)
    if has_attachments is not None:
        # вложения — измерение `attach` в chunk_codes: наличие строки = у фрагмента есть файл.
        # Через таблицу, а не json_array_length(meta_json): фильтр по вложениям идёт на
        # каждом запросе среза почты, а разбор JSON на 37 тыс. строк — это полный скан.
        sub = "SELECT chunk_id FROM chunk_codes WHERE kind = 'attach'"
        where.append(f"id {'IN' if has_attachments else 'NOT IN'} ({sub})")
    if project and project != "*":
        # метка проекта есть у каждого фрагмента; project="!<метка>" — «всё, кроме этого проекта».
        # project может быть списком: у адресата бота бывает доступ к нескольким проектам.
        expr = "json_extract(meta_json, '$.project')"
        if isinstance(project, (list, tuple, set)):
            keys = [str(p) for p in project if str(p or "").strip()]
            if keys:
                where.append(f"{expr} IN ({','.join('?' * len(keys))})")
                params.extend(keys)
        elif project.startswith("!"):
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
            parts.append("id IN (SELECT chunk_id FROM chunk_codes WHERE kind IN ('fr','ft','chtz','bp')"
                         " AND code IN (" + ",".join("?" * len(forms)) + "))")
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
    return where, params


def _filter_ids(con, source=None, chtz=None, bp=None, ft=None, fr=None,
                origin=None, author=None, doc_id=None, codes=None,
                lemma_like=None, folder=None, project=None,
                date_from=None, date_to=None, has_attachments=None,
                space=None, section=None, under=None,
                author_role=None, docs=None) -> list[int] | None:
    """id фрагментов, прошедших фильтры; `None` — фильтров нет, ограничений нет."""
    where, params = _filter_where(
        con, source=source, chtz=chtz, bp=bp, ft=ft, fr=fr, origin=origin,
        author=author, doc_id=doc_id, codes=codes, lemma_like=lemma_like,
        folder=folder, project=project, date_from=date_from, date_to=date_to,
        has_attachments=has_attachments, space=space, section=section, under=under,
        author_role=author_role, docs=docs)
    if not where:
        return None
    sql = "SELECT id FROM chunks WHERE " + " AND ".join(where)
    return [r[0] for r in con.execute(sql, params)]


LAST_TIMINGS: dict = {}   # замер последнего поиска: нужно для разбора медленных ответов
# Как был понят последний запрос: интент «определение», термин, перевод (кросс-язык).
# Панель показывает это под выдачей — иначе непонятно, почему выдача изменилась.
LAST_PLAN: dict = {}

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


def _is_substantive(text: str, has_attachments: bool = False) -> bool:
    """Полноценный ли фрагмент: в нём есть на что смотреть, а не две строки таблицы.

    Фрагмент с вложением считается полноценным независимо от длины текста: письмо-
    сопроводиловка («Высылаю обновленную версию ПМИ v4…») по природе короткое, но именно
    оно указывает на файл. Раньше такие письма попадали в «огрызки» и выбрасывались, если
    в выдаче уже было ≥2 длинных фрагментов — вместе с единственной ссылкой на документ.

    Мини-глоссарий на 3 термина («ПФ | Печатная форма», «ТЧ | Табличная часть»)
    формально не пустой, но ответа не даёт — в выдаче он читается как шляпа.
    Прозаические документы (отчёт об обследовании, протокол, текст ЧТЗ) таблиц не имеют
    вовсе: раньше фильтр считал их «шляпой» поголовно (1238 чанков из 1240), и документ
    не мог попасть в выдачу, даже когда ранжирование ставило его высоко.
    """
    body = text or ""
    if has_attachments:
        return True
    rows = sum(1 for ln in body.splitlines() if "|" in ln and len(ln.strip()) > 12)
    # листы Excel/мастер-файла пишутся позиционными рядами без «|» (ячейка — с новой
    # строки, запись — через пустую): считаем такие строки строками таблицы, иначе
    # фрагмент реестра выглядел «шляпой» и проигрывал соседям при схлопывании
    marker = body.find("Строки:")
    if marker != -1:
        rows = max(rows, sum(1 for ln in body[marker + 7:].splitlines()
                             if len(ln.strip()) > 2 and ln.strip() != "—"))
    # запись реестра ФР и прочие «полевые» фрагменты Excel/мастер-файла идут без «|»:
    # строки вида «Концепция реализация: …» тоже считаем строками таблицы
    rows = max(rows, sum(1 for ln in body.splitlines()
                         if re.match(r"^[А-ЯЁA-Z][^:\n]{2,60}: \S", ln.strip())))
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


_FILE_EXT = re.compile(
    r"\b(?:xlsx|xlsm|xlsb|xls|docx|docm|doc|pdf|msg|eml|pptx|ppt|csv|txt|zip|7z|rar|png|jpe?g)\b")


def attachment_names(record) -> list[str]:
    """Имена вложений фрагмента из `meta_json` — для выдачи и подписи.

    Отображаемое имя живёт только в JSON: в `chunk_codes` (kind='attach') лежит
    нормализованная строка для поиска, и восстанавливать из неё «ПМИ_v4.xlsx»
    нельзя — теряются подчёркивания и регистр.
    """
    raw = record.get("meta_json") if isinstance(record, dict) else None
    if not raw:
        return []
    try:
        meta = json.loads(raw)
    except (TypeError, ValueError):
        return []
    out: list[str] = []
    for att in (meta.get("attachments") or []):
        name = att.get("name") if isinstance(att, dict) else att
        ctype = (att.get("content_type") if isinstance(att, dict) else "") or ""
        name = str(name or "").strip()
        # картинки подписи (`image001.png`, GUID-аватар) вложением не считаем: иначе флаг
        # «есть вложение» горел бы у половины переписки, а короткое письмо-подпись
        # перестало бы быть огрызком и вытесняло содержательные ответы
        if name and store.attachment_kind(name, ctype) == store.DOC_ATTACH and name not in out:
            out.append(name)
    return out


def attachment_matches(con, text: str, limit: int = 200) -> list[int]:
    """Чанки, у которых имя вложения содержит запрос — поиск по имени файла.

    Канал включается только когда запрос похож на имя файла: есть расширение
    (`.xlsx`, `.docx`, …) или нормализованная строка не короче 10 символов. Иначе
    любой запрос «ПМИ …» тянул бы все письма с вложениями по подстроке в имени —
    «пми v4» совпадает с «пми v4 xlsx», и выдача среза почты размывалась бы.
    """
    norm = store.norm_attachment(text)
    if not norm:
        return []
    if not _FILE_EXT.search(norm) and len(norm) < 10:
        return []
    rows = con.execute(
        "SELECT DISTINCT chunk_id FROM chunk_codes"
        " WHERE kind = 'attach' AND code LIKE ? ORDER BY chunk_id LIMIT ?",
        (f"%{norm}%", int(limit))).fetchall()
    return [r[0] for r in rows]


def _hybrid_once(con, query: str, k: int, *, source, chtz, bp, ft, fr, origin,
                 author, doc_id, codes, threshold, lemma_like=None, folder=None,
                 per_doc_limit: int = 2, project=None,
                 date_from=None, date_to=None, dedupe_chtz: bool = False,
                 q_lemma_raw: str | None = None, has_attachments=None,
                 q_original: str | None = None, space=None, section=None,
                 under=None, author_role: str | None = None,
                 docs=None, deep: int | None = None,
                 definition_term: str | None = None) -> list[dict]:
    import time as _t
    _TID = _trace_id()          # KB_TRACE_ID=<id> — печатать путь фрагмента по этапам
    t_start = _t.perf_counter()
    marks: dict[str, float] = {}
    def _mark(name: str) -> None:
        marks[name] = round((_t.perf_counter() - t_start) * 1000, 1)
    allowed = _filter_ids(con, source, chtz, bp, ft, fr, origin, author, doc_id, codes,
                          lemma_like, folder, project, date_from, date_to, has_attachments,
                          space=space, section=section, under=under,
                          author_role=author_role, docs=docs)
    _mark("filter")
    allowed_set = set(allowed) if allowed is not None else None
    if allowed_set is not None and not allowed_set:
        return []
    # Скрытые исключениями id: даже там, где кодовая находка намеренно обходит фильтры
    # (only_code), устаревший или ошибочный фрагмент отдавать нельзя.
    hidden = exclusions.hidden_ids(con) if allowed_set is not None else set()

    # Фразовый гейт для коротких «цитатных» запросов. FTS-AND пропускает фрагменты, где
    # слова запроса стоят в разных местах («задание» в одном разделе, «отбор» в другом),
    # а векторный канал тянет созвучное без единого общего слова: на «задание на отбор»
    # в выдачу попадали ААБ07 и ААБ03, где этих слов нет вовсе. Если точная фраза запроса
    # в корпусе есть (хотя бы два вхождения) — считаем подтверждёнными только её.
    q_lemma = textutil.lemmatize(query)
    q_terms = q_lemma.split()
    if 2 <= len(q_terms) <= 4:
        try:
            rows = con.execute(
                "SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH ? LIMIT 400",
                (f'"{q_lemma}"',)).fetchall()
        except Exception:
            rows = []
        phrase_ids = {r[0] for r in rows}
        if allowed_set is not None:
            phrase_ids &= allowed_set
        # «Все слова в любом порядке» — вторая допустимая лексическая опора. Раньше гейт
        # оставлял ТОЛЬКО точную фразу: запрос «наименование груза в задании на перевозку»
        # давал фразу целиком в 2 сводках цепочек, гейт сужал поиск до них, и сами письма
        # с полем «Наименование груза» (там нет слова «задание») выпадали из выдачи совсем
        # — срез «Почта» отдавал 2 фрагмента вместо десятков.
        and_ids: set[int] = set()
        try:
            and_rows = con.execute(
                "SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH ? LIMIT 400",
                (" AND ".join(f'"{t}"' for t in q_terms),)).fetchall()
            and_ids = {r[0] for r in and_rows}
            if allowed_set is not None:
                and_ids &= allowed_set
        except Exception:
            and_ids = set()
        if len(phrase_ids) >= 2:
            gate = phrase_ids | and_ids
            allowed_set = gate
            marks["phrase_gate"] = len(gate)
    _mark("phrase")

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
    coverage_ids: list[int] = []        # фрагменты, где есть ВСЕ слова запроса (FTS-AND)
    phrase_ids: set[int] = set()        # из них — где есть дословная фраза запроса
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
                    # Но только когда ЯВНЫХ фильтров нет вовсе: иначе находка по коду
                    # обходит их (--bp ЗКП отдавал письмо-резюме без кода БП). Фильтр
                    # источника тоже явный: срез «Confluence» не должен получать письма —
                    # ровно это и было при `--source confluence` + коде в запросе.
                    only_code = bool(codes) and not (chtz or bp or ft or fr or source
                                                     or space or section or author
                                                     or folder or origin or doc_id)
                    if (allowed_set is None or r[0] in allowed_set or only_code) \
                            and r[0] not in hidden and r[0] not in code_ids:
                        code_ids.append(r[0])
    # третий вариант — префиксный: «бюджетные» лемматизируется в «бюджетный», а в тексте
    # стоит «бюджета» → «бюджет»; BM25 не связывает эти формы, и фрагмент «нет бюджета
    # ни на одно лишнее хочу» не находился по запросу «бюджетные ограничения проекта»
    # префикс берём по КОРНЮ (первые 5 букв), а не по лемме целиком: «бюджетные» →
    # «бюджетный», а в тексте «бюджета» → «бюджет»; префикс «бюджетн*» такое не находит,
    # а «бюдже*» находит обе формы
    stems = [f"{t[:5]}*" for t in q_terms if len(t) >= 6]
    exprs = [q_lemma, " OR ".join(q_lemma.split())] if q_lemma else []
    if stems:
        exprs.append(" OR ".join(stems))
    # фильтр по источнику применяем ВНУТРИ FTS-запроса: иначе пул набивается чужими
    # корпусами (ЧТЗ, модель), а при отборе «Чаты» от него остаются единицы — целевой
    # фрагмент с рангом 1011 не попадал ни в lex, ни в выдачу
    src_clause, src_params = "", []
    _src_pred, _src_params = _source_clause(source)
    if _src_pred:
        src_clause = " AND " + _src_pred.replace("source", "c.source")
        src_params = _src_params
    for expr in exprs:
        if not expr:
            continue
        # префиксному варианту нужен более широкий пул: он находит больше кандидатов,
        # и целевой фрагмент с рангом 249 не попадал даже в 160 строк
        # пул не должен зависеть от k: иначе смена «10 → 20» переставляет выдачу
        # (фрагмент был 11-м при k=100 и пропадал при k=20)
        limit = max(k * 40, 2000) if (stems and expr in stems) else max(k * 8, 600)
        if src_clause:
            rows = con.execute(
                "SELECT f.rowid FROM chunks_fts f JOIN chunks c ON c.id = f.rowid "
                "WHERE f.chunks_fts MATCH ?" + src_clause + " ORDER BY rank LIMIT ?",
                (expr, *src_params, limit)).fetchall()
        else:
            rows = con.execute(
                "SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH ? ORDER BY rank LIMIT ?",
                (expr, limit)).fetchall()
        lex_ids = [r[0] for r in rows if allowed_set is None or r[0] in allowed_set]
        if lex_ids:
            # AND-выражение «все слова вопроса» — это полное покрытие, его надо наградить
            # отдельно: RRF за позицию в FTS ставит такое письмо в один ряд с фрагментами,
            # где есть только тема, и редкий код в тексте проигрывал коду в заголовке.
            coverage_ids = list(lex_ids) if expr == q_lemma else []
            break
    if _TID:
        print(f"[trace] lex_ids={len(lex_ids)} цель={'есть #' + str(lex_ids.index(_TID) + 1) if _TID in lex_ids else 'НЕТ'}"
              f" expr={expr[:70]!r}", file=sys.stderr, flush=True)
    # 1c. дата/номер из запроса в ЗАГОЛОВКЕ документа. У встреч дата и тема живут только
    # в doc_title («Видео Встреч / 29.01.2026_Вопросы к ЧТЗ»), а в тексте чанка их нет:
    # запрос «видео 29.01.2026» отдавал другие встречи, хотя нужная есть в базе.
    title_ids: list[int] = []
    for token in re.findall(r"\d{2}[.\-/]\d{2}[.\-/]\d{2,4}", query or ""):
        rows = con.execute(
            "SELECT rowid FROM chunks WHERE doc_title LIKE ? ORDER BY chunk_no LIMIT ?",
            (f"%{token}%", max(k * 6, 60))).fetchall()
        for r in rows:
            if (allowed_set is None or r[0] in allowed_set) and r[0] not in title_ids:
                title_ids.append(r[0])
    # ссылка Confluence в запросе: «…/pages/329586794/29.01.2026_Вопросы+к+ЧТЗ» —
    # ищем по pageId в meta.url, иначе страницу «по ссылке» не найти
    for pid in re.findall(r"/pages/(\d{6,})", query or ""):
        rows = con.execute(
            "SELECT rowid FROM chunks WHERE json_extract(meta_json,'$.url') LIKE ? "
            "ORDER BY chunk_no LIMIT ?", (f"%{pid}%", max(k * 6, 60))).fetchall()
        for r in rows:
            if (allowed_set is None or r[0] in allowed_set) and r[0] not in title_ids:
                title_ids.append(r[0])
    # (канал по терминам в заголовке пробовал — «видео», «бюджет» есть в названиях многих
    #  документов, и такие фрагменты вытесняли точные попадания; оставлен только канал дат)
    if code_ids:                     # точные совпадения кода — первыми в лексическом списке
        lex_ids = code_ids + [c for c in lex_ids if c not in code_ids]
    if title_ids:                    # совпадение даты в заголовке — тоже первыми
        lex_ids = title_ids + [c for c in lex_ids if c not in title_ids]

    # 1a. имена вложений: «ПМИ_v4.xlsx» должен находить письмо, к которому файл приложен.
    # До этой правки имя файла жило только в meta_json, и запрос по нему отдавал совсем
    # другие письма — с похожим текстом, но без самого вложения.
    att_ids = [c for c in attachment_matches(con, q_original or query)
               if allowed_set is None or c in allowed_set]
    if att_ids:
        lex_ids = att_ids + [c for c in lex_ids if c not in att_ids]

    # 1b. фразовый канал по ИСХОДНОМУ запросу. abbrev.expand раздувает «ПМИ v4» до
    # «пми v4 программа методика испытание»: точная фраза перестаёт попадать в strict-AND,
    # фразовый гейт (2–4 термина) отключается, и короткое письмо с этой фразой выпадает
    # из лексики целиком — остаётся только вектор, которого не хватает против фильтра
    # «огрызков». Фраза исходного запроса возвращает такие документы в пул.
    raw_phrase = (q_lemma_raw or "").strip()
    raw_terms = raw_phrase.split()
    if 2 <= len(raw_terms) <= 4 and raw_phrase and raw_phrase != q_lemma:
        try:
            rows = con.execute(
                "SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH ? LIMIT 400",
                ('"%s"' % raw_phrase,)).fetchall()
        except sqlite3.OperationalError:
            rows = []
        phrase_raw = [r[0] for r in rows if allowed_set is None or r[0] in allowed_set]
        if phrase_raw:
            lex_ids = phrase_raw + [c for c in lex_ids if c not in phrase_raw]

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
    # Матрица векторов может отсутствовать (индекс пересобирается, файл удалён, сборка
    # не дошла до сохранения). Это не повод ронять весь поиск: как и при недоступном
    # эмбеддере, отдаём лексику и помечаем выдачу degraded.
    try:
        mat = store.load_vectors()
    except Exception as e:                      # noqa: BLE001 — нет файла / битый .npy
        mat = None
        q_vec = None
        degraded = True
        print(f"поиск: матрица векторов недоступна ({type(e).__name__}: {e}) — "
              f"только лексический поиск", file=sys.stderr, flush=True)

    if q_vec is None:
        vec = []
    elif allowed_set is None:
        cos_all = np.asarray(mat @ q_vec)
        order = np.argsort(-cos_all)[: max(k * 8, 600)]
        vec = [(int(i) + 1, float(cos_all[i])) for i in order]
    else:
        idx = np.fromiter(allowed_set, dtype=np.int64) - 1
        idx.sort()
        sub = np.asarray(mat[idx]) @ q_vec
        # пул кандидатов не может быть равен k*8: короткие чанки-подписи дают завышенный
        # косинус и вытесняют содержательные фрагменты ещё ДО переранжирования
        # (1656 на 1809 символов не попадал в топ-48 и потому исчезал из выдачи)
        pool = max(k * 8, 600)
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
            # пул редких терминов НЕ привязываем к k: при k=8 это 48 строк, и целевой
            # чат-эпизод, стоящий в term-списке 49-м, терял буст (1.2+0.6*matched)/(60+rank).
            # Замер: k=6/8 — «не найдено», k=12 (72 строки) — 6-е место. То есть провал
            # зависел от размера выдачи, а не от релевантности.
            rows = con.execute(
                "SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH ? ORDER BY rank LIMIT ?",
                (expr, max(k * 6, 200)),
            ).fetchall()
            term_ids = [r[0] for r in rows if allowed_set is None or r[0] in allowed_set]
        except sqlite3.OperationalError:
            term_ids = []

    if _TID:
        print(f"[trace] term_ids={len(term_ids)} редкие={rare_terms} "
              f"цель={'есть' if _TID in term_ids else 'НЕТ'}",
              file=sys.stderr, flush=True)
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
    # 3b. полное покрытие запроса и дословная фраза. Механизм провала: «ПРД173 наименование
    # груза» — письмо 15.01 содержит все три слова и имя поля «Наименование груза» в кавычках,
    # но его косинус 0.37 (ниже порога 0.45), а лексический канал ставит его 9-м из 9: RRF
    # за позицию (0.0145) меньше, чем у писем, где код есть только в теме письма. Итог — 39-е
    # место при 26 слотах, в выдачу не попадало. Полное покрытие + фраза — сильный признак,
    # он и должен решать, а не косинус по одному слову.
    if coverage_ids:
        cover_prio: set[int] = set(coverage_ids)
        for cid in coverage_ids:
            scores[cid] = scores.get(cid, 0.0) + 0.02
        # дословная фраза из запроса (имя поля «Наименование груза» в кавычках) — среди
        # фрагментов, где есть ВСЕ слова: фраза без покрытия не признак (проверено —
        # плоский бонус за пару слов вытеснял точные попадания по косинусу).
        phr = _query_phrase(q_original or query)
        if phr:
            _ph = coverage_ids[:400]
            _marks = ",".join("?" * len(_ph))
            _like = " OR ".join(["text LIKE ?"] * len(phr))
            try:
                for r in con.execute(
                        f"SELECT id FROM chunks WHERE id IN ({_marks}) AND ({_like})",
                        (*_ph, *[f"%{w}%" for w in phr])).fetchall():
                    scores[r[0]] = scores.get(r[0], 0.0) + 0.035
                    phrase_ids.add(r[0])
            except sqlite3.Error:
                pass
    else:
        cover_prio = set()
    # точная дата в заголовке — сильный признак: поднимаем такие фрагменты над «похожими»
    # встречами, у которых совпала тема, но не дата
    for cid in (title_ids if 'title_ids' in dir() else []):
        scores[cid] = scores.get(cid, 0.0) + 0.06
    # (штраф за отсутствие даты в заголовке пробовал — он роняет целевые фрагменты
    #  ниже порога отбора, поэтому оставлен только положительный буст)

    ranked = sorted(scores.items(), key=lambda kv: -kv[1])
    if _TID:
        _posn = next((i + 1 for i, (c, _s) in enumerate(ranked) if c == _TID), None)
        print(f"[trace] ranked={len(ranked)} цель_место={_posn} score={scores.get(_TID)} "
              f"cos={cos_map.get(_TID)}", file=sys.stderr, flush=True)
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
    # имя файла — буквальное совпадение: косинус длинного запроса «ПМИ_v4.xlsx» ниже
    # порога, но это не повод выбрасывать письмо, к которому файл приложен
    att_prio: set[int] = set(att_ids)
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
    # 3d. режим «определение»: фрагмент, где рядом с термином стоит маркер определения
    # («… is defined as …», «… — это …»), полезнее фрагмента, где термин лишь упомянут
    # по теме. Буст аддитивный и в единицах RRF (позиция ≈ 0.016), поэтому он поднимает
    # определение на 2–3 места, но не вытесняет точные кодовые находки.
    if definition_term:
        _dw = float(config.definition_intent().get("boost") or 0.05)
        for _cid, _ch in chunks.items():
            _d = query_intent.definition_score((_ch or {}).get("text") or "", definition_term)
            if _d:
                scores[_cid] = scores.get(_cid, 0.0) + _dw * _d
    if _is_mail_source(source):
        # почта: свежесть — первый ключ, релевантность — второй (внутри группы)
        ranked = sorted(scores.items(),
                        key=lambda kv: (_recency_bucket(chunks.get(kv[0]) or {}), -kv[1]))
    else:
        ranked = sorted(scores.items(), key=lambda kv: -kv[1])

    # 4. порог, дедупликация соседних чанков, лимит на документ
    out: list[dict] = []
    # k — размер страницы, deep — сколько всего собираем после фильтров («искать далее»).
    # Пулы кандидатов (vec/lex/term) считаются по k и НЕ растут от deep: иначе пагинация
    # меняла бы ранжирование головы, и страницы переставали бы стыковаться.
    cap = max(k, deep or k)
    seen: dict[tuple, dict] = {}
    per_doc: dict[tuple, int] = {}
    seen_chtz: set[str] = set()      # при dedupe_chtz — какие ЧТЗ уже представлены в выдаче
    taken_sigs: list[tuple[str | None, set[str]]] = []
    thread_taken = 0
    THREAD_LIMIT = 3        # цепочек в выдаче не больше трёх: остальное — письма-первоисточники
    for cid, score in ranked:
        ch = chunks.get(cid)
        if cid == _TID:
            print(f"[trace] в цикле: чанк={'есть' if ch else 'НЕТ'} score={score:.5f} "
                  f"out={len(out)} cap={cap} weak={cos_map.get(cid, 0.0) < threshold} "
                  f"shell={is_shell_chunk((ch or {}).get('text') or '')}", file=sys.stderr, flush=True)
        if not ch:
            continue
        if is_shell_chunk(ch.get("text") or ""):
            continue          # название таблицы или оглавление без содержимого — шум в выдаче
        if dedupe_chtz and ch.get("source") == "chtz":
            # в срезе ЧТЗ одна строка выдачи = один ЧТЗ: пользователь спрашивает «в каком ЧТЗ
            # это есть», а не «какой фрагмент». Без этого 4 чанка ФДС05 занимали слоты и
            # релевантный МВА06 (ПФ «Задание на отбор с аналогами») не попадал в выдачу вовсе.
            ccode = (ch.get("chtz") or "").strip().upper() or str(ch.get("doc_id") or "")
            if ccode in seen_chtz:
                continue
        else:
            ccode = ""
        cos = cos_map.get(cid, 0.0)
        # точное совпадение кода из запроса порогом не отсекается: косинус тут ни при чём,
        # код — это буквальное попадание (иначе «ПРД.01.12» терял чанк-начало раздела)
        if q_vec is not None and cos < threshold and cid not in code_prio and cid not in att_prio \
                and cid not in cover_prio \
                and cid not in set(title_ids if 'title_ids' in dir() else []):
            # Пока не набрали страницу (в ленте — всю глубину), добираем кандидатов с косинусом
            # ниже порога: иначе при запросе «20 фрагментов» порог 0.45 отдавал 4–5 штук
            # (длинные чат-эпизоды с разметкой дают 0.30–0.44). Такие помечаем weak, порядок
            # сильных не меняется, поэтому в ленте они встают в хвост, а не в голову.
            if len(out) >= cap:
                continue
        weak = bool(q_vec is not None and cos < threshold)
        key = (ch["source"], ch["doc_id"])
        # у чата лимит «на документ» считается по ДНЮ: иначе одна переписка занимает
        # все слоты (doc_id у чата — название чата, а не документ), и выдача из разных
        # дней месяца режется до 4 фрагментов
        limit_key = key
        if ch.get("source") == "chat":
            try:
                _meta = json.loads(ch.get("meta_json") or "{}")
            except (TypeError, ValueError):
                _meta = {}
            day = str(_meta.get("date_from") or "")[:10]
            limit_key = (ch["source"], ch["doc_id"], day)
            # Граница «соседства» в чате — не chunk_no: там нумерация частей начинается
            # заново у каждого сообщения (1, 2), и «часть 1 из 2» следующего сообщения
            # выглядела соседом «части 2 из 2» предыдущего. Содержательная часть
            # отбрасывалась как дубль, а её «сосед» затем выбрасывался шагом 5 —
            # обсуждение исчезало из выдачи целиком даже при k=100. Границу задаёт
            # идентификатор сообщения в Telegram (meta_json.from).
            key = (ch["source"], ch["doc_id"], day, _meta.get("from"))
        atts = attachment_names(ch)
        item = {"id": cid, "score": round(score, 5),
                "cos": (round(cos, 4) if q_vec is not None else None),
                "weak": weak,
                "degraded": degraded,
                # явный ключ вложения: имена — для показа, флаг — для фильтров и для модели.
                # Оба поля считаются из meta_json только для попавших в выдачу фрагментов.
                "attachments": atts, "has_attachments": bool(atts), **ch}
        prev = seen.get(key)
        if prev and abs((ch["chunk_no"] or 0) - (prev["chunk_no"] or 0)) <= 1:
            # сосед по документу уже в выдаче. Раньше просто отбрасывали текущий, из-за чего
            # «часть 2 из 2» (короткая) вытесняла «часть 1 из 2» с самими данными.
            # Заменяем только на чанк с БОЛЬШИМ числом строк данных: иначе правило меняло
            # местами равные по типу фрагменты (шаг ПМИ 35 уезжал из-за шага 36 подлиннее)
            richer_now, len_now = _richness(item)
            richer_prev, _ = _richness(prev)
            # содержательность важнее «числа строк данных»: у чата таблиц нет вовсе,
            # и часть с самим вопросом проигрывала короткому хвосту соседнего эпизода
            sub_now = _is_substantive(ch.get("text") or "", bool(item.get("has_attachments")))
            sub_prev = _is_substantive(prev.get("text") or "", bool(prev.get("has_attachments")))
            if (sub_now and not sub_prev) or (richer_now >= 2 and richer_now > richer_prev):
                for idx, kept in enumerate(out):
                    if kept.get("id") == prev.get("id"):
                        out[idx] = item
                        seen[key] = item
                        break
            continue
        if per_doc.get(limit_key, 0) >= per_doc_limit:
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
        per_doc[limit_key] = per_doc.get(limit_key, 0) + 1
        if ccode:
            seen_chtz.add(ccode)
        if sig:
            taken_sigs.append((ch.get("doc_id"), sig))
        out.append(item)
        if cid == _TID:
            print(f"[trace] ДОБАВЛЕН в out: место {len(out)}", file=sys.stderr, flush=True)
        if ch.get("source") == "email_thread":
            thread_taken += 1
        if len(out) >= cap + 20:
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
    strong = [h for h in out if _is_substantive(h.get("text") or "", h.get("has_attachments"))]
    res = strong if len(strong) >= 2 else out
    # 5б. дословная фраза из запроса — в голову выдачи. Косинус длинного письма ниже порога,
    # а в глубокой ленте (cap = DEEP_POOL) слабые фрагменты набираются сотнями и обгоняют
    # точное попадание по посерийному весу источника. Буквальное совпадение («Наименование
    # груза» в кавычках) — признак сильнее любого косинуса, как и имя вложения.
    if phrase_ids:
        hoist = phrase_ids & set(coverage_ids)
        if hoist:
            res = [h for h in res if h.get("id") in hoist] + \
                  [h for h in res if h.get("id") not in hoist]
    if _TID:
        _p = next((i + 1 for i, h in enumerate(res) if h.get("id") == _TID), None)
        print(f"[trace] out={len(out)} strong={len(strong)} res={len(res)} "
              f"цель_место={_p}", file=sys.stderr, flush=True)
    return res[:cap]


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


def _doc_key(ch: dict) -> tuple:
    """Ключ источника для повторов в ленте: (источник, документ)."""
    return (ch.get("source"), ch.get("doc_id"))


def _page_slice(hits: list[dict], offset: int, limit: int) -> tuple[list[dict], dict]:
    """Страница ленты: срез одного и того же глубокого списка, без переранжирования.

    «Искать далее» — продолжение выдачи, а не новый поиск: список считается один раз
    (фиксированная глубина, пулы от размера страницы), поэтому страницы стыкуются без
    пересечений, а голова не переставляется — в отличие от повторного вызова с большим k.

    Внутри страницы сначала идут источники, которых не было на предыдущих страницах, потом
    повторы (помечаются `same_doc`): обсуждение, где ответ лежит в «части 1», а выше показана
    «часть 2» того же документа, доходит до пользователя, но не вытесняет новые документы.
    """
    chunk = hits[offset:offset + limit]
    seen = {_doc_key(h) for h in hits[:offset]}
    fresh = [h for h in chunk if _doc_key(h) not in seen]
    repeat = [{**h, "same_doc": True} for h in chunk if _doc_key(h) in seen]
    page = fresh + repeat
    total = len(hits)
    info = {"total": total, "offset": offset, "limit": limit,
            "next_offset": offset + len(page),
            "exhausted": offset + len(page) >= total}
    return page, info


def _neighbour_hits(con, query: str, hits: list[dict], limit: int = 15,
                    cap: int = 24) -> dict[int, list[dict]]:
    """Соседние фрагменты документов из выдачи — режим «шире»: {id родителя: [соседи]}.

    «Дальше» отдаёт тот же уровень релевантности, «шире» заходит ВНУТРЬ документа: ответ часто
    разбит на части, и рядом с показанной «частью 2» лежит «часть 1» с самим вопросом. Соседи
    вставляются сразу за своим родителем (а не в хвост ленты), порог ниже основного (`0.30`).

    Граница соседства зависит от источника: у почты/ЧТЗ/встреч это `chunk_no ± 1`, а у чата
    `chunk_no` начинается заново у каждого сообщения (1, 2) — поэтому там сосед определяется
    идентификатором сообщения (`meta_json.from`), иначе «соседом» оказывались все «части 2»
    чата сразу (замер: 1636 лишних фрагментов на один запрос).
    """
    if not hits:
        return {}
    try:
        q_vec = embed.embed_one_cached(query)
        mat = store.load_vectors()
    except Exception:                       # нет сети/ключа/матрицы — «шире» просто не расширит
        return {}
    have = {h.get("id") for h in hits}
    out: dict[int, list[dict]] = {}
    total = 0
    for h in hits[:limit]:
        src, doc = _doc_key(h)
        if not doc:
            continue
        if src == "chat":
            try:
                meta = json.loads(h.get("meta_json") or "{}")
            except (TypeError, ValueError):
                meta = {}
            msg_id = meta.get("from")
            if msg_id is None:
                continue
            rows = con.execute(
                "SELECT id FROM chunks WHERE source='chat' AND doc_id=? "
                "AND json_extract(meta_json,'$.from')=? LIMIT 8", (doc, msg_id)).fetchall()
        else:
            base_no = h.get("chunk_no") or 0
            near = [n for n in (base_no - 1, base_no + 1) if n > 0]
            if not near:
                continue
            marks = ",".join("?" * len(near))
            rows = con.execute(
                f"SELECT id FROM chunks WHERE source=? AND doc_id=? AND chunk_no IN ({marks}) "
                "LIMIT 4", (src, doc, *near)).fetchall()
        for (cid,) in rows:
            if cid in have:
                continue
            cos = float(np.asarray(mat[cid - 1]) @ q_vec)
            if cos < config.COS_THRESHOLD_NEIGHBOUR:
                continue
            ch = store.get_chunks(con, [cid]).get(cid)
            if not ch:
                continue
            atts = attachment_names(ch)
            out.setdefault(h.get("id"), []).append(
                {"id": cid, "score": 0.0, "cos": round(cos, 4), "weak": True,
                 "degraded": False, "neighbour": True, "attachments": atts,
                 "has_attachments": bool(atts), **ch})
            have.add(cid)
            total += 1
        if total >= cap:
            break
    for items in out.values():
        items.sort(key=lambda x: -(x.get("cos") or 0))
    return out


def _query_phrase(q: str) -> list[str]:
    """Дословные фразы из запроса (2–3 значимых слова) в вариантах регистра.

    Имя поля или термин в источнике обычно написано с заглавной и в кавычках
    («Наименование груза»), а в запросе — строчными. SQLite `lower()` кириллицу не
    понижает, поэтому варианты перечисляются явно и ищутся как подстроки.
    """
    words = re.findall(r"[А-Яа-яЁёA-Za-z]{4,}", q or "")
    out: list[str] = []
    for n in (3, 2):
        for i in range(len(words) - n + 1):
            low = " ".join(w.lower() for w in words[i:i + n])
            cap = low[:1].upper() + low[1:]
            for v in (low, cap):
                if v not in out:
                    out.append(v)
    return out[:6]


def _trace_id() -> int:
    """id фрагмента из `KB_TRACE_ID` для трассировки пути по этапам поиска."""
    raw = os.environ.get("KB_TRACE_ID", "")
    return int(raw) if raw.isdigit() else 0


def _merge_by_rank(lists: list[list[dict]], k: int,
                   per_doc_limit: int = 6, def_terms: list[str | None] | None = None,
                   boost: float = 0.0) -> list[dict]:
    """Слить выдачи нескольких проходов (разные формулировки запроса) по RRF.

    Кросс-языковые проходы отвечают на один вопрос разными словами, и их косинусы
    несопоставимы (русский термин против английского в англоязычном корпусе) —
    сливаем по позициям, как в основном ранжировании. Лимит на документ общий:
    иначе один документ занимает все слоты сразу из двух проходов.

    `def_terms` — термин определения для каждого прохода (или None): буст «здесь
    определение» применяется и на слиянии, иначе второй языковой проход вытеснял
    найденное определение из головы выдачи.
    """
    scores: dict[int, float] = {}
    by_id: dict[int, tuple[dict, int]] = {}
    for idx, hits in enumerate(lists):
        for rank, h in enumerate(hits or []):
            cid = h.get("id")
            if cid is None:
                continue
            scores[cid] = scores.get(cid, 0.0) + 1.0 / (config.RRF_K + rank + 1)
            by_id.setdefault(cid, (h, idx))
    if def_terms and boost:
        from .query_intent import definition_score
        for cid in scores:
            h, idx = by_id[cid]
            term = def_terms[idx] if idx < len(def_terms) else None
            if term:
                d = definition_score(h.get("text") or "", term)
                if d:
                    scores[cid] += boost * d
    per_doc: dict[tuple, int] = {}
    out: list[dict] = []
    # tie-breaker по id: при равных баллах порядок не должен зависеть от того, каким
    # проходом фрагмент найден первым, иначе один и тот же вопрос на разных языках
    # давал бы разный порядок выдачи
    for cid, _score in sorted(scores.items(), key=lambda kv: (-kv[1], kv[0])):
        h = by_id[cid][0]
        key = (h.get("source"), h.get("doc_id"))
        if per_doc.get(key, 0) >= per_doc_limit:
            continue
        per_doc[key] = per_doc.get(key, 0) + 1
        out.append(h)
        if len(out) >= k:
            break
    return out


def hybrid(query: str, k: int = config.TOP_K, *, source=None, chtz=None, bp=None,
           ft=None, fr=None, origin=None, author=None, doc_id=None, lemma_like=None,
           folder=None, project=None, threshold: float = config.COS_THRESHOLD,
           respect_codes: bool = True, date_from=None, date_to=None,
           has_attachments=None, space=None, section=None, under=None,
           docs=None, author_role: str | None = None, deep: int | None = None,
           wider: bool = False, definition: bool | None = None,
           intent_plan: dict | None = None) -> list[dict]:
    _TID = _trace_id()          # KB_TRACE_ID=<id> — печатать путь фрагмента по этапам
    con = store.connect()
    LAST_TIMINGS.clear()
    LAST_TIMINGS["passes"] = []
    try:
        if project is None:
            project = config.DEFAULT_PROJECT      # по умолчанию — только основной проект
        # Как понять запрос: определение (тогда ищем термин, а не всю фразу) и нужен ли
        # перевод на язык корпуса. Решение принимается ДО expand и до лемматизации:
        # именно служебные слова «определение»/«definition» портили и вектор, и гейт.
        qp = dict(intent_plan) if intent_plan else query_intent.plan(query, force=definition)
        if intent_plan is not None:
            # Наследование интента: вызывающий (скрининг «Анализа», исследование) планирует
            # вопрос ОДИН раз — по формулировке пользователя — и передаёт готовый план
            # каждому языковому варианту. Без этого каждый перевод планировался заново, и
            # режим «определение», порог и буст зависели от языка варианта; включённый
            # кросс-язык порождал ещё и обратные переводы (вариант × язык × источник).
            # Свои переводы такому вызову не нужны: языки уже перечислены вызывающим.
            qp["alt_queries"] = []
            qp["alt_query"] = None
        LAST_PLAN.clear()
        LAST_PLAN.update(qp)
        definition_term = qp.get("term") or "" if qp.get("intent") == "definition" else ""
        if definition_term:
            query = definition_term
        # аббревиатуры («КП», «ТЧ», «НСИ») дают слабый вектор и не имеют лексической опоры:
        # дописываем расшифровки — замер на срезе ПМИ поднял целевой пункт с 19-го места на 1-е.
        # Леммы ДО expand сохраняем отдельно: по ним ищется точная фраза исходного запроса,
        # иначе растянутый запрос теряет точные попадания (см. _hybrid_once, блок «1b»).
        q_lemma_raw = textutil.lemmatize(query)
        q_original = query          # до expand: по нему ищется имя файла вложения
        query = abbrev.expand(query)
        # в почте и переписке «режим кода» вредит: у писем нет размеченных fr_codes/chtz,
        # и фильтр «своих кодов» срезает выдачу до пары писем. Здесь код — обычный текст.
        mail_scope = _is_mail_source(source) or (
            isinstance(source, (list, tuple, set)) and "chat" in source)
        codes = (metadata.codes_in_query(query)
                 if respect_codes and not (fr or ft or chtz) and not mail_scope else [])
        thr = min(threshold, config.COS_THRESHOLD_WIDE) if wider else (
            min(threshold, 0.35) if codes else threshold)
        if definition_term:
            # один термин даёт честно меньший косинус, чем длинный вопрос: не отправляем
            # найденные определения в хвост как «слабые»
            thr = min(thr, config.COS_THRESHOLD_DEFINITION)
        # Один ЧТЗ — одна строка выдачи, и в срезе ЧТЗ, и в общем поиске: пользователь
        # спрашивает «в каком ЧТЗ это описано», а не «какой фрагмент». Иначе 3 чанка ШЛГ01
        # (1413/1411/1408) и 4 чанка ФДС05 вытесняли МВА06 из top-k целиком.
        # Исключение — явный фильтр по ЧТЗ/документу: там цель прочитать всё в одном ЧТЗ.
        dedupe_chtz = not (chtz or doc_id or docs)
        # при явном коде/документе берём больше фрагментов из одного источника.
        # Отбор по чату — особый случай: у чата doc_id и есть «документ», поэтому лимит
        # «4 на документ» отдавал максимум 4 фрагмента на весь чат вместо k.
        chat_scope = bool(doc_id) or source == "chat" or (
            isinstance(source, (list, tuple, set)) and set(source) == {"chat"})
        if chat_scope:
            per_doc = max(k, 8)
        else:
            per_doc = 6 if (codes or doc_id or chtz or docs) else 4
        params = {"source": source, "chtz": chtz, "bp": bp, "ft": ft, "fr": fr,
                  "origin": origin, "author": author, "doc_id": doc_id,
                  "author_role": author_role,
                  "lemma_like": lemma_like, "folder": folder, "project": project,
                  "threshold": thr, "per_doc_limit": per_doc,
                  "date_from": date_from, "date_to": date_to,
                  "dedupe_chtz": dedupe_chtz, "space": space, "section": section,
                  "under": under, "docs": docs,
                  "q_lemma_raw": q_lemma_raw, "q_original": q_original,
                  "has_attachments": has_attachments, "deep": deep,
                  "definition_term": definition_term}
        if codes:
            # кодовой части — 40 % слотов: расширение до 70 % поднимало в топ реестры ФР
            # («Реестр ФР: СКЛ05 …»), потому что код у них в заголовке повторяется чаще
            k_code = max(2, int(k * 0.4))
            hits = _hybrid_once(con, query, k_code, codes=codes, **params)
            extra = _hybrid_once(con, query, k, codes=None,
                                 **{**params, "threshold": threshold})
            seen = {h["id"] for h in hits}
            # при дедупе по ЧТЗ второй проход не должен вернуть ещё один фрагмент того же
            # ЧТЗ: он уже представлен в выдаче первым проходом
            chtz_taken = {str(h.get("chtz") or "").upper() for h in hits if h.get("chtz")}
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
                if dedupe_chtz and str(h.get("chtz") or "").upper() in chtz_taken:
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
        # Кросс-язык (симметричный режим): запрос переводится на каждый язык корпуса,
        # кроме своего, и все проходы сливаются по позициям. Английский вопрос получает
        # русский проход, русский — английский, поэтому структура выдачи одинакова и ни
        # один источник не отбрасывается (пропадание материалов недопустимо).
        alts = [a for a in (qp.get("alt_queries") or []) if str(a.get("query") or "").strip()]
        if not alts and qp.get("alt_query"):
            alts = [{"lang": qp.get("target_lang"), "query": qp["alt_query"]}]
        extra: list[list[dict]] = []
        extra_terms: list[str | None] = []
        for alt in alts:
            alt_query = str(alt.get("query") or "").strip()
            if not alt_query or alt_query.lower() == str(query).strip().lower():
                continue
            alt_params = dict(params)
            alt_params["q_lemma_raw"] = textutil.lemmatize(alt_query)
            alt_params["q_original"] = alt_query
            if definition_term:
                # буст определения считаем по термину своего языка: в английском проходе
                # определение стоит рядом с английским термином, а не с русским
                alt_params["definition_term"] = alt_query
            try:
                hits_alt = _hybrid_once(con, alt_query, k, codes=None, **alt_params)
            except Exception as exc:               # noqa: BLE001 — проход не критичен
                hits_alt = []
                print(f"кросс-язык: проход «{alt_query}» не удался "
                      f"({type(exc).__name__}: {exc})", file=sys.stderr, flush=True)
            if hits_alt:
                extra.append(hits_alt)
                # термин определения именно этого прохода: списки extra и extra_terms
                # обязаны идти вровень, иначе буст применится к чужому термину
                extra_terms.append(alt_query if definition_term else None)
                LAST_PLAN.setdefault("passes_detail", []).append(
                    {"lang": alt.get("lang"), "query": alt_query, "hits": len(hits_alt)})
        if extra:
            # глубина слияния — как у основного прохода (cap), а не размер страницы:
            # иначе «искать далее» у кросс-язычного запроса отдавала бы только первую
            # страницу, потому что deep-лента схлопывалась до k
            def_terms = [definition_term or None] + extra_terms
            hits = _merge_by_rank([hits] + extra, max(k, deep or k),
                                  per_doc_limit=per_doc, def_terms=def_terms,
                                  boost=float(config.definition_intent().get("boost") or 0.05))
            LAST_PLAN["merged"] = True
            LAST_PLAN["alt_hits"] = sum(len(x) for x in extra)
        if wider:
            # «шире» = ниже порог (уже в thr) + соседние фрагменты документа, прикреплённые
            # К СВОЕЙ карточке (`neighbours`), а не отдельными слотами ленты: иначе сосед с
            # cos 0.46 вытеснял из страницы попадание с cos 0.63
            near = _neighbour_hits(con, query, hits)
            for h in hits:
                items = near.get(h.get("id"))
                if items:
                    h["neighbours"] = [{"id": x["id"], "cos": x.get("cos"),
                                        "source": x.get("source"),
                                        "label": describe(x)} for x in items[:3]]
        return hits
    finally:
        con.close()


def hybrid_paged(query: str, *, limit: int = config.TOP_K, offset: int = 0,
                 wider: bool = False, **kw) -> dict:
    """Одна страница ленты + сведения о глубине (кнопка «искать далее»).

    Список считается один раз с фиксированной глубиной `DEEP_POOL`, страница — срез этого
    списка. Поэтому страницы стыкуются без пересечений и потерь, а порядок не зависит ни от
    `limit`, ни от номера страницы.
    """
    depth = config.DEEP_POOL
    hits = hybrid(query, k=limit, deep=depth, wider=wider, **kw)
    page, info = _page_slice(hits, offset, limit)
    info["hits"] = page
    return info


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
        # вложения — только документы: картинки подписи (`image001.png`, GUID-аватар)
        # в подписи не показываем, иначе «вложений 1: {B9C3904B…}.png» у половины писем
        atts = attachment_names(ch)
        if atts:
            shown = ", ".join(a[:40] for a in atts[:2]) + (f" и ещё {len(atts) - 2}" if len(atts) > 2 else "")
            parts.append(f"📎 вложений {len(atts)}: {shown}")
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
