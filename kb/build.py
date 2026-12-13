"""Сборка локального индекса из существующих корпусов проекта с обогащением метаданными."""
from __future__ import annotations

import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

import numpy as np

from . import config, embed, links, lockfile, metadata, projects, store, textutil

ORIGIN = {
    "chtz": "ЧТЗ (docx, Confluence)",
    "modeling": "Отчёт о моделировании",
    "chat": "Telegram",
    "confluence": "Confluence",
    "pmi": "ПМИ (сквозной пример)",
    "master": "Мастер-файл (реестр ФР/ФТ, история)",
    "doc": "Документ",
    "xlsx": "Excel",
    "project": "Доработки проекта",
}

_DOCX_DIR = config.BASE / "ЧТЗ_docx"
_MODEL_DIR = config.BASE / "modeling_reports"
_ATT_DATE_RE = re.compile(r"modificationDate=(\d{13})")
_NAME_DATE_RE = re.compile(r"(?<!\d)(\d{4})[-_.](\d{2})[-_.](\d{2})(?!\d)")


def _confluence_doc_dates() -> dict[str, str]:
    """Дата документа = дата версии вложения в Confluence: {норм.имя: ГГГГ-ММ-ДД}.

    modificationDate в ссылке вложения — это и есть дата исходного документа (когда он
    последний раз обновлён в Confluence), а не дата скачивания файла на диск.
    Читаются все выгрузки пространств из <data>/raw/confluence.
    """
    out: dict[str, str] = {}
    conf_dir = config.RAW_DIR / "confluence"
    if not conf_dir.exists():
        return out
    for path in sorted(conf_dir.glob("*.jsonl")):
        with path.open(encoding="utf-8") as fh:
            for line in fh:
                try:
                    page = json.loads(line)
                except ValueError:
                    continue
                for att in page.get("attachments") or []:
                    match = _ATT_DATE_RE.search(str(att.get("url") or ""))
                    name = links.norm_name(str(att.get("title") or ""))
                    if match and name and name not in out:
                        out[name] = datetime.fromtimestamp(
                            int(match.group(1)) / 1000).strftime("%Y-%m-%d")
    return out


def _file_date(path: Path) -> str | None:
    """Запасная дата — mtime файла, когда даты версии в Confluence нет."""
    try:
        return datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d")
    except OSError:
        return None


def _ru_date(value) -> str:
    """ISO «2026-11-06» → «06.11.2026» — человекочитаемая дата в заголовке чанка."""
    s = str(value or "")[:10]
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", s)
    return f"{m.group(3)}.{m.group(2)}.{m.group(1)}" if m else s


def _name_date(name: str) -> str | None:
    """Дата, зашитая в имя документа: `2024_07_18_Отчет_об_обследовании` → 2024-07-18."""
    match = _NAME_DATE_RE.search(name or "")
    if not match:
        return None
    year, month, day = match.groups()
    try:
        return datetime(int(year), int(month), int(day)).strftime("%Y-%m-%d")
    except ValueError:
        return None


def _load(path):
    """Заготовки чанков документов (scripts/<файл>): нет файла — пустой корпус."""
    full = config.SCRIPTS / path
    if not full.exists():
        return []
    with open(full, encoding="utf-8") as f:
        return json.load(f)


def _enrich(source: str, meta: dict, text: str) -> dict:
    codes = set(metadata.codes_in_text(text))
    declared = meta.get("fr") or []
    if isinstance(declared, str):
        declared = [declared]
    codes.update(c.strip().upper() for c in declared if c)
    if meta.get("chtz"):
        codes.add(str(meta["chtz"]).upper())

    if source in ("modeling", "pmi"):
        # в моделировании и ПМИ код классифицируется по МЕСТУ в тексте (колонка «Код
        # шага» / «Код ФР» / пометка «ФТ»), а не по справочнику: ПРД01.07 обрезался до
        # ПРД01, который есть в реестре ФТ, и код процесса уходил в ft_codes. В ПМИ тот
        # же эффект: «СКЛ01.05» (шаг процесса) размечивался как ФР.
        fr_codes, ft_codes, bp_full = metadata.classify_in_text(text)
        # готовые списки из ингеста не терять: у ПМИ коды ФР приходят из колонки «ЧТЗ»
        # таблицы (ЗКП08, ПРД173.1 и т. п.) и в тексте чанка могут не встречаться вовсе
        for key, bucket in (("fr_codes", fr_codes), ("ft_codes", ft_codes)):
            raw = meta.get(key) or ""
            if isinstance(raw, str) and raw.strip():
                bucket.extend(c.strip().upper() for c in raw.split(",") if c.strip())
                bucket[:] = sorted(set(bucket))
    else:
        fr_codes, ft_codes = metadata.classify(sorted(codes))
        bp_full = []
    bp_list = metadata.bp_all(text, fr_codes or bp_full)
    if bp_full and not bp_list:
        bp_list = sorted({c.split(".")[0] for c in bp_full})
    r = metadata.refs()["bp"]
    return {
        "chtz": (meta.get("chtz") or "").upper() or None,
        "fr_codes": ",".join(fr_codes),
        "ft_codes": ",".join(ft_codes),
        # основной код — самый частый в чанке; полный список — в bp_codes (чанк часто
        # описывает стык процессов, и терять второй код нельзя)
        "bp_code": bp_list[0] if bp_list else None,
        "bp_codes": ",".join(bp_list) or None,
        "bp_name": "; ".join(dict.fromkeys(r[c] for c in bp_list if r.get(c))) or None,
        "codes": ",".join(metadata.codes_norm(text)) or None,
        "fr_title": metadata.fr_title(fr_codes) or None,
    }


PART_LIMIT = 1500       # символов в одной части длинного письма/сообщения
PART_HARD = 2000        # до этой длины текст не режем: короткое письмо полезнее целиком


def _split_long(text: str, limit: int = PART_LIMIT, hard: int = PART_HARD) -> list[str]:
    """Порезать длинный текст по абзацам — как разделы ЧТЗ в docx_struct.

    Зачем: чанк-письмо на 5794 символа даёт один усреднённый вектор по всему письму,
    и эмбеддер плохо отвечает на вопрос про конкретный абзац внутри него. Часть на
    1000-1500 символов про один вопрос индексируется точнее, а вместе части дают тот же
    текст (клавиша [К] и /c N* показывают раздел целиком).
    """
    text = (text or "").strip()
    if len(text) <= hard:
        return [text]
    parts: list[str] = []
    cur = ""
    for para in re.split(r"\n\s*\n", text):
        para = para.strip()
        if not para:
            continue
        if cur and len(cur) + len(para) + 2 > limit:
            parts.append(cur)
            cur = para
        else:
            cur = f"{cur}\n\n{para}" if cur else para
    if cur:
        parts.append(cur)

    out: list[str] = []
    for p in parts:
        while len(p) > hard:                 # абзац сам длиннее лимита — режем по предложению
            cut = p.rfind(". ", 0, limit)
            cut = cut + 1 if cut > limit // 2 else limit
            out.append(p[:cut].strip())
            p = p[cut:].strip()
        if p:
            out.append(p)
    out = [p for p in out if p]

    # огрызок в 100-200 символов отдельным чанком бесполезен: приклеиваем к соседу
    merged: list[str] = []
    for p in out:
        if merged and len(p) < 400:
            merged[-1] = f"{merged[-1]}\n\n{p}"
        elif merged and len(merged[-1]) < 400:
            merged[-1] = f"{merged[-1]}\n\n{p}"
        else:
            merged.append(p)
    return merged


PART_LABELS = {"email": "Письмо", "chat": "Сообщение", "meeting": "Запись встречи"}


def _split_by_lines(text: str, limit: int = 1500) -> list[str]:
    """Одно длинное сообщение: резать по строкам, а не по символам.

    Сообщение на 8000 знаков (вставленный JSON, длинный лог) нельзя разрывать
    посреди строки: кусок `"scription": …` невозможно ни прочитать, ни
    процитировать, а в эмбеддинг он попадает как мусор. Режем по переводу
    строки; строка, которая сама длиннее лимита, режется по границе слова.
    """
    out: list[str] = []
    cur = ""
    for line in text.splitlines():
        if len(line) > limit:
            if cur:
                out.append(cur)
                cur = ""
            while len(line) > limit:
                cut = line.rfind(" ", 0, limit)
                cut = cut + 1 if cut > limit // 2 else limit
                out.append(line[:cut].strip())
                line = line[cut:].strip()
            if line:
                cur = line
            continue
        if cur and len(cur) + len(line) + 1 > limit:
            out.append(cur)
            cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    if cur:
        out.append(cur)
    return [p for p in out if p]


def _split_messages(text: str, limit: int = 1500, hard: int = 1500) -> list[str]:
    """Резать чат по границам сообщений (строки «[дд.мм чч:мм Имя] ...»).

    Раньше чат резался тем же кодом, что и документы: по абзацам, а при
    отсутствии абзацев — по символам. В эпизоде абзацев нет (каждая реплика —
    отдельная строка), поэтому разрез приходился на середину строки:
    «[21.11 14:05 Иван] текст…[21.11 14:07», — сообщение теряло автора и хвост.
    Такая часть ещё и попадала в эмбеддинг как обрубок, без метки автора.
    """
    text = (text or "").strip()
    if len(text) <= hard:
        return [text]
    # каждая реплика начинается с метки; склеенный текст уже содержит их
    parts = re.split(r"(?m)^(?=\[\d{2}\.\d{2}\s\d{2}:\d{2}\s)", text)
    parts = [p.strip() for p in parts if p and p.strip()]
    if len(parts) <= 1:                       # метки не распознаны — старый путь
        return _split_long(text, limit=limit, hard=hard)
    out: list[str] = []
    cur = ""
    for p in parts:
        if len(p) > hard:                     # одна реплика длиннее лимита
            if cur:
                out.append(cur)
                cur = ""
            out.extend(_split_by_lines(p, limit=limit))
            continue
        if cur and len(cur) + len(p) + 1 > limit:
            out.append(cur)
            cur = p
        else:
            cur = f"{cur}\n{p}" if cur else p
    if cur:
        out.append(cur)
    return [p for p in out if p]



def _mail_context(e: dict) -> str:
    """Шапка письма для индексируемого текста: от кого, когда, тема.

    Без неё в эмбеддинг и в FTS попадало только тело письма, и запрос «письмо Семёнова
    про отгрузку» не находил ничего: имя отправителя жило лишь в метаданных, которые
    поиск не читает.
    """
    parts = []
    name = str(e.get("sender_name") or "").strip()
    addr = str(e.get("sender") or e.get("author") or "").strip()
    if name and addr:
        parts.append(f"от: {name} <{addr}>")
    elif name or addr:
        parts.append(f"от: {name or addr}")
    when = str(e.get("date_from") or "")[:16].replace("T", " ")
    if when:
        parts.append(when)
    to = [str(x) for x in (e.get("to") or []) if x]
    if to:
        shown = ", ".join(to[:3]) + (f" и ещё {len(to) - 3}" if len(to) > 3 else "")
        parts.append(f"кому: {shown}")
    subject = str(e.get("subject") or e.get("doc_title") or "").strip()
    if subject:
        parts.append(f"тема: {subject}")
    return " · ".join(parts)


def _is_junk_text(text: str) -> bool:
    """Чанк без единой буквы и цифры: обрезки таблиц из одних «|» и «---».

    Нарезка xlsx-отчётов моделирования идёт по строкам, и пустые ячейки дают чанки вида
    «| | | | | |» на 179 символов. В поиске они бесполезны (эмбеддер получает шум),
    но занимают место в базе и в пулах кандидатов.
    """
    body = re.sub(r"^\[[^\]]*\]\s*", "", text or "").strip()
    if len(body) < 10:              # «+», «👍», «ок» — не фрагмент, а реакции
        return True
    return not re.search(r"[0-9A-Za-zА-Яа-яЁё]", body)


def _expand_parts(eps: list[dict]) -> list[dict]:
    """Развернуть длинные эпизоды в части с префиксом «[Письмо · часть N из M]»."""
    out: list[dict] = []
    for e in eps:
        src = e.get("source") or "chat"
        raw = e.get("text") or ""
        if src == "chat":
            # чат режем по репликам, а не по абзацам: иначе разрез приходится
            # на середину строки и сообщение теряет автора
            pieces = _split_messages(raw)
        elif src in PART_LABELS:
            pieces = _split_long(raw)
        else:
            pieces = [raw]
        if src == "email":
            # шапка письма — в тексте, а не только в метаданных: тогда отправитель, дата
            # и тема попадают в эмбеддинг и в полнотекстовый индекс
            header = _mail_context(e)
            label = f"Письмо · {header}" if header else "Письмо"
        else:
            label = PART_LABELS.get(src, src)
        if src == "chat":
            # База нумерации — номер эпизода + 1: одночастный эпизод №1 (chunk_no=1000)
            # больше не совпадает с первой частью эпизода №0 (1000+1=1001). Без сдвига
            # ключ (source, doc_id, chunk_no) склеивал разные эпизоды — 14 таких пар
            # оставалось после первой чистой сборки.
            base = (int(e.get("chunk_no") or 0) + 1) * 1000
        else:
            base = 0
        if len(pieces) <= 1:
            if src == "chat":
                part = dict(e)
                part["chunk_no"] = base
                out.append(part)
                continue
            if src == "email":
                part = dict(e)
                part["text"] = f"[{label}]\n{e.get('text') or ''}"
                out.append(part)
            else:
                out.append(e)
            continue
        for idx, piece in enumerate(pieces, 1):
            part = dict(e)
            part["text"] = f"[{label} · часть {idx} из {len(pieces)}]\n{piece}"
            if src == "chat":
                # chunk_no у чата обязан быть уникален в документе: doc_id здесь — название
                # чата, а номер части 1…N повторялся у каждого эпизода, и дедупликация
                # `(source, doc_id, chunk_no)` склеивала разные эпизоды (замер: 106 групп
                # совпадений, 6272 лишних строк), а повторный ингест не мог ни заменить
                # старую версию, ни честно пропустить уже вставленное.
                part["chunk_no"] = base + idx
            else:
                part["chunk_no"] = idx          # части одного письма — разные chunk_no
            part["part_no"] = idx
            part["part_total"] = len(pieces)
            out.append(part)
    return out


def _mail_id_map(con) -> dict[str, int]:
    """Актуальные id первых частей писем: message-id → chunks.id.

    Резюме цепочек хранят ссылки `[id N]`, вписанные генератором в момент генерации.
    Полная пересборка перенумеровывает chunks (DROP + автоинкремент в порядке
    источников), поэтому номера в тексте устаревают и указывают на чужие письма.
    `msgs_ref` в threads.json помнит message-id каждого письма — по нему номер
    восстанавливается здесь, на сборке, без перегенерации резюме.
    """
    return {str(r[0]): int(r[1]) for r in con.execute(
        "select doc_id, min(id) from chunks where source='email' group by doc_id")}


def _remap_msg_ids(txt: str, refs: list[dict] | None, id_map: dict[str, int]) -> str:
    """Заменить `[id N]` в тексте резюме на актуальный id письма (через msgs_ref).

    Ссылка, которой нет в `msgs_ref`, ведёт в чужое письмо (модель иногда проставляет
    id из пересланных писем с другими цепочками) — такую вырезаем: нажатие на неё
    открывало посторонний фрагмент, что хуже отсутствия ссылки.
    """
    if not refs or "[id " not in txt:
        return txt
    old_to_new: dict[int, int] = {}
    for r in refs:
        old, mid = r.get("id"), str(r.get("mid") or "")
        new = id_map.get(mid)
        if isinstance(old, int) and new:
            old_to_new[old] = new
    if not old_to_new:
        return txt
    out: list[str] = []
    last = 0
    for m in re.finditer(r"\[id (\d+)\]", txt):
        old = int(m.group(1))
        out.append(txt[last:m.start()])
        new = old_to_new.get(old)
        if new is None:                       # письмо не из этой цепочки — ссылку убираем
            out[-1] = out[-1].rstrip(" ")
        else:
            out.append(f"[id {new}]")
        last = m.end()
    out.append(txt[last:])
    return "".join(out)


def _embed(texts: list[str]) -> "np.ndarray":
    """Эмбеддинги через общий кэш.

    Один путь для всех источников (ЧТЗ, моделирование, эпизоды, резюме цепочек): вектор
    считается по тому же тексту, что попадает в чанк, и живёт в общем `emb_cache`.
    """
    return embed.embed_texts_cached(texts)


def build(verbose: bool = True, atomic: bool = True) -> dict:
    """Полная пересборка индекса под замком: вторая сборка одновременно невозможна.

    Движок эмбеддингов — `embed.build_backend()` (по умолчанию api): сборка
    считает тысячи векторов, локальная ONNX на CPU делает это в ~100 раз
    медленнее. Явный `KB_EMBED` в окружении сильнее этого дефолта.

    `atomic=True` — сборка идёт в `kb.build.sqlite` / `vectors.build.npy`, живой индекс
    не трогается; подмена происходит только после проверки (`store.verify_build`).
    Если сборку убьют посреди (таймаут, Ctrl-C, падение), рабочий корпус остаётся целым.
    """
    with lockfile.index_lock("build"):
        with embed.use_backend(embed.build_backend()):
            if not atomic:
                return _build_locked(verbose)
            live_db, live_vec = config.DB_PATH, config.VEC_PATH
            new_db = live_db.with_name(live_db.stem + ".build.sqlite")
            new_vec = live_vec.with_name(live_vec.stem + ".build.npy")
            for p in (new_db, Path(str(new_db) + "-wal"),
                      Path(str(new_db) + "-shm"), new_vec):
                try:
                    p.unlink()
                except OSError:
                    pass
            result: dict = {}
            try:
                # схема в собираемой базе + перенос того, что НЕ выводится из корпуса:
                # кэш векторов (иначе сборка считала бы все векторы заново — замер:
                # 33 920 вместо ~2 тыс. новых), ссылки doc_links, исключения, метки, журналы.
                # Без переноса эти таблицы остаются пустыми в собранной базе — так после
                # сборки пропадали ссылки на первоисточники у всех фрагментов.
                with store.staging_paths(new_db, new_vec):
                    _warm = store.connect()
                    try:
                        carried = {t: store.copy_table(live_db, new_db, t)
                                   for t in store.CARRY_TABLES}
                    finally:
                        _warm.close()
                    if verbose:
                        moved = ", ".join(f"{t} {n}" for t, n in carried.items() if n)
                        if moved:
                            print(f"  перенесено из живой базы: {moved}")
                    result = _build_locked(verbose)
                ok, detail = store.verify_build(new_db, new_vec)
                if not ok:
                    result = {**(result or {}), "ok": False, "error": detail}
                    if verbose:
                        print(f"  сборка не прошла проверку: {detail} — живой индекс не тронут")
                    return result
                swapped, msg = store.promote_index(live_db, live_vec, new_db, new_vec)
                result = {**(result or {}), "verified": detail, "swapped": swapped,
                          "swap": msg}
                if verbose:
                    print(f"  проверка: {detail}; {msg}")
                return result
            except BaseException:
                # сборка упала — живой индекс цел, временные файлы остаются для разбора
                raise


def _build_locked(verbose: bool = True) -> dict:
    t0 = time.time()
    # единый построитель meta_json: ингест (add_source) и полная сборка обязаны
    # писать одинаковый набор полей, иначе вложения, участники и ссылки
    # появляются при докачке и исчезают после пересборки
    from . import add_source as _as
    embed.reset_stats()
    con = store.connect()
    store.reset(con)
    r = metadata.refs()
    if verbose:
        print(f"  эмбеддинги: движок {embed.backend()} "
              f"(обычная работа — {config.EMBED_BACKEND})")
        print(f"  справочники: ФР {r['fr_count']}, ФТ {r['ft_count']}, процессов {len(r['bp'])}")

    jobs = [
        ("chtz", "chtz_chunks.json"),
        ("modeling", "modeling_chunks.json"),
    ]

    all_vectors, total_rows = [], 0
    keep_keys: set[str] = set()      # ключи всех текстов сборки — для GC кэша
    doc_dates = _confluence_doc_dates()   # дата документа ЧТЗ из версии вложения Confluence
    for source, chunks_file in jobs:
        if not (config.SCRIPTS / chunks_file).exists():
            if verbose:
                print(f"  {source}: заготовок нет ({chunks_file}) — пропускаю")
            continue
        chunks = _load(chunks_file)

        rows = []
        texts = []
        skipped_junk = 0
        for i, ch in enumerate(chunks):
            meta = ch["meta"]
            text = textutil.normalize(ch["text"])
            if _is_junk_text(text):     # «| | | |» — обрезок таблицы, вектора не нужны
                skipped_junk += 1
                continue
            if source == "chtz":
                doc_id = meta.get("file", "")
                doc_title = meta.get("topic", "")
                # дата документа: версия вложения в Confluence, иначе mtime docx, иначе имя файла
                doc_date = (doc_dates.get(links.norm_name(doc_id))
                            or _file_date(_DOCX_DIR / doc_id) or _name_date(doc_id))
            else:
                doc_id = meta.get("doc", "")
                doc_title = meta.get("doc", "")
                # отчёты моделирования лежат локально (pdf/docx); если файла нет — дата из имени
                doc_date = (_file_date(_MODEL_DIR / f"{doc_id}.pdf")
                            or _file_date(_MODEL_DIR / f"{doc_id}.docx") or _name_date(doc_id))

            enriched = _enrich(source, meta, text)
            # text передаём обязательно: правило use_fr_refs («узнавать проект по кодам ФР
            # из справочника») работает только по телу фрагмента. Без него метка ставилась
            # лишь по имени файла/теме, и документы без «метка проекта» в названии уходили в «не определено».
            project = projects.project_for(
                {**meta, "source": source, "doc_id": doc_id, "doc_title": doc_title,
                 "text": text}, source)
            rows.append({
                "source": source,
                "doc_id": doc_id,
                "doc_title": doc_title,
                "page": meta.get("page"),
                "chunk_no": meta.get("chunk", 0),
                "chars": len(text),
                "text": text,
                "text_lemma": textutil.lemmatize(text),
                "author": None,
                "origin": ORIGIN.get(source, source),
                "search_lc": " ".join(filter(None, [
                    doc_title, enriched["bp_code"], enriched["bp_codes"],
                    enriched["bp_name"], ORIGIN.get(source, source), doc_id])).lower(),
                "meta_json": _as.meta_of(
                    meta, project,
                    raw={**meta, **({"date_from": doc_date} if doc_date else {})}),
                **enriched,
            })
            texts.append(text)

        if rows:
            # единый путь: вектор по тексту чанка, кэш общий для всех источников
            # (раньше ЧТЗ и моделирование тянули готовые *_vectors.npy, которые
            # приходилось пересчитывать отдельными скриптами при любой правке нарезки)
            vecs = _embed(texts)
            keep_keys.update(embed._key(r["text"]) for r in rows)
            store.insert_chunks(con, rows)
            all_vectors.append(np.asarray(vecs, dtype=np.float32))
        total_rows += len(rows)
        if verbose:
            with_fr = sum(1 for x in rows if x["fr_codes"])
            with_bp = sum(1 for x in rows if x["bp_code"])
            print(f"  {source}: {len(rows)} чанков, с кодом ФР {with_fr}, с процессом {with_bp}"
                  + (f", отброшено мусорных {skipped_junk}" if skipped_junk else ""))

    matrix = (np.vstack(all_vectors) if all_vectors
              else np.zeros((0, config.EMBED_DIM), dtype=np.float32))

    # чат-эпизоды: episodes_all.json (из ингеста) либо chat_episodes.json (тест)
    chat_path = config.KB_DIR / "episodes_all.json"
    if not chat_path.exists():
        chat_path = config.KB_DIR / "chat_episodes.json"
    chat_rows = 0
    if chat_path.exists():
        eps = json.loads(chat_path.read_text(encoding="utf-8"))
        if eps:
            # длинные письма и сообщения — на части, как разделы ЧТЗ: один усреднённый
            # вектор по всему письму на 5-6 тыс. символов ищет заметно хуже
            eps = _expand_parts(eps)
            vecs = _embed([e["text"] for e in eps])
            rows = []
            vecs_kept = []
            skipped_junk = 0
            for e, vec in zip(eps, vecs):
                if _is_junk_text(e.get("text") or ""):   # реакции, эмодзи, обрывки
                    skipped_junk += 1
                    continue
                src = e.get("source") or "chat"
                # у писем разметки кодов нет из ингеста: достаём её из темы и тела.
                # код с точкой (ААБ04.1, ПРД173.1) — самостоятельный код, поэтому остаётся
                # целиком; то, что не нашлось в справочниках ФР/ФТ, считаем кодом ЧТЗ.
                fr_c, ft_c, chtz_c = (e.get("fr_codes") or "", e.get("ft_codes") or "", e.get("chtz"))
                if src == "email" and not (fr_c or ft_c or chtz_c):
                    blob = " ".join(filter(None, [e.get("subject") or "", e.get("doc_title") or "",
                                                  e.get("text") or ""]))[:4000]
                    codes = metadata.codes_in_text(blob)
                    if codes:
                        fr_list, ft_list = metadata.classify(codes)
                        fr_c, ft_c = ",".join(fr_list), ",".join(ft_list)
                        rest = [c for c in codes if c not in fr_list and c not in ft_list]
                        chtz_c = rest[0] if rest else chtz_c
                origin = e.get("origin") or ORIGIN.get(src, src)
                chunk_no = e.get("chunk_no")
                if chunk_no is None:
                    try:
                        chunk_no = int(e.get("from_msg") or 0)
                    except (TypeError, ValueError):
                        chunk_no = 0
                enr = _enrich("pmi", e, e.get("text") or "") if src == "pmi" else {}
                rows.append({
                    "source": src, "doc_id": e["doc_id"], "doc_title": e["doc_title"],
                    "page": None, "chunk_no": chunk_no, "chars": len(e["text"]),
                    "text": e["text"], "text_lemma": textutil.lemmatize(e["text"]),
                    "chtz": enr.get("chtz") or chtz_c, "bp_code": enr.get("bp_code") or e.get("bp_code"),
                    "bp_codes": enr.get("bp_codes") or e.get("bp_codes"),
                    "bp_name": enr.get("bp_name") or e.get("bp_name"),
                    "codes": enr.get("codes") or e.get("codes"),
                    "ft_codes": enr.get("ft_codes") or ft_c, "fr_codes": enr.get("fr_codes") or fr_c,
                    "fr_title": enr.get("fr_title") or e.get("fr_title"), "author": e.get("author"),
                    "origin": origin,
                    "search_lc": " ".join(filter(None, [
                        e.get("doc_title") or "", e.get("author") or "", origin,
                        e.get("bp_codes") or ""])).lower(),
                    "meta_json": _as.meta_of(
                        e, e.get("project") or projects.project_for(e, src),
                        # дата из имени файла — если у эпизода её нет
                        date_from=(e.get("date_from")
                                   or _name_date(e.get("doc_title") or e.get("file")
                                                 or e.get("doc_id") or "")),
                        date_to=e.get("date_to"),
                        url=e.get("url") or e.get("record_url"),
                        has_task=e.get("has_task"), acks=e.get("acks"),
                        images=e.get("images"), messages=e.get("messages"),
                        part_no=e.get("part_no"), part_total=e.get("part_total")),
                })
                vecs_kept.append(vec)
            keep_keys.update(embed._key(r["text"]) for r in rows)
            store.insert_chunks(con, rows)
            matrix = np.vstack([matrix, np.vstack(vecs_kept).astype(np.float32)])
            chat_rows = len(rows)
            total_rows += chat_rows
            if verbose:
                print(f"  chat: {chat_rows} эпизодов из {chat_path.name}"
                      + (f", отброшено мусорных {skipped_junk}" if skipped_junk else ""))

    # 6. резюме цепочек писем: отдельный слой для поиска по смыслу переписки целиком.
    # Письма одной темы разбросаны по времени и участникам; искать «когда договаривались
    # про перенос демонстрации» удобнее по резюме обсуждения, а не по одной реплике.
    threads_path = config.KB_DIR / "threads.json"
    thread_rows = 0
    if threads_path.exists():
        try:
            threads = json.loads(threads_path.read_text(encoding="utf-8"))
        except Exception as e:
            threads = []
            if verbose:
                print(f"  цепочки: файл не прочитан ({type(e).__name__}: {e}) — пропускаю")
        # id писем этой сборки: блок писем вставлен выше, значит номера уже известны.
        # Подставляем их в текст резюме — иначе `[id N]` из threads.json указывает
        # на письма прошлой сборки (после пересборки номера смещаются).
        id_map = _mail_id_map(con)
        # (thread, text, kind, section, chunk_no): родитель — всё резюме, дети — разделы
        pairs: list[tuple[dict, str, str, str | None, int]] = []
        for t in threads:
            summary = str(t.get("summary") or "").strip()
            if not summary:
                continue
            refs = t.get("msgs_ref")
            summary = _remap_msg_ids(summary, refs, id_map)
            people = ", ".join((t.get("participants") or [])[:6])
            # Первым в заголовке — дата ПОСЛЕДНЕГО письма цепочки: по ней сразу видно,
            # насколько цепочка свежая, не вычитывая диапазон «начало — конец».
            last = _ru_date(t.get("date_to") or t.get("date_from"))
            head = ((f"[{last} · " if last else "[") +
                    f"Цепочка писем · {t.get('msgs')} писем · "
                    f"{t.get('date_from')} — {t.get('date_to')}"
                    + (f" · участники: {people}" if people else "") + "]")
            pairs.append((t, f"{head}\n{summary}", "summary", None, 0))
            for part in (t.get("parts") or []):
                body = _remap_msg_ids(str(part.get("text") or "").strip(), refs, id_map)
                if not body:
                    continue
                # разросшуюся хронологию делим по пунктам: сама по себе она «длинный текст»
                pieces = _split_long(body, limit=1200, hard=1800)
                if not pieces:
                    pieces = [body]
                total = len(pieces)
                title = str(part.get("title") or part.get("key") or "")
                for idx, piece in enumerate(pieces, 1):
                    suffix = f" · часть {idx} из {total}" if total > 1 else ""
                    text = f"{head[:-1]} · {title}{suffix}]\n{piece}"
                    pairs.append((t, text, "section", part.get("key"),
                                  100 + int(part.get("num") or 0)))
        if pairs:
            tvecs = _embed([p[1] for p in pairs])
            rows = []
            tvecs_kept = []
            for (t, txt, kind, section, cno), vec in zip(pairs, tvecs):
                if _is_junk_text(txt):
                    continue
                rows.append({
                    "source": "email_thread",
                    "doc_id": str(t.get("conversation_id") or ""),
                    "doc_title": str(t.get("subject") or "Цепочка писем")[:200],
                    "page": None, "chunk_no": cno, "chars": len(txt),
                    "text": txt, "text_lemma": textutil.lemmatize(txt),
                    "chtz": None, "bp_code": None, "bp_codes": None, "bp_name": None,
                    "codes": None,
                    "ft_codes": "", "fr_codes": "", "fr_title": None,
                    "author": None,
                    "origin": ("Почта (цепочка, резюме)" if kind == "summary"
                               else "Почта (цепочка, раздел резюме)"),
                    "search_lc": " ".join(filter(None, [
                        str(t.get("subject") or ""), "почта цепочка резюме",
                        str(section or ""), str(t.get("conversation_id") or "")])).lower(),
                    "meta_json": _as.meta_of(
                        t, t.get("project"), kind=kind, section=section,
                        parent_id=t.get("conversation_id"), msgs=t.get("msgs"),
                        date_from=t.get("date_from"), date_to=t.get("date_to"),
                        url=t.get("url"), fingerprint=t.get("fingerprint")),
                })
                tvecs_kept.append(vec)
            if rows:
                keep_keys.update(embed._key(r["text"]) for r in rows)
                store.insert_chunks(con, rows)
                matrix = np.vstack([matrix, np.vstack(tvecs_kept).astype(np.float32)])
                thread_rows = len(rows)
                total_rows += thread_rows
                if verbose:
                    parents = sum(1 for p in pairs if p[2] == "summary")
                    print(f"  цепочки: {thread_rows} чанков из {threads_path.name} "
                          f"({parents} резюме + {thread_rows - parents} разделов)")

    if matrix.shape[0] == 0:
        raise SystemExit(
            "в индексе нет ни одного фрагмента: сначала соберите данные — "
            "python -m kb.ingest_confluence / ingest_mail / ingest_telegram / ingest_docs, "
            "затем python -m kb.make_episodes")
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    store.save_vectors(matrix / norms)
    store.rebuild_fts(con)
    # нормализованные коды: без этой таблицы фильтр по коду снова станет LIKE-сканом
    codes_rows = store.rebuild_codes(con)
    if verbose:
        print(f"  коды: {codes_rows} записей в chunk_codes")

    elapsed = round(time.time() - t0, 1)
    # сборка мусора в кэше: ключ — md5 текста, поэтому мёртвые векторы (старые версии текстов,
    # перегенерированные резюме, выпавшие письма) копятся вечно, а текста в кэше нет.
    # keep_keys — все тексты этой сборки; остальное живёт ещё KB_EMBED_GC_DAYS дней.
    # Защита: неполная сборка (снимок с лимитами) даёт маленький keep и снесла бы живой кэш —
    # поэтому GC работает только когда ключи покрывают индекс.
    if len(keep_keys) >= max(1, int(total_rows * 0.98)):
        gc = store.gc_embeddings(con, keep_keys,
                                 days=int(os.environ.get("KB_EMBED_GC_DAYS", "30")))
    else:
        gc = {"skipped": "неполная сборка",
              "keys": len(keep_keys), "chunks": total_rows}
    if verbose:
        if gc.get("skipped"):
            print(f"  кэш: {len(keep_keys)} ключей на {total_rows} чанков — GC пропущен "
                  f"({gc['skipped']})")
        else:
            print(f"  кэш: {len(keep_keys)} ключей этой сборки · GC: удалено {gc.get('deleted', 0)}, "
                  f"оставлено в кэше {gc.get('left', '?')}"
                  + (f" (ошибка: {gc['error']})" if gc.get("error") else ""))
    store.set_meta(con, built_at=time.strftime("%Y-%m-%dT%H:%M:%S"), chunks=total_rows,
                   vectors=int(matrix.shape[0]), dim=int(matrix.shape[1]),
                   embed_model=config.EMBED_MODEL, build_seconds=elapsed)
    es = embed.stats()
    if verbose:
        # разбивка по движкам — главный ответ на вопрос «почему сборка шла N часов»
        computed = es["vectors_api"] + es["vectors_local"]
        print(f"  эмбеддинг: вычислено {computed}, из кэша {es['cached']} · "
              f"api {es['vectors_api']} шт. за {es['seconds_api']:.0f} с · "
              f"локально {es['vectors_local']} шт. за {es['seconds_local']:.0f} с · "
              f"фолбэки api→local {es['fallback_local']}, local→api {es['fallback_api']}")
    result = {"chunks": total_rows, "dim": int(matrix.shape[1]), "seconds": elapsed,
              "db_mb": round(config.DB_PATH.stat().st_size / 1e6, 1),
              "vectors_mb": round(config.VEC_PATH.stat().st_size / 1e6, 1),
              "cache_keys": len(keep_keys), "cache_gc": gc, "embed_stats": es}
    # ручные метки проекта переживают пересборку: build строит meta_json заново,
    # поэтому их надо наложить поверх последним шагом
    try:
        from . import overrides as _ov
        applied = _ov.apply_all(con)
        if verbose and applied:
            print(f"  ручных меток проекта применено к {applied} фрагментам")
    except Exception:                     # noqa: BLE001 — метки не должны ронять сборку
        pass
    # ручные названия документов — та же логика: сборка пишет doc_title из данных,
    # и правка в панели иначе живёт до первой пересборки
    try:
        from . import doc_titles as _dt
        renamed = _dt.apply(con)
        if verbose and renamed:
            print(f"  ручных названий документов применено к {renamed} фрагментам")
    except Exception:                     # noqa: BLE001
        pass
    con.close()
    if verbose:
        print(f"  готово за {elapsed} с: {result['chunks']} чанков, "
              f"БД {result['db_mb']} МБ, векторы {result['vectors_mb']} МБ")
    return result


if __name__ == "__main__":
    sys.exit(0 if build() else 1)
