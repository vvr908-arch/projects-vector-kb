"""CLI локальной базы знаний: build / search / ask / stats."""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

from . import ask as ask_mod
from . import build as build_mod
from . import config, project_config, search, store


def _filters(args) -> dict:
    """Явные фильтры CLI -> аргументы search.hybrid (пустые отбрасываются)."""
    raw = {"source": getattr(args, "source", None), "chtz": getattr(args, "chtz", None),
           "bp": getattr(args, "bp", None), "ft": getattr(args, "ft", None),
           "fr": getattr(args, "fr", None), "origin": getattr(args, "origin", None),
           "author": getattr(args, "author", None), "doc_id": getattr(args, "doc", None),
           "folder": getattr(args, "folder", None), "project": getattr(args, "project", None),
           "date_from": getattr(args, "since", None), "date_to": getattr(args, "until", None),
           # Confluence: пространство и раздел — уровни дерева источника
           "space": getattr(args, "space", None), "section": getattr(args, "section", None)}
    out = {key: value for key, value in raw.items() if value}
    # вложения — измерение `attach` в chunk_codes: «только с файлом» / «только без файла»
    if getattr(args, "with_attachments", False):
        out["has_attachments"] = True
    elif getattr(args, "without_attachments", False):
        out["has_attachments"] = False
    return out


def _scope(args) -> dict | None:
    """Именованный срез (`--scope чтз`) из общего реестра scopes.py."""
    from . import scopes
    name = getattr(args, "scope", None)
    if not name:
        return None
    scope, err = scopes.resolve(name)
    if scope is None:
        raise SystemExit(f"{err}. Доступные срезы: {', '.join(scopes.keys())}")
    return scope


def _search_params(args, scope: dict | None = None) -> dict:
    """Параметры hybrid: срез, поверх него — явные флаги CLI (флаг сильнее среза)."""
    from . import scopes
    params = dict(scopes.params(scope or _scope(args)))
    params.update(_filters(args))
    return params


def _codes(args) -> list[str]:
    """Коды из аргументов: нормализация через fr_card, дубликаты убираем."""
    from . import fr_card
    out: list[str] = []
    for raw in args.code:
        for code in (fr_card.codes_in(raw) or [fr_card.norm_code(raw)]):
            if code and code not in out:
                out.append(code)
    if not out:
        raise SystemExit("не распознан код требования, напр.: kb where СЕБ07")
    return out


def _fr_extras(code: str, limit: int = 0) -> dict:
    """То, что бот показывает вместе с карточкой: где лежит документ и какие объекты."""
    from . import code_objects, doc_attrs
    try:
        attrs = doc_attrs.attrs_for_code(code)
    except Exception as exc:                     # нет docx/кэша — карточка всё равно полезна
        attrs = [{"error": f"{type(exc).__name__}: {exc}"}]
    try:
        objects = code_objects.objects_for_code(code, limit=limit)
    except Exception as exc:
        objects = {"error": f"{type(exc).__name__}: {exc}"}
    return {"attrs": attrs, "objects": objects}


def _meta_text(card: dict, limit: int = 0) -> str:
    """Компактная карточка объекта конфигурации для терминала."""
    head = f"{card.get('cat_label') or 'объект'} «{card.get('name')}» · {card.get('src') or '?'}"
    if card.get("is_new"):
        head += f" · новый объект {project_config.extension_label()}"
    ntz = card.get("ntz_src") or []
    if ntz:
        head += f" · ЧТЗ {', '.join(ntz)}"
    if card.get("ntz_attrs"):
        head += (f" · реквизитов {project_config.extension_label()}: "
                 f"{card['ntz_attrs']}")
    lines = [head]
    std = [a for a in (card.get("standard") or []) if isinstance(a, dict)]
    if std:
        lines.append("стандартные: " + ", ".join(f"{a.get('name')}:{a.get('type') or '—'}" for a in std))
    attrs = card.get("attrs") or []
    if isinstance(attrs, dict):
        attrs = [{"name": k, "type": v} for k, v in attrs.items()]
    if attrs:
        shown = attrs[:limit] if limit else attrs
        lines.append(f"реквизиты ({len(attrs)}):")
        for a in shown:
            if isinstance(a, dict):
                code = f" [{a['chtz']}]" if a.get("chtz") else ""
                lines.append(f"  {a.get('name')}: {a.get('type') or '—'}{code}")
            else:
                lines.append(f"  {a}")
        if limit and len(attrs) > limit:
            lines.append(f"  … ещё {len(attrs) - limit} (--limit 0, чтобы увидеть все)")
    for key, title in (("dims", "измерения"), ("res", "ресурсы"), ("values", "значения")):
        block = card.get(key) or {}
        items = list(block.items()) if isinstance(block, dict) else list(block)
        if items:
            lines.append(f"{title}: " + ", ".join(str(i[0]) if isinstance(i, tuple) else str(i)
                                                 for i in items))
    tabular = card.get("tabular") or []
    if tabular:
        lines.append(f"ТЧ ({len(tabular)}): " + ", ".join(
            f"{t.get('name')} ({len(t.get('fields') or {})})" for t in tabular))
        lines.append("  состав ТЧ: --тч <ИмяТаблицы>")
    return "\n".join(lines)


def cmd_meta(args) -> None:
    """Состав объекта конфигурации: реквизиты с типами, измерения, ТЧ (в TUI — `/мета`)."""
    from . import config_meta
    query = " ".join(args.object).strip()
    cat, name = config_meta.split_category(query)
    limit = int(getattr(args, "limit", 0) or 0)
    tch = getattr(args, "tch", None)
    card = config_meta.card(name or query, cat)
    if not card:                                   # имя кодовое: нечёткое даёт кандидатов
        cands = config_meta.resolve(query, cat)
        if getattr(args, "json", False):
            print(json.dumps({"tool": "kb_meta", "query": query, "found": False,
                              "candidates": [{k: c.get(k) for k in ("cat", "cat_label", "name", "src")}
                                             for c in cands]}, ensure_ascii=False, indent=1))
            return
        if not cands:
            print(f"объект «{query}» не найден. Имя нужно кодовое: РеализацияТоваровУслуг, Номенклатура.")
            return
        print(f"точного совпадения нет; кандидаты по «{query}»:")
        for c in cands:
            print(f"  {c.get('cat_label')} · {c.get('name')} ({c.get('src')})")
        return
    if tch:
        rows = [t for t in (card.get("tabular") or [])
                if str(t.get("name") or "").lower() == str(tch).lower()]
        if not rows:
            names = [t.get("name") for t in (card.get("tabular") or [])]
            raise SystemExit(f"ТЧ «{tch}» нет у {card.get('name')}. Есть: {', '.join(map(str, names)) or '—'}")
        card = {**card, "tabular": rows}
    if getattr(args, "json", False):
        print(json.dumps({"tool": "kb_meta", "found": True, "card": card}, ensure_ascii=False, indent=1))
        return
    if tch:
        for row in card["tabular"]:
            print(f"ТЧ «{row.get('name')}» — {card.get('cat_label')} «{card.get('name')}»")
            for fname, ftype in (row.get("fields") or {}).items():
                print(f"  {fname}: {ftype}")
        return
    print(_meta_text(card, limit))


def cmd_req(args) -> None:
    """Где вообще встречается реквизит (часть имени) — по всем объектам (в TUI — `/req`)."""
    from . import config_meta
    query = " ".join(args.part).strip()
    cat, name = config_meta.split_category(query)
    rows = config_meta.attr_search(name or query, cat, limit=int(getattr(args, "limit", 0) or 60))
    if getattr(args, "json", False):
        print(json.dumps({"tool": "kb_req", "query": query, "count": len(rows), "objects": rows},
                         ensure_ascii=False, indent=1))
        return
    if not rows:
        print(f"реквизит по «{query}» ни в одном объекте не найден")
        return
    print(f"«{query}» встречается в {len(rows)} объект(ах):")
    for row in rows:
        found = ", ".join(row.get("found") or [])
        print(f"  {row.get('cat')} · {row.get('name')} — {found}")


def cmd_where(args) -> None:
    """Где лежит материал по коду: файл, папка, ссылка Confluence (в боте — `/where`)."""
    from . import doc_attrs
    out = []
    for code in _codes(args):
        attrs = doc_attrs.attrs_for_code(code)
        out.append({"code": code, "attrs": attrs,
                    "url": next((a.get("url") for a in attrs if a.get("url")), None)})
    if getattr(args, "json", False):
        print(json.dumps({"tool": "kb_where", "codes": out}, ensure_ascii=False, indent=1))
        return
    for rec in out:
        print(doc_attrs.format_attrs(rec["code"], rec["attrs"]))
        if rec["url"]:
            print(f"  ссылка: {rec['url']}")
        print()


def cmd_obj(args) -> None:
    """Объекты конфигурации по коду ФР/ЧТЗ (в боте — `/obj`)."""
    from . import code_objects
    limit = getattr(args, "limit", 0)
    out = [code_objects.objects_for_code(code, limit=limit) for code in _codes(args)]
    if getattr(args, "json", False):
        print(json.dumps({"tool": "kb_obj", "codes": out}, ensure_ascii=False, indent=1))
        return
    for info in out:
        print(code_objects.format_objects(info, limit=limit))
        print()


def cmd_chunk(args) -> None:
    """Полный текст фрагмента по id — id виден в выдаче `kb search --json` (в боте — `/c`)."""
    con = store.connect()
    try:
        rows = store.get_chunks(con, list(args.id))
        out = []
        for cid in args.id:
            hit = rows.get(cid)
            if not hit:
                out.append({"id": cid, "error": "фрагмент не найден"})
                continue
            text = hit.get("text") or ""
            offset = max(0, int(getattr(args, "offset", 0) or 0))
            limit = int(getattr(args, "limit", 0) or 0)
            item = _hit_payload(hit, len(out) + 1, con)
            item["text"] = text[offset:offset + limit] if limit else text[offset:]
            item["offset"] = offset
            item["total_chars"] = len(text)
            item["truncated"] = bool(offset or (limit and offset + limit < len(text)))
            out.append(item)
    finally:
        con.close()
    if getattr(args, "json", False):
        print(json.dumps({"tool": "kb_chunk", "chunks": out}, ensure_ascii=False, indent=1))
        return
    for item in out:
        if item.get("error"):
            print(f"id {item['id']}: {item['error']}")
            continue
        print("-" * 80)
        print(item["label"])
        if item.get("url"):
            print(f"ссылка: {item['url']}")
        print(f"символов {item['total_chars']}, показано с {item['offset']}\n")
        print(item["text"])


def cmd_fr(args) -> None:
    """Карточка «ФТ → ФР → ЧТЗ → обсуждения» по коду требования."""
    from . import fr_card
    cards = [fr_card.build(raw) for raw in args.code]
    full = getattr(args, "full", False) or getattr(args, "json", False)
    limit = int(getattr(args, "limit", 0) or 0)
    if full:
        cards = [{**card, **_fr_extras(card.get("code") or "", limit)}
                 for card in cards]
    if getattr(args, "json", False):
        print(json.dumps({"tool": "kb_fr", "cards": cards}, ensure_ascii=False, indent=1))
        return None
    for card in cards:
        print("-" * 80)
        print(fr_card.to_text(card))
        if getattr(args, "full", False):
            from . import code_objects, doc_attrs
            print()
            print(doc_attrs.format_attrs(card.get("code") or "", card.get("attrs") or []))
            print()
            print(code_objects.format_objects(card.get("objects") or {}, limit=limit))
    return None


def cmd_build(_args) -> None:
    from . import lockfile
    if lockfile.busy():
        # печатать «сборка…» при отказе нельзя: пользователь решит, что она идёт
        raise SystemExit(f"индекс занят: {lockfile.describe()}")
    print("Сборка индекса из существующих корпусов...")
    build_mod.build(verbose=True)
    con = store.connect()
    print(json.dumps({"покрытие": store.stats(con), "сборка": store.get_meta(con)},
                     ensure_ascii=False, indent=2))
    con.close()


def cmd_stats(args) -> None:
    con = store.connect()
    payload = {"покрытие": store.stats(con), "сборка": store.get_meta(con)}
    con.close()
    if getattr(args, "json", False):
        payload = {"tool": "kb_stats", **payload}
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def _print_hits(hits: list[dict], dt: int | None = None) -> None:
    """Фрагменты как есть: общий вывод для `search` и офлайн-фолбека `ask`."""
    if not hits:
        print("ничего не найдено")
        return
    if hits[0].get("degraded"):
        print("внимание: векторный поиск недоступен — работает только лексика (BM25)\n")
    tail = f" за {dt} мс" if dt is not None else ""
    print(f"найдено {len(hits)} фрагментов{tail}\n")
    for i, h in enumerate(hits, 1):
        print(f"[{i}] {search.describe(h)} | cos={h['cos']} rrf={h['score']}")
        print("    " + (h["text"] or "")[:220].replace("\n", " ") + "...\n")


def _hit_payload(hit: dict, n: int, con=None) -> dict:
    """Фрагмент в машинном виде: полный текст, метаданные, ссылка на первоисточник.

    `text_lemma`/`search_lc`/`meta_json` не отдаём — это служебные поля индекса,
    они только раздувают контекст читателя.
    """
    url = None
    if con is not None:
        try:
            from . import links
            url = links.url_for(con, hit)
        except Exception:
            url = None
    # имя отправителя письма лежит в meta_json (sender_name), а author у письма — адрес:
    # без этого поля по JSON нельзя понять, кто написал, и фильтр --author проверялся
    # по адресу, а не по имени
    meta: dict = {}
    try:
        meta = json.loads(hit.get("meta_json") or "{}")
    except (TypeError, ValueError):
        meta = {}
    return {
        "n": n,
        "id": hit.get("id"),
        "cos": hit.get("cos"),
        "rrf": hit.get("score"),
        "label": search.describe(hit),
        "title": hit.get("doc_title") or hit.get("doc_id"),
        "has_attachments": bool(hit.get("attachments")),
        "attachments": hit.get("attachments") or [],
        "source": hit.get("source"),
        "origin": hit.get("origin"),
        "chtz": hit.get("chtz"),
        "bp": hit.get("bp_code"),
        "ft": hit.get("ft_codes"),
        "fr": hit.get("fr_codes"),
        "fr_title": hit.get("fr_title"),
        "author": hit.get("author"),
        "sender": meta.get("sender_name") or "",
        "to": meta.get("to") or [],
        "cc": meta.get("cc") or [],
        "participants": meta.get("participants") or [],
        "sent_at": (str(meta.get("date_from") or "")[:19].replace("T", " ")) or "",
        "chunk_no": hit.get("chunk_no"),
        "page": hit.get("page"),
        "chars": hit.get("chars"),
        "url": url,
        "text": hit.get("text") or "",
    }


def _load_queries(args) -> list[str]:
    """Запросы из аргументов и/или --queries-file (UTF-8, по строке; '#' — комментарий)."""
    queries = [str(q).strip() for q in (getattr(args, "query", None) or []) if str(q).strip()]
    path = getattr(args, "queries_file", None)
    if path:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line and not line.startswith("#"):
                    queries.append(line)
    return queries


def _prewarm_embeddings(queries: list[str]) -> dict:
    """Один эмбеддинг-вызов на весь батч: векторы ложатся в кэш, поиск берёт их оттуда.

    Без прогрева каждый запрос считался отдельно: N сетевых раунд-трипов на API или
    N прогонов ONNX на CPU. Именно на батче это и было основным расходом — сам поиск
    по готовому вектору стоит доли секунды.
    """
    from . import abbrev, embed
    texts = [abbrev.expand(q) for q in queries]      # hybrid эмбеддит расширенный текст
    t0 = time.time()
    embed.embed_texts_cached(texts)                  # пишет в emb_cache (ключ — md5 текста)
    return {"ms": round((time.time() - t0) * 1000), "texts": len(texts),
            "backend": embed.status_light()["backend"]}


def cmd_search(args) -> None:
    from . import scopes
    queries = _load_queries(args)
    if not queries:
        raise SystemExit("не задан ни один запрос: передай текст или --queries-file")
    scope = _scope(args)
    params = _search_params(args, scope)
    date_note = None
    if params.get("date_from") or params.get("date_to"):
        date_note = ("период считается по дате документа/сообщения (meta_json.date_from): почта "
                     "и цепочки, чаты, Excel, ПМИ, Confluence, ЧТЗ (дата версии вложения), "
                     "моделирование (дата файла отчёта), встречи (не все). Без даты остаются "
                     "база доработок и часть встреч — они в такую выдачу не попадут.")
    prewarm = None
    if len(queries) > 1 and not getattr(args, "no_prewarm", False):
        try:
            prewarm = _prewarm_embeddings(queries)
        except Exception as exc:      # провайдер и локальная модель недоступны — идём как раньше
            print(f"прогрев эмбеддингов не удался ({type(exc).__name__}: {exc}) — считаю по одному",
                  file=sys.stderr)
    con = store.connect() if args.json else None
    if not args.json and date_note:
        print(date_note, flush=True)
    seen: dict[int, int] = {}          # id фрагмента -> номер запроса, где встретился впервые
    out: list[dict] = []
    t_all = time.time()
    try:
        for i, query in enumerate(queries, 1):
            t0 = time.time()
            hits = search.hybrid(query, k=args.k, threshold=args.threshold, **params)
            ms = round((time.time() - t0) * 1000)
            if args.json:
                rec: dict = {"n": i, "query": query, "ms": ms, "hits": []}
                if hits and hits[0].get("degraded"):
                    rec["degraded"] = True       # векторный поиск лёг, работала только лексика
                if getattr(args, "groups", False):
                    # как /find в боте: фрагменты, сведённые по источникам
                    from . import ask as ask_mod
                    rec["sources"] = [{"label": g.get("label"), "ids": g.get("ids") or [],
                                       "n": len(g.get("ids") or [])}
                                      for g in ask_mod.group_hits(hits, question=query)]
                for j, hit in enumerate(hits, 1):
                    item = _hit_payload(hit, j, con)
                    if not args.no_dedupe and hit.get("id") in seen:
                        # тот же фрагмент уже был в предыдущем запросе: текст не дублируем
                        item["text"] = None
                        item["same_as"] = seen[hit["id"]]
                    else:
                        seen.setdefault(hit["id"], i)
                    rec["hits"].append(item)
                out.append(rec)
            else:
                if len(queries) > 1:
                    print(f"\n=== [{i}/{len(queries)}] {query} ===")
                if scope is not None:
                    print(f"срез: {scopes.label(scope)}", flush=True)
                _print_hits(hits, ms)
                if not hits and scope is not None:
                    print(f"в срезе «{scopes.label(scope)}» пусто — попробуй --scope весь-корпус")
    finally:
        if con is not None:
            con.close()
    if args.json:
        from . import embed as embed_mod
        print(json.dumps({"tool": "kb_search", "ms": round((time.time() - t_all) * 1000),
                          "k": args.k, "threshold": args.threshold,
                          "scope": scopes.label(scope) if scope else None,
                          "embed": embed_mod.status_light(),
                          "prewarm": prewarm,
                          "notes": [date_note] if date_note else [],
                          "params": params, "queries": out}, ensure_ascii=False, indent=1))


def cmd_digest(args) -> None:
    from . import digest
    t0 = time.time()
    res = digest.make(args.period or "за последние 7 дней")
    print(digest.format_digest(res))
    print(f"\nвсего {round((time.time() - t0) * 1000)} мс")


def cmd_tasks(args) -> None:
    from . import tasks as tasks_mod
    if getattr(args, "refresh", False):
        # Инкремент по умолчанию: разбираем сообщения с прошлого прогона (минус запас).
        # `--full` — весь корпус (первый прогон после переезда или подозрение на пропуски),
        # `--since YYYY-MM-DD` — вручную заданная точка отсчёта.
        since = "" if getattr(args, "full", False) else (
            getattr(args, "since", "") or tasks_mod.cover_since())
        print(f"поручения: разбор {'с ' + since if since else 'по всему корпусу (--full)'}",
              flush=True)
        marks: list[tuple[str, float]] = []

        def step(name: str):
            marks.append((name, time.time()))

        step("старт")
        daily = tasks_mod.apply_daily()
        step("дейли")
        print(f"дейли: разобрано {daily['parsed']}, создано {daily['created']}, "
              f"закрыто {daily['closed']}, обновлено {daily['noted']}")
        added = tasks_mod.extract(since=since)
        step("извлечение")
        removed = tasks_mod.dedupe(since=since)
        step("дедупликация")
        cleaned = tasks_mod.sanitize()
        step("санитайз сроков")
        closed_n = tasks_mod.close_open(since=since)
        step("закрытие по правилам")
        if getattr(args, "llm", False):
            closed_n += tasks_mod.close_by_llm(limit=getattr(args, "limit", 0), since=since)
            step("закрытие через модель")
        print(f"извлечено: {added}, свёрнуто дублей: {removed}, "
              f"очищено некорректных сроков: {cleaned}, закрыто автоматически: {closed_n}")
        print(f"статусы: {tasks_mod.stats()}")
        spent = [(name, t - (marks[i - 1][1] if i else t))
                 for i, (name, t) in enumerate(marks)]
        # знак ставим только после успешного прохода, иначе следующий прогон потеряет окно
        tasks_mod.save_since()
    else:
        spent = []
    rows = tasks_mod.list_tasks(status=getattr(args, "status", "open"))
    if getattr(args, "json", False):
        print(json.dumps({"tool": "kb_tasks", "status": getattr(args, "status", "open"),
                          "count": len(rows), "tasks": rows}, ensure_ascii=False, indent=1))
        return
    print(tasks_mod.format_tasks(rows))
    # время по стадиям — последней строкой: оркестратор пишет в лог только хвост вывода,
    # и раньше эта строка терялась за списком поручений
    if spent:
        print("время по стадиям: " + ", ".join(f"{n} {d:.0f} с" for n, d in spent[1:]),
              flush=True)


def cmd_ask(args) -> None:
    t0 = time.time()
    params = _search_params(args)
    ask_params = {key: value for key, value in params.items() if key != "doc_id"}  # ask не знает doc_id
    try:
        result = ask_mod.ask(args.query, k=args.k, threshold=args.threshold,
                             model=args.model, lang=args.lang,
                             translate_quotes=args.translate_quotes, **ask_params)
    except Exception as e:      # нет сети / провайдер модели недоступен: синтез невозможен
        print(f"синтез ответа недоступен ({type(e).__name__}: {e}).")
        print("поиск локальный, он работает — показываю найденные фрагменты:\n")
        hits = search.hybrid(args.query, k=args.k, threshold=args.threshold, **params)
        _print_hits(hits)
        return
    print(ask_mod.format_answer(result))
    print(f"\nвсего {round((time.time() - t0) * 1000)} мс")


# что из фильтров CLI понимает research.run (bp/ft/origin/folder/space — только поиск)
_RESEARCH_KEYS = ("source", "chtz", "fr", "date_from", "date_to", "project",
                  "author", "has_attachments", "doc_id", "section")


def cmd_research(args) -> None:
    """Режим «исследование»: план → поиски по аспектам → ответ по разделам."""
    from . import research as research_mod
    t0 = time.time()
    params = {k: v for k, v in _search_params(args).items() if k in _RESEARCH_KEYS}
    try:
        result = research_mod.run(args.query, k=args.k, threshold=args.threshold,
                                  max_subqueries=args.max_queries,
                                  plan_only=args.plan_only, lang=args.lang,
                                  translate_quotes=args.translate_quotes,
                                  model=args.model, **params)
    except Exception as e:      # noqa: BLE001 — нет сети / режим выключен
        print(f"исследование не выполнено ({type(e).__name__}: {e}).")
        return
    if args.json:
        print(json.dumps({"question": args.query, "found": result.get("found"),
                          "plan": result.get("plan"), "coverage": result.get("coverage"),
                          "searches": result.get("searches"),
                          "aspects_ok": result.get("aspects_ok"),
                          "aspects_total": result.get("aspects_total"),
                          "partial": result.get("partial"),
                          "answer": result.get("answer"), "usage": result.get("usage"),
                          "model": result.get("model"), "elapsed": result.get("elapsed"),
                          "sources": [g.get("label") for g in result.get("groups") or []]},
                         ensure_ascii=False, indent=2, default=str))
        return
    print(research_mod.format_plan(result.get("plan") or {}))
    if args.plan_only:
        return
    if result.get("coverage"):
        print()
        print(research_mod.format_coverage(result["coverage"],
                                          result.get("aspects_ok"),
                                          result.get("aspects_total")))
        print()
    print(ask_mod.format_answer(result))
    if result.get("partial"):
        print(f"\n⚠ ответ не по всем аспектам: покрыто {result.get('aspects_ok')} "
              f"из {result.get('aspects_total')} — см. покрытие выше")
    print(f"\nвсего {round((time.time() - t0) * 1000)} мс")


def cmd_analysis(args) -> None:
    """Режим «анализ»: скрининг по источникам → параллельный анализ документов → отчёт."""
    from . import analysis as analysis_mod
    t0 = time.time()
    if args.runs:
        rows = analysis_mod.list_runs(40)
        if args.json:
            print(json.dumps(rows, ensure_ascii=False, indent=2, default=str))
            return
        if not rows:
            print("сохранённых прогонов нет: они пишутся при каждом запуске анализа")
            return
        print(f"сохранённые прогоны ({analysis_mod.cache_stats()['runs_dir']}):")
        for row in rows:
            print(f"  {row['id']}  {row['ts']}  документов {row['docs']:>3}  "
                  f"отчёт {row['report_len']:>6} зн.  ${row['cost_usd'] or 0:<8}  "
                  f"{str(row['question'])[:60]}")
        return
    if args.resynth:
        try:
            out = analysis_mod.resynth(args.resynth, model=args.model)
        except Exception as e:      # noqa: BLE001 — нет файла / модель недоступна
            print(f"пересборка не удалась ({type(e).__name__}: {e}).")
            return
        if args.json:
            print(json.dumps(out, ensure_ascii=False, indent=2, default=str))
            return
        print(out["report"] or "(отчёт пуст)")
        stats = out.get("stats") or {}
        print(f"\nсводка: {stats.get('model')} · {stats.get('seconds')} с · "
              f"{stats.get('tokens_in')}→{stats.get('tokens_out')} ток. · ${stats.get('cost_usd')}")
        if out.get("report_fallback"):
            print("резервный отчёт:", out["report_fallback"])
        return
    params = {k: v for k, v in _search_params(args).items()
              if k in _RESEARCH_KEYS + ("under", "author_role")}
    try:
        plan = analysis_mod.screen(args.query, top_docs=args.top,
                                   threshold=args.threshold,
                                   sources=args.sources.split(",") if args.sources else None,
                                   **params)
    except Exception as e:      # noqa: BLE001 — режим выключен / нет индекса
        print(f"скрининг не выполнен ({type(e).__name__}: {e}).")
        return
    if args.json and args.plan_only:
        print(json.dumps(plan, ensure_ascii=False, indent=2, default=str))
        return
    if not args.json:
        print(analysis_mod.format_plan(plan))
    if args.plan_only:
        return
    if not plan.get("docs"):
        return
    if not args.yes:
        if not sys.stdin.isatty():
            print("\nбез --yes в неинтерактивном запуске анализ не начинаю.")
            return
        answer = input("\nзапустить анализ этих документов? [y/N] ").strip().lower()
        if answer not in ("y", "yes", "д", "да"):
            print("отменено, ничего не потрачено (кроме скрининга).")
            return
    try:
        result = analysis_mod.run(args.query, plan=plan, aspects=args.aspects,
                                  parallelism=args.parallel, no_cache=args.no_cache, **params)
    except Exception as e:      # noqa: BLE001
        print(f"анализ не выполнен ({type(e).__name__}: {e}).")
        return
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        return
    print()
    print(analysis_mod.format_report(result))
    cached = result.get("cached") or 0
    print(f"\nвсего {round((time.time() - t0) * 1000)} мс, "
          f"оценка была {result.get('estimate', {}).get('seconds')} с / "
          f"${result.get('estimate', {}).get('cost_usd')}, "
          f"факт ${(result.get('totals') or {}).get('cost_usd')}"
          + (f", из кэша {cached} док." if cached else ""))
    if result.get("run_id"):
        print(f"прогон сохранён: {result['run_id']} "
              f"(пересборка отчёта: python -m kb.cli analysis --resynth {result['run_id']})")


def cmd_usage(args) -> None:
    con = store.connect()
    store.init_schema(con)
    rows = store.usage_by_user(con, days=args.days)
    total = store.usage_total(con, days=args.days)
    con.close()
    print(f"расход на ИИ за {args.days} дн.")
    if total:
        print(f"  всего: запросов {total['requests']}, "
              f"вход {total['tokens_in'] + total['tokens_cached']:,} "
              f"(кэш {total['tokens_cached']:,}), выход {total['tokens_out']:,} "
              f"(рассуждения {total['tokens_reasoning']:,}), "
              f"${total['cost_usd']:.4f}, {total['seconds']:.0f} с")
    if not rows:
        print("  записей нет")
        return
    print(f"\n{'автор':<22}{'запросов':>9}{'вход':>10}{'кэш':>10}{'выход':>9}"
          f"{'рассужд':>9}{'$':>10}")
    for r in rows:
        print(f"{str(r['who'])[:21]:<22}{r['requests']:>9}"
              f"{r['tokens_in'] + r['tokens_cached']:>10,}{r['tokens_cached']:>10,}"
              f"{r['tokens_out']:>9,}{r['tokens_reasoning']:>9,}{r['cost_usd']:>10.4f}")


def _iso_date(value: str) -> str:
    """Дата для --since/--until: только ГГГГ-ММ-ДД (сравнение в SQL идёт по подстроке)."""
    from datetime import date
    try:
        return date.fromisoformat(str(value).strip()).isoformat()
    except ValueError:
        raise SystemExit(f"дата ожидается как ГГГГ-ММ-ДД, получено: {value!r}")


def _add_search_args(p, batch: bool) -> None:
    """Общие флаги поиска: срез, проект, фильтры, порог. Набор = паритет с ботом/TUI."""
    from . import scopes
    p.add_argument("--scope", metavar="ИМЯ",
                   help="срез поиска из общего реестра: " + ", ".join(scopes.keys()))
    _proj = config.DEFAULT_PROJECT or "проект"
    p.add_argument("--project", help=f"метка проекта: {_proj} (по умолч.), "
                                    f"'!{_proj}' — всё кроме, '*' — все")
    p.add_argument("--source", help="корпус: chtz, modeling, doc, chat, meeting, email, "
                                    "email_thread, pmi, project, xlsx, confluence "
                                    "(или confluence:<ПРОСТРАНСТВО>, confluence*)")
    p.add_argument("--chtz", help="код ЧТЗ, напр. КГЭ04")
    p.add_argument("--bp", help="код или название бизнес-процесса, напр. ПРД или Продаж")
    p.add_argument("--ft", help="код ФТ, напр. ПРД01")
    p.add_argument("--fr", help="код ФР, напр. ЗКП37")
    p.add_argument("--origin", help="подтип источника подстрокой: Документ, Confluence, Telegram")
    p.add_argument("--author", help="автор сообщения (для чатов)")
    p.add_argument("--doc", help="id документа внутри корпуса (doc_id)")
    p.add_argument("--folder", help="направление письма: INBOX | SENT")
    p.add_argument("--space", help="пространство Confluence (ключ), напр. PROJ")
    p.add_argument("--section", help="раздел Confluence верхнего уровня, напр. «Видео Встреч»")
    p.add_argument("--with-attachments", action="store_true",
                   help="только фрагменты с вложением (письма с файлами)")
    p.add_argument("--without-attachments", action="store_true",
                   help="только фрагменты без вложений")
    p.add_argument("--since", type=_iso_date, metavar="ГГГГ-ММ-ДД",
                   help="нижняя граница даты документа/сообщения (включительно)")
    p.add_argument("--until", type=_iso_date, metavar="ГГГГ-ММ-ДД",
                   help="верхняя граница даты (включительно)")
    p.add_argument("-k", type=int, default=config.TOP_K)
    p.add_argument("--threshold", type=float, default=config.COS_THRESHOLD)
    p.add_argument("--embed", choices=["api", "local", "auto"],
                   help="движок эмбеддингов запроса: api (провайдер bit, без прогрева модели) "
                        "| local (ONNX на CPU) | auto (как в конфиге)")
    if batch:
        p.add_argument("--json", action="store_true",
                       help="машинный вывод: полные тексты, метаданные, ссылки")
        p.add_argument("--groups", action="store_true",
                       help="свести фрагменты по источникам (как /find в боте)")
        p.add_argument("--no-dedupe", action="store_true",
                       help="в батче повторять текст фрагментов из предыдущих запросов")
        p.add_argument("--no-prewarm", action="store_true",
                       help="не считать эмбеддинги всего батча одним вызовом (для замеров)")


def cmd_check(args) -> None:
    """`kb check` — инварианты базы: сборка, векторы, FTS, метки проекта, карточки."""
    from . import health
    rc = health.main(["--json"] if getattr(args, "json", False) else [])
    if rc:
        raise SystemExit(rc)


def cmd_doctor(args) -> None:
    """Самодиагностика установки: профиль, данные, индекс, провайдер, источники."""
    import shutil
    from . import project_config

    rows: list[tuple[str, str, str]] = []      # (уровень, что, подробность)
    ok, warn, fail = "OK", "WARN", "FAIL"

    # 1. профиль проекта
    cfg = project_config.config_path()
    if cfg is None:
        roots = [project_config.home(), project_config.home() / "kb"]
        rows.append((warn, "профиль проекта",
                     "не найден project.yaml — работают только встроенные умолчания "
                     f"(искали в {', '.join(str(r) for r in roots)})"))
    else:
        rows.append((ok, "профиль проекта", str(cfg)))
    conf = project_config.load()
    key = project_config.project_key()
    name = project_config.project_name()
    if key:
        rows.append((ok, "метка проекта", f"{name} (ключ «{key}»)"))
    else:
        rows.append((warn, "метка проекта",
                     "project.key не задан: фильтрация выдачи по проекту работать не будет"))

    # 2. каталоги
    home, data = project_config.home(), project_config.data_dir()
    rows.append((ok if home.exists() else fail, "корень проекта", str(home)))
    try:
        data.mkdir(parents=True, exist_ok=True)
        probe = data / ".doctor_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        rows.append((ok, "каталог данных", f"{data} (запись разрешена)"))
    except OSError as e:
        rows.append((fail, "каталог данных", f"{data}: {type(e).__name__}: {e}"))

    # 3. индекс
    if config.DB_PATH.exists():
        try:
            con = store.connect()
            n = con.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
            meta = store.get_meta(con) if hasattr(store, "get_meta") else {}
            con.close()
            built = (meta or {}).get("built_at") or "?"
            level = ok if n else warn
            rows.append((level, "индекс", f"{n} фрагментов, сборка {built}"))
        except Exception as e:
            rows.append((fail, "индекс", f"{config.DB_PATH}: {type(e).__name__}: {e}"))
    else:
        rows.append((warn, "индекс", f"нет {config.DB_PATH} — выполните kb build"))
    rows.append((ok if config.VEC_PATH.exists() else warn, "векторы",
                 str(config.VEC_PATH) if config.VEC_PATH.exists()
                 else f"нет {config.VEC_PATH} (появится после сборки)"))

    # 4. провайдер и эмбеддинги
    try:
        api = config.api_key()
        rows.append((ok, "ключ API", f"{project_config.redact(api)} ({_api_key_source()})"))
    except Exception as e:
        rows.append((fail, "ключ API", str(e)))
    backend = config.EMBED_BACKEND
    detail = f"модель {config.EMBED_MODEL}, dim {config.EMBED_DIM}, backend {backend}"
    if backend in ("local", "auto"):
        local_dir = project_config.path_of("embeddings.local_dir")
        state = "есть" if local_dir and local_dir.exists() else "не найден"
        detail += f"; локальная ONNX: {state}"
        if backend == "local" and state != "есть":
            rows.append((fail, "эмбеддинги", detail))
        else:
            rows.append((ok if state == "есть" else warn, "эмбеддинги", detail))
    else:
        rows.append((ok, "эмбеддинги", detail))

    # 4a. книги-реестры: по ним имя документа в выдаче становится ссылкой
    try:
        from . import ref_links
        regs = ref_links.status()
        if not regs["registries"]:
            rows.append((warn, "ссылки источников",
                         "книги-реестры не заданы (profile: links.registries)"))
        elif regs["errors"]:
            rows.append((warn, "ссылки источников",
                         f"записей {regs['pairs']}, ошибки: {'; '.join(regs['errors'])[:160]}"))
        else:
            rows.append((ok, "ссылки источников",
                         f"{regs['pairs']} записей из {len(regs['registries'])} "
                         f"книг-реестров; кэш {regs['built']}"))
    except Exception as e:                                 # noqa: BLE001 — диагностика не падает
        rows.append((warn, "ссылки источников", f"{type(e).__name__}: {e}"))

    if args.net:
        import requests
        try:
            r = requests.get(config.API_BASE.rstrip("/") + "/models", timeout=20,
                             headers={"Authorization": f"Bearer {config.api_key()}"})
            rows.append((ok if r.ok else fail, "провайдер",
                         f"{config.API_BASE} → HTTP {r.status_code}"))
        except Exception as e:
            rows.append((fail, "провайдер", f"{config.API_BASE}: {type(e).__name__}: {e}"))

    # 5. источники: настроены ли в профиле и есть ли выгрузка
    names = ("confluence", "mail", "telegram", "docs", "meetings", "xlsx", "pmi", "master", "project")
    for src in names:
        sc = project_config.source(src)
        raw_dir = config.RAW_DIR / src
        files = sorted(raw_dir.glob("*.jsonl")) if raw_dir.exists() else []
        lines = 0
        for f in files:
            with f.open(encoding="utf-8", errors="replace") as fh:
                lines += sum(1 for line in fh if line.strip())
        configured = bool(sc) and (src not in ("confluence", "telegram") or
                                   (src == "confluence" and sc.get("base_url")) or
                                   (src == "telegram" and sc.get("chats")))
        if not configured and not files:
            continue
        if files:
            rows.append((ok, f"источник {src}", f"{len(files)} файлов, {lines} записей в {raw_dir.name}/"))
        elif configured:
            rows.append((warn, f"источник {src}", "настроен, но выгрузки нет — запустите ингест"))
        else:
            rows.append((warn, f"источник {src}", "есть выгрузка, но профиль его не описывает"))

    # 6. место на диске и python
    free = shutil.disk_usage(str(data)).free / 1e9
    rows.append((ok if free > 2 else warn, "свободно на диске", f"{free:.1f} ГБ у {data}"))
    rows.append((ok, "интерпретатор", f"{sys.version.split()[0]} — {sys.executable}"))

    width = max(len(r[1]) for r in rows)
    print(f"Диагностика базы знаний · {project_config.project_name()}\n")
    for level, what, detail in rows:
        print(f"  [{level:^4}] {what.ljust(width)}  {detail}")
    bad = sum(1 for r in rows if r[0] == fail)
    warned = sum(1 for r in rows if r[0] == warn)
    print(f"\nитого: {len(rows)} проверок, проблем {bad}, предупреждений {warned}")
    if bad:
        print("есть блокирующие проблемы — см. строки FAIL выше")
    sys.exit(1 if bad else 0)


def _api_key_source() -> str:
    """Откуда взят ключ API — для диагностики (без раскрытия значения)."""
    from . import project_config
    names = [str(project_config.get("provider.api_key_env") or "KB_API_KEY"),
             str(project_config.get("provider.api_key_fallback_env") or "")]
    for name in names:
        if name and os.environ.get(name):
            return f"переменная {name}"
    for pattern in ("{home}/.env", "{home}/kb/.env", "~/.kb/secrets.env"):
        path = Path(pattern.format(home=project_config.home())).expanduser()
        if path.exists():
            text = path.read_text(encoding="utf-8", errors="replace")
            for name in names:
                if name and f"{name}=" in text:
                    return f"файл {path}"
    return "источник не определён"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        prog="kb", description=f"Локальная база знаний: {project_config.project_name()}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("build", help="собрать индекс из выгрузок источников и эпизодов").set_defaults(func=cmd_build)
    dr = sub.add_parser("doctor", help="проверка установки: профиль, данные, индекс, провайдер")
    dr.add_argument("--net", action="store_true", help="проверить доступность провайдера по сети")
    dr.set_defaults(func=cmd_doctor)
    hc = sub.add_parser("check", aliases=["health"],
                        help="диагностика базы: инварианты сборки, векторы, FTS, метки проекта, карточки")
    hc.add_argument("--json", action="store_true", help="отчёт в JSON (для скриптов и ночного прогона)")
    hc.set_defaults(func=cmd_check)
    st_p = sub.add_parser("stats", help="покрытие и метаданные сборки")
    st_p.add_argument("--json", action="store_true")
    st_p.set_defaults(func=cmd_stats)

    fr_p = sub.add_parser("fr", help="карточка ФТ/ФР/ЧТЗ по коду, напр. fr ПРД43")
    fr_p.add_argument("code", nargs="+", help="код ФР/ФТ/ЧТЗ")
    fr_p.add_argument("--full", action="store_true",
                      help="плюс где лежит документ (/where) и объекты конфигурации (/obj)")
    fr_p.add_argument("--limit", type=int, default=0, help="ограничить список объектов")
    fr_p.add_argument("--json", action="store_true")
    fr_p.set_defaults(func=cmd_fr)

    wh_p = sub.add_parser("where", help="где лежит материал по коду (файл, папка, ссылка)")
    wh_p.add_argument("code", nargs="+")
    wh_p.add_argument("--json", action="store_true")
    wh_p.set_defaults(func=cmd_where)

    ob_p = sub.add_parser("obj", help="объекты конфигурации по коду ФР/ЧТЗ")
    ob_p.add_argument("code", nargs="+")
    ob_p.add_argument("--limit", type=int, default=0)
    ob_p.add_argument("--json", action="store_true")
    ob_p.set_defaults(func=cmd_obj)

    ch_p = sub.add_parser("chunk", help="полный текст фрагмента по id (id из search --json)")
    ch_p.add_argument("id", nargs="+", type=int)
    ch_p.add_argument("--offset", type=int, default=0, help="с какого символа продолжить")
    ch_p.add_argument("--limit", type=int, default=0, help="сколько символов показать")
    ch_p.add_argument("--json", action="store_true")
    ch_p.set_defaults(func=cmd_chunk)

    me_p = sub.add_parser("meta", help="состав объекта конфигурации: реквизиты, типы, ТЧ (/мета)")
    me_p.add_argument("object", nargs="+",
                      help="кодовое имя: Номенклатура, Документ.РеализацияТоваровУслуг")
    me_p.add_argument("--тч", "--tch", dest="tch", help="состав конкретной табличной части")
    me_p.add_argument("--limit", type=int, default=0, help="сколько реквизитов показать (0 — все)")
    me_p.add_argument("--json", action="store_true")
    me_p.set_defaults(func=cmd_meta)

    rq_p = sub.add_parser("req", help="где вообще встречается реквизит, часть имени (/req)")
    rq_p.add_argument("part", nargs="+")
    rq_p.add_argument("--limit", type=int, default=0)
    rq_p.add_argument("--json", action="store_true")
    rq_p.set_defaults(func=cmd_req)

    us = sub.add_parser("usage", help="расход на ИИ по авторам вопросов")
    us.add_argument("--days", type=int, default=30)
    us.set_defaults(func=cmd_usage)
    dg = sub.add_parser("digest", help="дайджест за период")
    dg.add_argument("period", nargs="?", default="за последние 7 дней")
    dg.set_defaults(func=cmd_digest)
    tk = sub.add_parser("tasks", help="реестр поручений")
    tk.add_argument("--refresh", action="store_true", help="извлечь поручения и закрыть выполненные")
    tk.add_argument("--llm", action="store_true", help="закрывать через модель (точнее, дороже)")
    tk.add_argument("--since", default="", metavar="YYYY-MM-DD",
                    help="разбирать сообщения с этой даты (по умолчанию — с прошлого прогона)")
    tk.add_argument("--full", action="store_true",
                    help="разобрать весь корпус, игнорируя отметку прошлого прогона")
    tk.add_argument("--limit", type=int, default=0)
    tk.add_argument("--status", default="open", choices=["open", "done", ""])
    tk.add_argument("--json", action="store_true")
    tk.set_defaults(func=cmd_tasks)

    # search: один или несколько запросов за ОДИН процесс (модель эмбеддингов грузится раз)
    se = sub.add_parser("search", help="поиск фрагментов; несколько запросов — батч за один запуск")
    se.add_argument("query", nargs="*", help="текст запроса (несколько — батч в одном процессе)")
    se.add_argument("--queries-file", help="файл запросов: по одному на строку, '#' — комментарий")
    _add_search_args(se, batch=True)
    se.set_defaults(func=cmd_search)

    as_ = sub.add_parser("ask", help="ответ на вопрос по базе")
    as_.add_argument("query")
    _add_search_args(as_, batch=False)
    as_.add_argument("--model", help="модель бит (hosted)")
    # язык синтеза и перевод цитат: без флагов действует project.yaml (llm.*)
    as_.add_argument("--lang", help="язык синтеза: код из llm.languages (ru, en, auto…)")
    as_.add_argument("--translate-quotes", dest="translate_quotes", action="store_const",
                     const=True, default=None, help="цитаты с переводом на язык синтеза")
    as_.add_argument("--no-translate-quotes", dest="translate_quotes", action="store_const",
                     const=False, default=None, help="цитаты в оригинале")
    as_.set_defaults(func=cmd_ask)

    rs = sub.add_parser("research",
                        help="режим «исследование»: план → поиски по аспектам → ответ по разделам")
    rs.add_argument("query", help="исследовательский вопрос (не поисковая фраза)")
    _add_search_args(rs, batch=False)
    rs.add_argument("--model", help="модель синтеза (пусто — research.synth_model / llm.chat_model)")
    rs.add_argument("--max-queries", type=int, default=None, dest="max_queries",
                    help="сколько поисковых запросов строить в плане (по умолчанию research.max_subqueries)")
    rs.add_argument("--plan-only", action="store_true", help="показать план и остановиться")
    rs.add_argument("--json", action="store_true", help="машинный вывод: план, покрытие, ответ")
    rs.add_argument("--lang", help="язык синтеза: код из llm.languages (ru, en, auto…)")
    rs.add_argument("--translate-quotes", dest="translate_quotes", action="store_const",
                    const=True, default=None, help="цитаты с переводом на язык синтеза")
    rs.add_argument("--no-translate-quotes", dest="translate_quotes", action="store_const",
                    const=False, default=None, help="цитаты в оригинале")
    rs.set_defaults(func=cmd_research)

    an = sub.add_parser("analysis", aliases=["анализ"],
                        help="режим «анализ»: скрининг по источникам → параллельный анализ "
                             "каждого документа → сводный отчёт (дорого, со сметой и подтверждением)")
    an.add_argument("query", nargs="?", default=None,
                    help="что именно надо выяснить по корпусу (исследовательский вопрос); "
                         "не нужен с --runs/--resynth")
    an.add_argument("--runs", action="store_true",
                    help="список сохранённых прогонов (их отчёт можно пересобрать)")
    an.add_argument("--resynth", metavar="ID",
                    help="пересобрать отчёт сохранённого прогона — без повторного анализа документов")
    an.add_argument("--no-cache", action="store_true", dest="no_cache",
                    help="не брать готовые разборы документов из кэша")
    an.add_argument("--model", help="модель сводки (с --resynth; пусто — analysis.synth_model)")
    _add_search_args(an, batch=False)
    an.add_argument("--top", type=int, default=None,
                    help="сколько документов анализировать (по умолчанию analysis.top_docs)")
    an.add_argument("--sources", help="источники через запятую (по умолчанию все, что есть в базе)")
    an.add_argument("--parallel", type=int, default=None,
                    help="одновременных вызовов модели (по умолчанию analysis.parallelism)")
    an.add_argument("--aspects", nargs="+", default=None,
                    help="аспекты анализа через пробел (по умолчанию из профиля/находок)")
    an.add_argument("--yes", action="store_true",
                    help="не спрашивать подтверждение после сметы (для скриптов и cron)")
    an.add_argument("--plan-only", action="store_true",
                    help="только скрининг и смета: список документов, время и стоимость")
    an.add_argument("--json", action="store_true", help="машинный вывод")
    an.set_defaults(func=cmd_analysis)

    args = ap.parse_args(argv)
    if getattr(args, "embed", None):
        # backend() читает переменную при каждом вызове — ставим до первого поиска
        os.environ["KB_EMBED"] = args.embed
    # Без --embed движок берётся из профиля: обычная работа — backend: auto
    # (локальная ONNX, при её недоступности API). Сборка переключается сама
    # через embeddings.build_backend в kb.build; форсить api здесь не нужно.
    args.func(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
