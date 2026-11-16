"""Telegram-бот к локальной базе знаний: /ask, /find, /fr, /tasks, /digest, /stats.

Токен — отдельный бот: файл kb/bot.env со строкой BOT_TOKEN=...
Allowlist — kb/bot_allow.json: {"users": [id...], "groups": [-100...]}.
Long polling, исходящее соединение: внешний IP и webhook не нужны.

Ответы отправляются в HTML-разметке, чтобы название источника было ссылкой.

Запуск: python -m kb.bot
"""
from __future__ import annotations

import html
import json
import re
import threading
import time
from pathlib import Path

import requests

from . import ask as ask_mod
from . import config, project_config, scopes, search, store
from .aliases import apply_alias

_HERE = Path(__file__).resolve().parent
ENV = _HERE / "bot.env"
ALLOW = _HERE / "bot_allow.json"
API = "https://api.telegram.org/bot{token}/{method}"
MAX_LEN = 3800
CHUNK_CHARS = 2600
STATE_MAX = 200

# Маршрут до api.telegram.org. Из рабочей сети адрес напрямую не отвечает
# (`connect timeout`), живой путь — локальный SOCKS-прокси (Tor на 127.0.0.1:9050).
# Порядок проб: BOT_PROXY из bot.env или окружения -> прямое соединение -> Tor.
DEFAULT_PROXY = "socks5h://127.0.0.1:9050"
_ROUTE: dict = {"proxy": "unset"}      # "unset" — рабочий маршрут ещё не выбран
_SESSIONS: dict = {}


def token() -> str:
    if not ENV.exists():
        raise SystemExit("нет kb/bot.env с BOT_TOKEN=...")
    for line in ENV.read_text(encoding="utf-8").splitlines():
        if line.strip().startswith("BOT_TOKEN="):
            return line.split("=", 1)[1].strip()
    raise SystemExit("BOT_TOKEN не найден в kb/bot.env")


def allowlist() -> dict:
    if ALLOW.exists():
        return json.loads(ALLOW.read_text(encoding="utf-8"))
    return {"users": [], "groups": []}


def allowed(chat_id: int, user_id: int, allow: dict) -> bool:
    if not allow.get("users") and not allow.get("groups"):
        return True  # allowlist не настроен: режим личной проверки
    return user_id in allow.get("users", []) or chat_id in allow.get("groups", [])


def env_value(name: str) -> str:
    """Настройка из окружения или из bot.env (строки вида KEY=value)."""
    import os
    value = (os.environ.get(name) or "").strip()
    if value:
        return value
    if ENV.exists():
        for line in ENV.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if s.startswith(name + "="):
                return s.split("=", 1)[1].strip()
    return ""


def proxy_candidates() -> list:
    """Маршруты по порядку: BOT_PROXY -> напрямую -> Tor.

    `BOT_PROXY=direct` принудительно отключает прокси (сеть пускает напрямую).
    """
    raw = env_value("BOT_PROXY")
    order: list = []
    if raw:
        order.append(None if raw.lower() in ("direct", "none", "off") else raw)
    for cand in (None, DEFAULT_PROXY):
        if cand not in order:
            order.append(cand)
    return order


def session_for(proxy):
    """Сессия requests под конкретный маршрут.

    `socks5h://` резолвит имя на стороне прокси — иначе DNS-ответ провайдера
    (подменённый) уводит соединение в никуда даже при живом прокси.
    """
    key = proxy or "direct"
    sess = _SESSIONS.get(key)
    if sess is None:
        sess = requests.Session()
        if proxy:
            sess.proxies = {"http": proxy, "https": proxy}
        _SESSIONS[key] = sess
    return sess


def api(tok: str, method: str, **params):
    """Метод Bot API с перебором маршрутов.

    Рабочий маршрут запоминается: перебор на каждом запросе стоил бы секунд
    ожидания на закрытом направлении. Сброс — `_ROUTE["proxy"] = "unset"`.
    """
    cands = proxy_candidates()
    current = _ROUTE.get("proxy")
    if current != "unset":
        candidates = [current] + [c for c in cands if c != current]
    else:
        candidates = cands
    failures = []
    for proxy in candidates:
        try:
            r = session_for(proxy).post(
                API.format(token=tok, method=method), json=params, timeout=(15, 120))
            data = r.json()
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
            failures.append(f"{proxy or 'напрямую'}: {type(e).__name__}")
            continue
        if _ROUTE.get("proxy") != proxy:
            _ROUTE["proxy"] = proxy
            print(f"маршрут до Telegram: {proxy or 'напрямую'}", flush=True)
        return data
    raise requests.exceptions.ConnectionError(
        "нет маршрута до api.telegram.org: " + "; ".join(failures))


MASTER_PATH = str(project_config.path_of("sources.files.master_file") or "")


def fr_cards(text: str) -> str:
    """Карточки требований по кодам из вопроса (авто-режим, до ответа модели)."""
    try:
        from . import fr_card
        codes = fr_card.codes_in(text)
    except Exception:
        return ""
    if not codes:
        return ""
    out: list[str] = []
    for code in codes[:2]:
        try:
            card = fr_card.build(code)
            if card.get("fr") or card.get("ft"):
                out.append(fr_card.to_html(card, MASTER_PATH))
        except Exception as e:  # не ломаем ответ из-за карточки
            print("карточка:", code, type(e).__name__, e, flush=True)
    return "\n\n".join(out)

def esc(value: str) -> str:
    return html.escape(value or "", quote=False)


def link(title: str, url: str | None) -> str:
    """Название источника как ссылка; без адреса — обычный текст."""
    safe_title = esc(title)
    if not url:
        return safe_title
    return f'<a href="{html.escape(url, quote=True)}">{safe_title}</a>'


def format_sources(groups: list[dict], used: set[int] | None = None, limit: int = 6) -> str:
    lines = ["<b>Источники:</b>"]
    for i, g in enumerate(groups[:limit], 1):
        if used and i not in used:
            continue
        ids = [x for x in (g.get("ids") or []) if x] or [(g.get("first") or {}).get("id")]
        ids = [x for x in ids if x]
        id_note = f" · id {ids[0]}" if ids else ""
        lines.append(f"[S{i}] {link(g['label'], g.get('url'))}{esc(id_note)}")
    return "\n".join(lines)


def format_related(items: list[dict], limit: int = 3) -> str:
    lines = ["<b>Упоминается также:</b>"]
    for i, r in enumerate(items[:limit], 1):
        quote = (r.get("quote") or "").strip()[:280]
        id_note = f" id {r['id']}" if r.get("id") else ""
        lines.append(f"[R{i}]{esc(id_note)} {link(r['label'], r.get('url'))}\n     «{esc(quote)}»")
    return "\n".join(lines)


def format_code_links(items: list[dict]) -> str:
    lines = ["<b>Страницы ЧТЗ:</b>"]
    for item in items:
        lines.append(f"  {esc(item['code'])}: {link(item['title'][:70], item.get('url'))}")
    return "\n".join(lines)


def format_document(doc: dict) -> str:
    return f"<b>Документ:</b> {link(doc['label'], doc.get('url'))}"


def metrics(result: dict) -> str:
    """В сообщение идёт только время ответа — в самом конце."""
    elapsed = result.get("elapsed")
    if not elapsed:
        return ""
    return esc(f"время: {elapsed:.1f} с")


def trim(text: str, limit: int = MAX_LEN) -> str:
    if len(text) <= limit:
        return text
    cut = text.rfind("\n", 0, limit)
    return text[: cut if cut > 0 else limit]


# ── состояние по чату: последняя выдача (/c) и срез поиска (/scope) ──────────────
# Живёт в памяти процесса: перезапуск бота сбрасывает, зато не растёт база.
# Ключ — chat_id: в группе у каждого чата своя последняя выдача.
CHAT_STATE: dict[int, dict] = {}


def chat_state(chat_id: int | None) -> dict:
    key = chat_id if chat_id is not None else 0
    st = CHAT_STATE.get(key)
    if st is None:
        if len(CHAT_STATE) >= STATE_MAX:          # вытесняем самый старый чат
            CHAT_STATE.pop(next(iter(CHAT_STATE)), None)
        st = CHAT_STATE[key] = {"hits": [], "groups": [], "query": "", "scope": None}
    return st


def remember(chat_id: int | None, hits: list[dict] | None, groups: list[dict] | None,
             query: str = "") -> None:
    st = chat_state(chat_id)
    st["hits"] = list(hits or [])
    st["groups"] = list(groups or [])
    st["query"] = query


def scope_of(chat_id: int | None) -> dict | None:
    return chat_state(chat_id).get("scope")


def scope_params(chat_id: int | None) -> dict:
    return scopes.params(scope_of(chat_id))


def scope_html(chat_id: int | None, arg: str) -> str:
    """`/scope` — список срезов, `/scope переписка` — установить, `/scope всё` — снять."""
    st = chat_state(chat_id)
    arg = (arg or "").strip()
    if not arg:
        return trim("<b>Срез поиска</b>\n"
                    f"сейчас: {esc(scopes.label(st.get('scope')))}\n\n"
                    "<b>Доступные срезы</b>\n" + esc(scopes.listing()) +
                    "\n\n/scope чтз · /scope переписка · /scope почта-отправленные\n"
                    "/scope мастер · /scope пми · /scope всё")
    scope, err = scopes.resolve(arg)
    if err:
        return esc(f"{err}. Доступно: {', '.join(scopes.keys())} — /scope покажет подписи")
    st["scope"] = scope
    # выдача под прежним срезом к новому не относится: /c N показал бы чужой фрагмент
    remember(chat_id, [], [], "")
    if scope:
        return esc(f"срез: {scopes.label(scope)} — искать буду только здесь\n"
                   f"снять: /scope всё")
    return esc("срез снят: ищу по всей базе")


def _chunk_page(blocks: list[tuple[str, str]], offset: int, cont_cmd: str) -> str:
    """Окно полного текста для Telegram: 4096 симв. на сообщение — режем по границе строки."""
    blocks = [(name, text) for name, text in blocks if text]
    total = sum(len(text) for _, text in blocks)
    if not blocks or offset >= total:
        return esc(f"текст закончился: всего {total} симв.")
    end = min(offset + CHUNK_CHARS, total)
    while True:
        parts, pos = [], 0
        for name, text in blocks:
            b0, b1 = pos, pos + len(text)
            pos = b1
            if b1 <= offset or b0 >= end:
                continue
            lo, hi = max(0, offset - b0), min(len(text), end - b0)
            parts.append(f"<i>{esc(name)}</i>\n{esc(text[lo:hi])}")
        html = "\n\n".join(parts)
        if end < total:
            html += f"\n\n…дальше с символа {end} из {total}: {cont_cmd} {end}"
        # esc() раздувает & и <: если не влезли в лимит Telegram — сужаем окно
        if len(html) <= MAX_LEN or (end - offset) <= 400:
            return html
        end = offset + max(400, int((end - offset) * 0.8))


def chunk_html(chat_id: int | None, arg: str) -> str:
    """`/c` — полный текст фрагмента (или источника) из последней выдачи этого чата."""
    st = chat_state(chat_id)
    arg = (arg or "").strip()
    if not arg:
        hits, groups = st.get("hits") or [], st.get("groups") or []
        if not hits and not groups:
            return esc("нечего показывать: сначала вопрос или /find, затем /c N")
        lines = ["<b>Последняя выдача</b>"
                 + (f" · срез: {esc(scopes.label(st.get('scope')))}" if st.get("scope") else "")]
        for i, g in enumerate(groups[:8], 1):
            ids = [x for x in (g.get("ids") or []) if x] or [(g.get("first") or {}).get("id")]
            ids = [x for x in ids if x]
            id_note = f" id {ids[0]}" if ids else ""
            lines.append(f"S{i}{esc(id_note)} — {esc((g.get('label') or '')[:90])} — {len(ids)} фр.")
        for i, h in enumerate(hits[:10], 1):
            text = (h.get("text") or "").strip()
            lines.append(f"{i} — id {h.get('id')} — {esc(search.describe(h)[:150])} — {len(text)} симв.")
        lines.append("\n/c N — фрагмент · /c SN — источник · /c N 2600 — продолжение")
        return trim("\n".join(lines))

    parts = arg.split()
    head = parts[0].lstrip("#№$")
    offset = 0
    if len(parts) > 1:
        digits = re.sub(r"\D", "", parts[1])
        offset = max(0, int(digits)) if digits else 0
    group_mode = not (head[:1].isdigit() if head else False)
    num_text = re.sub(r"\D", "", head)
    if not num_text:
        return esc("укажите номер: /c 2 (фрагмент) или /c S1 (источник)")
    num = int(num_text)

    if group_mode:
        groups = st.get("groups") or []
        if not groups:
            return esc("источников нет: /c SN работает после вопроса или /find "
                       "(в режиме только фрагментов нумеруются фрагменты: /c N)")
        if not 1 <= num <= len(groups):
            return esc(f"источник S{num} вне выдачи: доступно S1…S{len(groups)}")
        g = groups[num - 1]
        ids = [x for x in (g.get("ids") or []) if x]
        if not ids and (g.get("first") or {}).get("id"):
            ids = [g["first"]["id"]]
        con = store.connect()
        try:
            found = store.get_chunks(con, ids)
        finally:
            con.close()
        chunks = [found[i] for i in ids if i in found]
        if not chunks:
            return esc("фрагменты не найдены в базе")
        blocks = [(chunk_title(ch, i, len(chunks)), (ch.get("text") or "").strip())
                  for i, ch in enumerate(chunks, start=1)]
        return f"<b>Источник S{num}</b>: {esc((g.get('label') or '')[:120])}\n\n" + \
               _chunk_page(blocks, offset, f"/c S{num}")

    hits = st.get("hits") or []
    if not hits:
        return esc("выдача пуста: сначала вопрос или /find, затем /c N")
    if not 1 <= num <= len(hits):
        return esc(f"фрагмент {num} вне выдачи: доступно 1…{len(hits)}")
    h = hits[num - 1]
    text = (h.get("text") or "").strip()
    head_label = f"<b>Фрагмент {num} · id {h.get('id')}</b>: {esc(search.describe(h)[:200])}"
    return head_label + "\n\n" + _chunk_page([(chunk_title(h), text)], offset, f"/c {num}")


def chunk_title(ch: dict, idx: int | None = None, total: int | None = None) -> str:
    parts = []
    if idx is not None and total:
        parts.append(f"фрагмент {idx}/{total}")
    if ch.get("id"):
        parts.append(f"id {ch['id']}")
    if ch.get("chunk_no") is not None:
        parts.append(f"чанк #{ch['chunk_no']}")
    if ch.get("page"):
        parts.append(f"стр. {ch['page']}")
    parts.append(f"{len((ch.get('text') or '').strip())} симв.")
    return ", ".join(parts)


def _help() -> str:
    """Справка с названием проекта из профиля."""
    return HELP.replace("{NAME}", project_config.project_name())


HELP = """Я — база знаний проекта {NAME}.

/ask <вопрос> — ответ по материалам проекта с источниками
/find <слова> — только фрагменты, без синтеза ответа
/scope — срез поиска: чтз, мастер, переписка, почта-отправленные, встречи, пми…
/c <номер> — полный текст фрагмента из последней выдачи (/c S1 — всех фрагментов источника)
/fr <код> — карточка требования: ФТ, ФР, ЧТЗ и обсуждения, напр. /fr ЗКП37
/tasks — открытые поручения
/digest — сводка за неделю
/stats — покрытие базы (только владельцу)

Команды понимаются и по-русски: /ФР, /найти, /спросить, /задачи, /сводка, /помощь.
Если в вопросе есть код ФР/ФТ/ЧТЗ — карточку «ФТ → ФР → ЧТЗ → обсуждения» пришлю автоматически.

Карточка /fr показывает:
 • ФТ и ФР из реестра мастер-файла (лист «Реестр ФР (новый)»);
 • реализован ли ФР в ЧТЗ — со ссылкой или пометкой «ЧТЗ не заведено»;
 • обсуждения по коду: Telegram, почта, встречи, БИТ.Линк, Confluence.

Примеры:
/ask что решили по контролю веса
/ask кто ответственный за АРМ кладовщика ПРД181
/fr СЕБ18
/фр ПРД43

Отвечаю только по собранным материалам: ЧТЗ, отчёты моделирования, Excel, чаты, почта, встречи.
Если данных нет — прямо скажу и покажу, где тема упоминается ещё."""


def typing_loop(tok: str, chat_id: int, stop: threading.Event) -> None:
    """Держит статус «печатает…»: Telegram сбрасывает его через 5 секунд."""
    while not stop.wait(4.0):
        try:
            requests.post(API.format(token=tok, method="sendChatAction"),
                          json={"chat_id": chat_id, "action": "typing"}, timeout=10)
        except Exception:
            return


def mentioned_indices(groups: list[dict], answer: str) -> set[int]:
    """Номера источников, на которые ответ сослался ссылкой ИЛИ упомянул код."""
    used = ask_mod.used_indices(answer)
    upper = (answer or "").upper()
    for i, g in enumerate(groups, 1):
        first = g["first"]
        codes = [first.get("chtz")] + (first.get("fr_codes") or "").split(",")
        for code in codes:
            code = (code or "").strip().upper()
            if code and len(code) >= 4 and code in upper:
                used.add(i)
                break
    return used


def answer_html(result: dict) -> str:
    blocks = [esc(result["answer"].strip())]
    groups = result.get("groups") or []
    if any((g.get("first") or {}).get("degraded") for g in groups):
        blocks.append(esc("⚠️ провайдер эмбеддингов недоступен: поиск шёл только по ключевым "
                          "словам (BM25), смысловые совпадения могли не попасть в выдачу"))
    if groups and result.get("found", True):
        blocks.append(format_sources(groups, mentioned_indices(groups, result["answer"])))
    if result.get("code_links"):
        blocks.append(format_code_links(result["code_links"]))
    if result.get("document"):
        blocks.append(format_document(result["document"]))
    if result.get("related"):
        blocks.append(format_related(result["related"]))
    tail = metrics(result)
    if tail:
        blocks.append(tail)
    return trim("\n\n".join(filter(None, blocks)))


DEEP_HINTS = ("какие", "все ", "всех", "сравн", "связан", "связь", "перечисл",
              "в каких", "где ещё", "где еще", "разниц", "почему", "подробно",
              "проанализ", "сопоставь", "влияет")


def pick_model(text: str) -> str:
    """Маршрутизация: связанные и перечислительные вопросы — с рассуждениями, остальное — без.

    Замер: на простых вопросах и отказах модель без рассуждений отвечает так же,
    но в 2–14 раз быстрее и вдвое дешевле; выигрыш reasoning — там, где надо
    собрать несколько источников и ничего не потерять.
    """
    low = (text or "").lower()
    if any(hint in low for hint in DEEP_HINTS):
        return config.CHAT_MODEL
    return config.ANSWER_MODEL


def handle(text: str, owner: bool, chat_id: int | None = None,
           user_id: int | None = None) -> str:
    text = apply_alias(text.strip())
    low = text.lower()
    if low in ("/start", "/help", "start", "помощь") or low.startswith("/start "):
        return esc(_help())
    if low.startswith("/tasks") or "поручен" in low:
        from . import tasks as tasks_mod
        try:
            return esc(tasks_mod.format_tasks(tasks_mod.list_tasks(status="open")))
        except Exception as e:
            return esc(f"Реестр недоступен: {type(e).__name__}: {e}")
    if low.startswith("/digest") or "дайджест" in low or "сводк" in low:
        try:
            return esc(digest.format_digest(digest.make(text)))
        except Exception as e:
            return esc(f"Дайджест не собрался: {type(e).__name__}: {e}")
    if low.startswith("/usage") or "расход" in low:
        if not owner:
            return esc("команда доступна только владельцу")
        days = 30
        parts = low.split()
        for token in parts[1:]:
            if token.isdigit():
                days = max(1, min(int(token), 365))
                break
        con = store.connect()
        store.init_schema(con)
        rows = store.usage_by_user(con, days=days)
        total = store.usage_total(con, days=days)
        con.close()
        return trim(format_usage(rows, total, days))
    if low.startswith("/stats"):
        if not owner:
            return esc("команда доступна только владельцу")
        con = store.connect()
        data = store.stats(con)
        con.close()
        return trim(esc(json.dumps(data, ensure_ascii=False, indent=1)))
    if low.startswith("/where") or low.startswith("/attr"):
        from . import doc_attrs, fr_card
        rest = text.split(maxsplit=1)[1].strip() if " " in text else ""
        codes = fr_card.codes_in(rest) or ([fr_card.norm_code(rest)] if rest else [])
        if not codes:
            return esc("Укажите код: /where СЕБ07")
        out = []
        for code in codes[:3]:
            attrs = doc_attrs.attrs_for_code(code)
            out.append(esc(doc_attrs.format_attrs(code, attrs)))
            for a in attrs:
                if a.get("url"):
                    out.append(f'<a href="{esc(a["url"])}">ЧТЗ {esc(a["chtz"])}</a>')
                    break
        return trim("\n\n".join(out))
    if low.startswith("/obj"):
        from . import code_objects, fr_card
        rest = text[4:].strip()
        codes = fr_card.codes_in(rest) or ([fr_card.norm_code(rest)] if rest else [])
        if not codes:
            return esc("Укажите код: /obj СКЛ03")
        out = []
        for code in codes[:3]:
            info = code_objects.objects_for_code(code)
            out.append(esc(code_objects.format_objects(info)))
            for r in info["chtz_rows"]:
                if r.get("url"):
                    out.append(f'<a href="{esc(r["url"])}">ЧТЗ {esc(r["chtz"])}</a>')
        return trim("\n\n".join(out))
    if low.startswith("/fr"):
        from . import code_objects, doc_attrs, fr_card
        rest = text[len("/fr"):].strip()
        codes = fr_card.codes_in(rest)
        if not codes and rest:
            single = fr_card.norm_code(rest)
            codes = [single] if single else []
        if not codes:
            return esc("Укажите код: /fr ПРД43 или /fr ТПП03\n" + _help())
        cards = []
        for code in codes[:4]:
            try:
                card_html = fr_card.to_html(fr_card.build(code), MASTER_PATH)
                info = code_objects.objects_for_code(code)
                n = len(info["objects"]) + len(info["ntz_objects"])
                if n:
                    card_html += "\n" + esc(f"Объекты: {n} доработанных + "
                                             f"{len(info['ntz_objects'])} расширения — /obj {code}")
                cards.append(card_html)
            except Exception as e:
                cards.append(esc(f"{code}: ошибка доступа к базе ({type(e).__name__})"))
        return trim("\n\n".join(cards))
    elif low.startswith("/find "):
        q = text.split(maxsplit=1)[1].strip()
        hits = search.hybrid(q, k=6, **scope_params(chat_id))
        groups = ask_mod.group_hits(hits)
        remember(chat_id, hits, groups, q)
        if not groups:
            body = esc("ничего не найдено")
            if scope_of(chat_id):
                body += esc(f"\nв срезе «{scopes.label(scope_of(chat_id))}» пусто — /scope всё")
            return trim(body)
        tail = ("\n\n/c N — полный текст фрагмента · /c SN — источника"
                + (f"\nсрез: {esc(scopes.label(scope_of(chat_id)))}" if scope_of(chat_id) else ""))
        return trim(format_sources(groups) + tail)
    elif low == "/scope" or low.startswith(("/scope ", "/срез", "/фильтр", "/только")):
        return scope_html(chat_id, text.split(maxsplit=1)[1].strip() if " " in text else "")
    elif low == "/c" or low.startswith(("/c ", "/chunk", "/текст", "/фрагмент")):
        return chunk_html(chat_id, text.split(maxsplit=1)[1].strip() if " " in text else "")
    elif low.startswith("/ask"):
        q = text[4:].strip() or text
    elif low.startswith("/"):
        return esc("Не знаю такую команду.\n\n" + _help())
    else:
        q = text
    history: list[dict] = []
    if chat_id is not None and user_id is not None:
        try:
            con = store.connect()
            store.init_schema(con)
            history = store.last_dialog(con, chat_id=chat_id, user_id=user_id, limit=2)
            con.close()
        except Exception as e:
            print("контекст диалога:", type(e).__name__, e, flush=True)
    prefix = ""
    verified = ""
    # вопрос «где в интерфейсе / в каком разделе» + код → проверенные атрибуты документа
    # идут в контекст модели: чанк с «Расположение: …» может не попасть в топ поиска
    _where = ("раздел интерфейс", "в каком разделе", "где в интерфейсе", "где находится",
              "расположен", "путь в меню", "в каком меню", "навигац")
    if any(w in text.lower() for w in _where):
        from . import doc_attrs as _da, fr_card as _fc
        _codes = _fc.codes_in(text)
        for _c in _codes[:2]:
            _attrs = _da.attrs_for_code(_c)
            if _attrs:
                verified = _da.format_attrs(_c, _attrs)
                break
    if not low.startswith("/find") and not low.startswith("/fr"):
        card_html = fr_cards(text)
        if card_html:
            prefix = card_html + "\n\n——————\n"
    from . import dialog_context
    result = ask_mod.ask(q, k=6, history=dialog_context.filter_history(history, q),
                         model=pick_model(q), verified=verified or None,
                         **scope_params(chat_id))
    remember(chat_id, result.get("hits"), result.get("groups"), q)
    if chat_id is not None and user_id is not None:
        try:
            con = store.connect()
            store.add_dialog(con, chat_id=chat_id, user_id=user_id, question=q,
                             answer=result.get("answer", ""))
            con.close()
        except Exception as e:
            print("запись диалога:", type(e).__name__, e, flush=True)
    return trim(prefix + answer_html(result))


def format_usage(rows: list[dict], total: dict, days: int) -> str:
    lines = [f"<b>Расход на ИИ за {days} дн.</b>"]
    if total:
        lines.append(
            f"всего: запросов {total.get('requests', 0)}, "
            f"вход {total.get('tokens_in', 0) + total.get('tokens_cached', 0):,} "
            f"(кэш {total.get('tokens_cached', 0):,}), "
            f"выход {total.get('tokens_out', 0):,} "
            f"(рассуждения {total.get('tokens_reasoning', 0):,}), "
            f"<b>${total.get('cost_usd', 0):.4f}</b>".replace(",", " "))
    lines.append("")
    for r in rows:
        lines.append(
            f"• {esc(str(r['who']))}: {r['requests']} запр., "
            f"${r['cost_usd']:.4f}, вход {r['tokens_in'] + r['tokens_cached']:,}, "
            f"кэш {r['tokens_cached']:,}, выход {r['tokens_out']:,} "
            f"(рассужд. {r['tokens_reasoning']:,}), {r['seconds']:.0f} с".replace(",", " "))
    if not rows:
        lines.append("записей нет")
    return "\n".join(lines)


def log_ask(user: dict, chat: dict, question: str, kind: str) -> None:
    """Сохраняет расход по последнему вызову модели в разрезе автора вопроса."""
    data = dict(ask_mod.LAST)
    if not data.get("usage"):
        return
    ask_mod.LAST.clear()
    try:
        con = store.connect()
        store.init_schema(con)
        store.log_usage(con, user_id=user.get("id"),
                        username=user.get("username") or user.get("first_name"),
                        chat_id=chat.get("id"), kind=kind, question=question,
                        model=data.get("model"), usage=data.get("usage"),
                        elapsed=data.get("elapsed"), timings=data)
        con.close()
    except Exception as e:
        print("учёт расхода:", type(e).__name__, e, flush=True)


def request_kind(text: str) -> str:
    low = text.lower()
    for prefix, name in (("/find", "find"), ("/digest", "digest"), ("/tasks", "tasks"),
                         ("/stats", "stats"), ("/usage", "usage"), ("/fr", "fr"),
                         ("/c", "chunk"), ("/scope", "scope")):
        if low.startswith(prefix):
            return name
    return "ask"


def send(tok: str, chat_id: int, text: str) -> None:
    res = api(tok, "sendMessage", chat_id=chat_id, text=text, parse_mode="HTML",
              disable_web_page_preview=True)
    if res.get("ok"):
        return
    # разметка могла не разобраться — отправляем как есть, без тегов
    plain = re.sub(r"<[^>]+>", "", text)
    api(tok, "sendMessage", chat_id=chat_id, text=plain, disable_web_page_preview=True)


LOCK_FILE = config.KB_DIR / "bot.lock"
SERVICE_LOG = config.KB_DIR / "bot_service.log"


def _ensure_streams() -> None:
    """Под pythonw.exe (запуск без окна) stdout/stderr отсутствуют — уводим их в файл,
    иначе print() падает, а падение никто не увидит."""
    import sys
    if sys.stdout is not None and sys.stderr is not None:
        return
    SERVICE_LOG.parent.mkdir(parents=True, exist_ok=True)
    stream = open(SERVICE_LOG, "a", encoding="utf-8", buffering=1)
    if sys.stdout is None:
        sys.stdout = stream
    if sys.stderr is None:
        sys.stderr = stream


def _alive(pid: int) -> bool:
    """Жив ли процесс с таким pid.

    Через WinAPI, а не tasklist: любой внешний процесс под pythonw.exe открывает
    консольное окно (оно мигает у пользователя), а вывод tasklist ещё и в cp866.
    """
    if pid <= 0:
        return False
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return False


def acquire_single_instance() -> bool:
    """Не даёт поднять второй экземпляр: иначе Telegram отдаёт обновления по очереди
    и бот отвечает дважды. Захват атомарный (O_EXCL) — две одновременные проверки
    «файла нет» иначе обе проходят."""
    import os

    for _ in range(2):
        try:
            fd = os.open(LOCK_FILE, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                pid = int(LOCK_FILE.read_text(encoding="utf-8").strip() or 0)
            except (OSError, ValueError):
                pid = 0
            if pid and pid != os.getpid() and _alive(pid):
                print(f"бот уже работает (pid {pid}) — выходим", flush=True)
                return False
            LOCK_FILE.unlink(missing_ok=True)
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(str(os.getpid()))
        return True
    return False


def release_lock() -> None:
    """Убирает lock-файл, только если в нём наш pid: чужой замок не трогаем никогда.

    Без этого падение на старте (например, сеть до Telegram недоступна) оставляет
    мусорный lock с pid уже умершего процесса.
    """
    import os
    try:
        if LOCK_FILE.exists() and LOCK_FILE.read_text(encoding="utf-8").strip() == str(os.getpid()):
            LOCK_FILE.unlink()
    except OSError:
        pass


def main() -> int:
    _ensure_streams()
    if not acquire_single_instance():
        return 0
    try:
        return serve()
    finally:
        release_lock()


def _warmup_local_embedder() -> None:
    """Поднять локальную bge-m3 на старте: первый вопрос не должен ждать загрузки модели."""
    import threading

    def _run() -> None:
        from . import embed as embed_mod
        if embed_mod.backend() != "local":
            return
        started = time.time()
        try:
            embed_mod.embed_texts(["прогрев локальной модели"])
            print(f"локальная модель bge-m3 готова за {time.time() - started:.1f} c", flush=True)
        except Exception as e:
            print(f"локальная модель не поднялась: {type(e).__name__}: {e}", flush=True)

    threading.Thread(target=_run, daemon=True, name="bge-warmup").start()


def serve() -> int:
    tok = token()
    allow = allowlist()
    _warmup_local_embedder()
    me = api(tok, "getMe")
    if not me.get("ok"):
        raise SystemExit(f"getMe: {me}")
    print(f"бот @{me['result'].get('username')} запущен", flush=True)
    offset = 0
    while True:
        try:
            upd = api(tok, "getUpdates", offset=offset, timeout=30,
                      allowed_updates=["message"])
        except Exception as e:  # сеть
            print("getUpdates:", e, flush=True)
            _ROUTE["proxy"] = "unset"   # маршрут мог умереть (Tor/VPN) — перебрать заново
            time.sleep(5)
            continue
        if not upd.get("ok"):
            print("ошибка:", upd, flush=True)
            time.sleep(5)
            continue
        for u in upd.get("result", []):
            offset = u["update_id"] + 1
            msg = u.get("message") or {}
            chat = msg.get("chat") or {}
            user = msg.get("from") or {}
            text = msg.get("text") or ""
            chat_id, user_id = chat.get("id"), user.get("id")
            if not text or not chat_id:
                continue
            if not allowed(chat_id, user_id, allow):
                print(f"отказ: chat={chat_id} user={user_id}", flush=True)
                continue
            # в группе реагируем только на упоминание или команду
            is_group = chat.get("type") in ("group", "supergroup")
            if is_group and not (text.startswith("/") or "@" in text):
                continue
            clean = text.split("@" + me["result"].get("username", ""), 1)[0].strip() \
                if "@" in text else text
            api(tok, "sendChatAction", chat_id=chat_id, action="typing")
            stop = threading.Event()
            threading.Thread(target=typing_loop, args=(tok, chat_id, stop), daemon=True).start()
            try:
                answer = handle(clean, owner=user_id in allow.get("users", []),
                                chat_id=chat_id, user_id=user_id)
            except Exception as e:
                answer = esc(f"Ошибка: {type(e).__name__}: {e}")
            finally:
                stop.set()
            log_ask(user, chat, clean, request_kind(clean))
            send(tok, chat_id, answer)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
