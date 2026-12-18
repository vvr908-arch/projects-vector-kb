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
from . import config, project_config, ref_links, research as research_mod, scopes, search, store
from .aliases import ALIASES, apply_alias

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
            value = line.split("=", 1)[1].strip()
            if not value:
                raise SystemExit("BOT_TOKEN в kb/bot.env пустой: впишите токен от @BotFather")
            return value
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
        if raw.lower() in ("direct", "none", "off"):
            order.append(None)
        else:
            # BOT_PROXY может быть списком через запятую: публичные SOCKS5 живут
            # днями, поэтому перебираем по порядку, а не полагаемся на один адрес.
            for item in raw.split(","):
                item = item.strip()
                if item and item not in order:
                    order.append(item)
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


def chunk_ref(chunk_id) -> str | None:
    """Текстовая ссылка на фрагмент для бота: `/id 8652`.

    В Telegram внешнего адреса у чатов нет, а гиперссылку на локальную панель
    оттуда не открыть (и не скопировать). Поэтому цитата сопровождается командой,
    которую можно выделить, скопировать и вставить обратно боту: `/id 8652` —
    покажет этот фрагмент целиком.
    """
    try:
        cid = int(chunk_id)
    except (TypeError, ValueError):
        return None
    return f"/id {cid}" if cid else None


def cite_links(html_text: str, groups: list[dict]) -> str:
    """Метки цитат `[S3]` в тексте ответа → ссылка на источник либо `/id N`.

    Требование: цитата обязана быть проверяемой ВСЕГДА — и когда у документа есть
    внешний адрес (Confluence, письмо, встреча), и когда его нет (чаты Telegram:
    `meta.url` пуст). Во втором случае после метки ставится текстовая команда
    `/id 8652` (в теге <code>: в Telegram тап по нему копирует), её вставляют
    обратно боту и получают фрагмент. Нумерация — как в блоке «Источники».
    """
    if not html_text or not groups:
        return html_text

    def repl(match: re.Match) -> str:
        out = []
        for raw in re.findall(r"\d+", match.group(1) or ""):
            n = int(raw)
            if not 1 <= n <= len(groups):
                out.append(f"[S{n}]")
                continue
            g = groups[n - 1]
            ids = ([x for x in (g.get("ids") or []) if x]
                   or [(g.get("first") or {}).get("id")])
            if g.get("url"):
                out.append(f'<a href="{esc(g["url"])}">[S{n}]</a>')
                continue
            ref = chunk_ref(ids[0] if ids else None)
            out.append(f"[S{n}] <code>{esc(ref)}</code>" if ref else f"[S{n}]")
        return ", ".join(out)

    # «[S1]» и перечисление «[S1, S2]» / «[S1–S3]»: каждый номер получает свой адрес,
    # иначе из пачки цитат команду получает только первая
    return re.sub(r"\[\s*S(\d+(?:\s*[,;\u2013\u2014-]\s*S?\d+)*)\s*\]", repl, html_text)


def format_sources(groups: list[dict], used: set[int] | None = None, limit: int = 6) -> str:
    """Блок «Источники»: [Sn], название и номер фрагмента для команды `/id`.

    `used` (номера, реально упомянутые в ответе) НЕ прячет источник: цитата из
    документа обязана иметь свою строку, даже если документ ответа не содержит.
    Лимит `limit` ограничивает только неупомянутые строки — иначе сообщение
    разрастается, но процитированное исчезнуть не может.
    """
    lines = ["<b>Источники:</b>"]
    shown = 0
    for i, g in enumerate(groups, 1):
        must = bool(used and i in used)
        if not must and shown >= limit:
            continue
        shown += 1
        ids = [x for x in (g.get("ids") or []) if x] or [(g.get("first") or {}).get("id")]
        ids = [x for x in ids if x]
        # без внешнего адреса — текстовая команда, а не гиперссылка на локальную панель
        ref = chunk_ref(ids[0] if ids else None) if not g.get("url") else None
        id_note = f" · <code>{esc(ref)}</code>" if ref else (f" · id {ids[0]}" if ids else "")
        mark = link(f"[S{i}]", g.get("url")) if g.get("url") else f"[S{i}]"
        lines.append(f"{mark} {link(g['label'], g.get('url'))}{id_note}")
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
        saved = SAVED.get(str(key)) or {}
        st = CHAT_STATE[key] = {"hits": [], "groups": [], "query": "",
                                "sources": [str(x) for x in (saved.get("sources") or [])],
                                "mode": saved.get("mode") or None,
                                "ai_research": bool(saved.get("ai_research")),
                                "project": saved.get("project") or None}
    return st


def remember(chat_id: int | None, hits: list[dict] | None, groups: list[dict] | None,
             query: str = "") -> None:
    st = chat_state(chat_id)
    st["hits"] = list(hits or [])
    st["groups"] = list(groups or [])
    st["query"] = query


def sources_of(chat_id: int | None) -> list[str]:
    """Выбранные источники этого чата (пусто — вся база)."""
    return list(chat_state(chat_id).get("sources") or [])


SOURCE_CACHE: dict = {"ts": 0.0, "items": []}


def source_catalog() -> list[dict]:
    """Источники корпуса с числом фрагментов, по убыванию объёма (кеш 2 мин).

    «Источник» здесь — то, что лежит в `chunks.source`: папка/документ проекта,
    `email`, `chat`, `confluence:<SPACE>`. Именно по нему и фильтрует /scope.
    """
    now = time.time()
    if SOURCE_CACHE["items"] and now - SOURCE_CACHE["ts"] < 600:
        return SOURCE_CACHE["items"]
    con = store.connect()
    try:
        # count по индексу, имя файла — коррелированным подзапросом на группу:
        # json_extract по всем 66k строкам занимал 4.7 с, так — 0.1 с
        rows = con.execute(
            "select source, count(*) as n, "
            "(select json_extract(meta_json, '$.file') from chunks x "
            " where x.source = chunks.source limit 1) as file, "
            "(select doc_title from chunks x "
            " where x.source = chunks.source and doc_title <> '' limit 1) as title "
            "from chunks group by source order by n desc").fetchall()
    finally:
        con.close()
    items = [{"key": str(r[0]), "n": int(r[1]),
              "file": str(r[2] or ""), "title": str(r[3] or "")} for r in rows]
    SOURCE_CACHE["items"], SOURCE_CACHE["ts"] = items, now
    return items


def _source_name(item: dict) -> str:
    """Читаемое имя источника: имя файла без пути и расширения, иначе заголовок."""
    raw = (item.get("file") or "").replace("\\", "/").rsplit("/", 1)[-1]
    if not raw:
        raw = item.get("title") or ""
    return re.sub(r"\.(pdf|docx?|xlsx?|pptx?|txt|md|html?)$", "", raw, flags=re.I).strip()


def sources_label(keys: list[str], lang: str | None = None) -> str:
    """Строка фильтра: «все источники» или перечисление выбранных кодов."""
    lang = lang or help_language()
    st = STRINGS[lang]
    if not keys:
        return st["src_all"]
    shown = ", ".join(keys[:6])
    if len(keys) > 6:
        shown += f" +{len(keys) - 6}"
    return shown


def source_params(chat_id: int | None) -> dict:
    keys = sources_of(chat_id)
    return {"source": list(keys)} if keys else {}


# ── проекты базы: выбор для чата и права адресата ────────────────────────────
# В профиле проектов может быть несколько (project.projects): метка лежит в
# meta_json каждого фрагмента, поэтому поиск сужается до одного проекта.
# Выбор запоминается за чатом и переживает перезапуск (kb/data/bot_state.json);
# права — в kb/bot_allow.json:
#   {"users": [123], "groups": [-100...],
#    "access": {"u:123": {"projects": ["Evaluation"], "default": "Evaluation"}}}
# Ключ "u:<user_id>" — личная переписка, "g:<chat_id>" — группа.
STATE_FILE = config.KB_DIR / "bot_state.json"
PROJECT_RESET = ("всё", "все", "вся база", "оба", "сброс", "снять", "любой", "off", "0",
                 "all", "any", "clear", "reset", "everywhere")


def _read_state() -> dict:
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


SAVED: dict = _read_state()      # chat_id (строкой) -> {"project": ..., "scope": ...}


def save_chat_state(chat_id: int | None) -> None:
    key = str(chat_id if chat_id is not None else 0)
    st = chat_state(chat_id)
    rec: dict = {}
    if st.get("project"):
        rec["project"] = st["project"]
    if st.get("sources"):
        rec["sources"] = list(st["sources"])
    if st.get("mode"):
        rec["mode"] = st["mode"]
    if st.get("ai_research"):
        rec["ai_research"] = True     # «ИИ-поиск» для режима «исследование»
    if rec:
        SAVED[key] = rec
    else:
        SAVED.pop(key, None)
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        STATE_FILE.write_text(json.dumps(SAVED, ensure_ascii=False, indent=1),
                              encoding="utf-8")
    except Exception as e:          # состояние — удобство, а не условие работы
        print("состояние бота:", type(e).__name__, e, flush=True)


def projects() -> list[dict]:
    """Проекты из профиля (`project.projects`), в порядке объявления."""
    items = project_config.get("project.projects") or []
    out: list[dict] = []
    for item in (items if isinstance(items, list) else []):
        if isinstance(item, dict) and item.get("key"):
            out.append({"key": str(item["key"]),
                        "name": str(item.get("name") or item["key"]),
                        "name_en": str(item.get("name_en") or "")})
    return out


def project_title(key: str | None, lang: str | None = None) -> str:
    """Название проекта на языке справки; без перевода — русское."""
    lang = lang or help_language()
    if not key:
        return "all projects" if lang != "ru" else "вся база (все проекты)"
    for p in projects():
        if p["key"] == key:
            # при не-русском языке название всегда латиницей: перевод из профиля,
            # а если его нет — сам ключ, но не русский текст
            if lang == "ru":
                return p["name"]
            return p["name_en"] or p["key"]
    return key


def access_for(allow: dict | None, chat_id: int | None, user_id: int | None) -> dict:
    """Запись прав для адресата: группе — по g:<chat_id>, в личке — по u:<user_id>."""
    access = (allow or {}).get("access")
    if not isinstance(access, dict):
        return {}
    tokens = []
    if chat_id is not None and chat_id < 0:
        tokens.append(f"g:{chat_id}")
    if user_id is not None:
        tokens.append(f"u:{user_id}")
    for token in tokens:
        rec = access.get(token)
        if isinstance(rec, dict):
            return rec
    return {}


def allowed_projects(allow: dict | None, chat_id: int | None,
                     user_id: int | None) -> list[str] | None:
    """None — ограничений нет (все проекты); [] — не разрешён ни один."""
    if is_owner(allow, user_id):
        return None                      # владельцу базы проекты не урезаются
    rec = access_for(allow, chat_id, user_id)
    if "projects" not in rec:
        return None
    raw = rec.get("projects")
    if isinstance(raw, str):
        raw = [raw]
    return [str(x).strip() for x in (raw or []) if str(x).strip()]


def is_owner(allow: dict | None, user_id: int | None) -> bool:
    """Владелец базы — отдельный список `owners`: ему доступны /stats, /usage и все проекты.

    Список обязательный: без него владельцев нет, и /stats не откроется никому —
    иначе любой, кому бот просто разрешён, увидел бы расход и служебные команды.
    """
    if not isinstance(allow, dict) or user_id is None:
        return False
    return user_id in (allow.get("owners") or [])


def project_of(chat_id: int | None) -> str | None:
    return chat_state(chat_id).get("project")


def search_params(chat_id: int | None = None, allow: dict | None = None,
                  user_id: int | None = None) -> dict:
    """Параметры поиска: фильтр по источникам + проект. Права перекрывают проект."""
    params = dict(source_params(chat_id))
    allowed = allowed_projects(allow, chat_id, user_id)
    chosen = project_of(chat_id)
    if allowed is None:
        if chosen:
            params["project"] = chosen
        return params
    if chosen and chosen in allowed:
        keys = [chosen]
    else:
        keys = list(allowed)
    if not keys:
        # ни один проект не разрешён: фильтр, который заведомо ничего не найдёт
        params["project"] = "__доступа_нет__"
    else:
        params["project"] = keys[0] if len(keys) == 1 else keys
    return params


def project_html(chat_id: int | None, arg: str, allow: dict | None = None,
                 user_id: int | None = None) -> str:
    """`/project` — что выбрано; `/project Design` — переключить; `/project всё` — снять.

    Тексты и названия проектов — на языке справки (`name` / `name_en` в профиле).
    """
    st = strings()
    lang = help_language()
    items = projects()
    if not items:
        return esc(st["proj_none_defined"])
    allowed = allowed_projects(allow, chat_id, user_id)
    visible = [p for p in items if allowed is None or p["key"] in allowed]
    state = chat_state(chat_id)
    arg = (arg or "").strip()
    if not arg:
        cur = state.get("project")
        note = ""
        if allowed is not None and cur and cur not in allowed:
            # проект выдали раньше, а права с тех пор сузили: выбор недействителен
            note = "\n" + st["proj_stale"].format(name=project_title(cur, lang))
            state["project"] = cur = None
            save_chat_state(chat_id)
        lines = [f"<b>{esc(st['proj_title'])}</b>",
                 f"{esc(st['proj_current'])}: {esc(project_title(cur, lang))}"
                 + (esc(note) if note else "")]
        if not visible:
            lines.append("\n" + esc(st["proj_no_access"].format(contact=admin_contact())))
            return trim("\n".join(lines))
        lines.append(f"\n<b>{esc(st['proj_available'])}</b>")
        for p in visible:
            mark = " •" if p["key"] == cur else ""
            title = project_title(p["key"], lang)
            label = (p["key"] if scopes.norm(title) == scopes.norm(p["key"])
                     else f"{p['key']} — {title}")
            lines.append(f"  {esc(label)}{mark}")
        lines.append("\n" + esc(st["proj_hint"].format(code=visible[0]["key"]))
                     + "\n" + esc(st["proj_remember"]))
        return trim("\n".join(lines))
    if scopes.norm(arg) in {scopes.norm(w) for w in PROJECT_RESET}:
        if not state.get("project"):
            if allowed:
                return esc(st["proj_none_allowed"].format(
                    list=", ".join(project_title(k, lang) for k in allowed)))
            return esc(st["proj_already_none"])
        state["project"] = None
        remember(chat_id, [], [], "")
        save_chat_state(chat_id)
        if allowed is not None and allowed:
            # ограничение доступа остаётся: «всё» — это все разрешённые проекты
            return esc(st["proj_cleared_limited"].format(
                list=", ".join(project_title(k, lang) for k in allowed)))
        return esc(st["proj_cleared"])
    want = scopes.norm(arg)
    found = None
    for p in items:
        names = {scopes.norm(p["key"]), scopes.norm(p["name"]), scopes.norm(p["name_en"])}
        if want in names:
            found = p
            break
    if found is None:                      # неполное имя: «оценк» → Оценка / Evaluation
        for p in items:
            names = [scopes.norm(p["key"]), scopes.norm(p["name"]), scopes.norm(p["name_en"])]
            if want and any(want in n for n in names if n):
                found = p
                break
    if found is None:
        return esc(st["proj_unknown"].format(
            arg=arg, list=", ".join(f"{p['key']} ({project_title(p['key'], lang)})"
                                    for p in visible))
                   + "\n" + st["proj_current_hint"])
    if allowed is not None and found["key"] not in allowed:
        return esc(st["proj_denied"].format(
            name=project_title(found["key"], lang),
            list=", ".join(p["key"] for p in visible)))
    state["project"] = found["key"]
    remember(chat_id, [], [], "")          # выдача под прежним проектом к новому не относится
    save_chat_state(chat_id)
    return esc(st["proj_set"].format(name=project_title(found["key"], lang))
               + "\n" + st["proj_clear_hint"])


# ── язык ответа и цитат ─────────────────────────────────────────────────────
# Меняется в project.yaml (`llm.answer_language`, `llm.citations_language`), поэтому
# действует и в CLI, и в веб-панели, и в боте. После смены пересобирается /help и меню.
LANG_LABELS_EN = {"ru": "Russian", "en": "English", "zh": "Chinese",
                  "auto": "as in the question"}


def _lang_label(code: str) -> str:
    """Название языка на языке справки."""
    if help_language() != "ru":
        return LANG_LABELS_EN.get(code) or code
    return str(config.languages().get(code) or code)


def _lang_list() -> str:
    return ", ".join(f"{code} — {_lang_label(code)}" for code in config.languages())


def _resolve_lang(arg: str) -> str | None:
    """Код языка по коду, названию («английский») или его части."""
    want = scopes.norm(arg)
    if not want:
        return None
    langs = config.languages()
    for code in langs:
        names = {scopes.norm(code), scopes.norm(str(langs[code])),
                 scopes.norm(LANG_LABELS_EN.get(code, ""))}
        if want in names:
            return code
    for code in langs:
        names = [scopes.norm(code), scopes.norm(str(langs[code])),
                 scopes.norm(LANG_LABELS_EN.get(code, ""))]
        if any(len(n) > 2 and want in n for n in names):
            return code
    return None


def _resolve_citations(arg: str) -> str | None:
    """Режим цитат: `original`, `synth` или код языка."""
    want = scopes.norm(arg)
    if want in ("оригинал", "original", "как есть", "off", "нет", "не переводить"):
        return "original"
    if want in ("как ответ", "как в ответе", "synth", "same", "авто", "auto",
                "язык ответа", "answer"):
        return "synth"
    return _resolve_lang(arg)


def _language_report() -> str:
    st = strings()
    lang = config.synth_language()
    cit = config.citations_language()
    if cit == "synth":
        cit_text = st["lang_synth"]
        if lang != "auto":
            cit_text += f" ({_lang_label(lang)})"
    elif cit == "original":
        cit_text = st["lang_original"]
    else:
        cit_text = f"{_lang_label(cit)} ({cit})"
    return "\n".join([
        f"<b>{esc(st['lang_title'])}</b>",
        f"{esc(st['lang_answer'])}: {esc(_lang_label(lang))} ({esc(lang)})",
        f"{esc(st['lang_citations'])}: {esc(cit_text)}",
        "",
        esc(st["lang_hint"]),
        f"{esc(st['lang_available'])}: {esc(_lang_list())}",
    ])


def language_html(arg: str, owner: bool) -> str:
    """`/language` — показать; `/language en`, `/language цитаты оригинал` — сменить (владелец)."""
    st = strings()
    arg = (arg or "").strip()
    if not arg:
        return trim(_language_report())
    if not owner:
        return esc(st["lang_owner_only"].format(lang=_lang_label(config.synth_language())))
    low = scopes.norm(arg)
    if low.startswith(("цитат", "quotes", "quote", "citation")):
        rest = arg.split(None, 1)[1].strip() if " " in arg else ""
        if not rest:
            return trim(_language_report() + "\n" + esc(st["lang_citations_choices"]))
        code = _resolve_citations(rest)
        if code is None:
            return esc(st["lang_unknown"].format(arg=rest, list=_lang_list()))
        config.save_synth_settings(citations_language=code)
    else:
        code = _resolve_lang(arg)
        if code is None:
            return esc(st["lang_unknown"].format(arg=arg, list=_lang_list()))
        config.save_synth_settings(language=code)
    # справка и меню — на новом языке, поэтому отчёт собираем уже после сохранения
    return trim(esc(st["lang_saved"]) + "\n\n" + _language_report())


def _codes_hint(keys: list[str], limit: int = 15) -> str:
    """Короткий список кодов источников для подсказки: первые N + «…»."""
    shown = ", ".join(keys[:limit])
    return shown + (" …" if len(keys) > limit else "")


def sources_html(chat_id: int | None, arg: str) -> str:
    """`/scope` — фильтр по источникам: список, выбор одного/нескольких, снятие.

    `/scope` — что выбрано и какие источники есть; `/scope e05_03 e03_2` — искать
    только в них; `/scope e05` — все источники с этим префиксом; `/scope всё` — снять.
    """
    st = strings()
    lang = help_language()
    state = chat_state(chat_id)
    catalog = source_catalog()
    keys = [c["key"] for c in catalog]
    cur = sources_of(chat_id)
    arg = (arg or "").strip()
    if not arg:
        lines = [f"<b>{esc(st['src_title'])}</b>",
                 f"{esc(st['src_current'])}: {esc(sources_label(cur, lang))}",
                 "",
                 f"{esc(st['src_available'])} ({len(catalog)})"]
        for item in catalog:
            mark = " •" if item["key"] in cur else ""
            name = _source_name(item)
            tail = f" · {esc(name[:48])}" if name else ""
            lines.append(f"  {esc(item['key'])} · {item['n']}{tail}{mark}")
        lines += ["", esc(st["src_hint"])]
        return trim("\n".join(lines))
    if scopes.norm(arg) in {scopes.norm(w) for w in scopes.RESET_WORDS}:
        state["sources"] = []
        remember(chat_id, [], [], "")
        save_chat_state(chat_id)
        return esc(st["src_cleared"])
    chosen: list[str] = []
    unknown: list[str] = []
    for token in arg.split():
        token = token.strip()
        if not token:
            continue
        if token.endswith("*"):
            found = [k for k in keys if k.startswith(token[:-1])]
        elif token in keys:
            found = [token]
        else:
            # код с опечаткой/частичный, либо часть имени файла — ищем по обоим
            low = scopes.norm(token)
            found = [k for k in keys if k.startswith(token)]
            if not found:
                found = [c["key"] for c in catalog
                         if low and low in scopes.norm(_source_name(c))]
        if not found:
            unknown.append(token)
        for key in found:
            if key not in chosen:
                chosen.append(key)
    if not chosen:
        return esc(st["src_unknown"].format(arg=arg, list=_codes_hint(keys)))
    state["sources"] = chosen
    remember(chat_id, [], [], "")          # прежняя выдача к новому фильтру не относится
    save_chat_state(chat_id)
    body = st["src_set"].format(list=sources_label(chosen, lang),
                                n=len(chosen))
    if unknown:
        body += "\n" + st["src_unknown"].format(arg=", ".join(unknown),
                                                list=_codes_hint(keys))
    body += "\n" + st["src_clear_hint"]
    return trim(esc(body))


def find_html(chat_id: int | None, query: str, allow: dict | None = None,
              user_id: int | None = None) -> str:
    """Выдача фрагментов без синтеза: режим «поиск» и команда /find."""
    st = strings()
    hits = search.hybrid(query, k=6, **search_params(chat_id, allow, user_id))
    groups = ask_mod.group_hits(hits)
    remember(chat_id, hits, groups, query)
    if not groups:
        body = esc(st["find_nothing"])
        src = sources_of(chat_id)
        if src:
            body += "\n" + esc(st["find_src_empty"].format(list=sources_label(src)))
        if project_of(chat_id):
            body += "\n" + esc(st["find_proj_empty"].format(
                name=project_title(project_of(chat_id))))
        return trim(body)
    tail = "\n\n" + esc(st["find_hint"])
    src = sources_of(chat_id)
    if src:
        tail += "\n" + esc(st["find_sources"].format(list=sources_label(src)))
    if project_of(chat_id):
        tail += "\n" + esc(st["find_project"].format(
            name=project_title(project_of(chat_id))))
    return trim(format_sources(groups) + tail)


def _mode_label(code: str) -> str:
    st = strings()
    if code == "find":
        return st["mode_find"]
    if code == "research":
        return st.get("mode_research") or "исследование"
    return st["mode_ask"]


def mode_html(chat_id: int | None, arg: str) -> str:
    """`/mode` — как бот отвечает на обычный текст: синтез, фрагменты, исследование."""
    st = strings()
    state = chat_state(chat_id)
    cur = state.get("mode") or "ask"
    arg = (arg or "").strip()
    if not arg:
        note = ""
        if "research" not in enabled_commands():
            note = "\n" + esc(st.get("mode_research_off") or
                              "режим «исследование» выключен в профиле (research.bot)")
        ai_line = esc(st.get("mode_ai_line") or "").format(
            state=esc(st["ai_on_short"] if state.get("ai_research") else st["ai_off_short"]))
        return trim(f"<b>{esc(st['mode_title'])}</b>\n"
                    f"{esc(st['mode_current'])}: {esc(_mode_label(cur))}\n"
                    + (ai_line + "\n" if ai_line else "")
                    + "\n" + esc(st["mode_hint"]) + note)
    low = scopes.norm(arg)
    if low in ("поиск", "найти", "фрагмент", "фрагменты", "find", "search", "только"):
        new = "find"
    elif low in ("синтез", "ответ", "ask", "answer", "synthesis", "синтез ответа"):
        new = "ask"
    elif low in ("исследование", "исследуй", "research", "ресерч", "разбор темы", "тема"):
        if "research" not in enabled_commands():
            return esc(st.get("mode_research_off") or
                       "режим «исследование» выключен в профиле (research.bot)")
        new = "research"
    else:
        return esc(st["mode_unknown"].format(arg=arg))
    state["mode"] = new
    remember(chat_id, [], [], "")          # выдача из прежнего режима к новому не относится
    save_chat_state(chat_id)
    return esc(st["mode_set"].format(mode=_mode_label(new)))


# слова-переключатели для /ai: одна команда и на «включи», и на «выключи»
AI_ON_WORDS = ("вкл", "включить", "включи", "включай", "ии", "on", "1", "да", "yes", "true")
AI_OFF_WORDS = ("выкл", "выключить", "выключи", "выключай", "off", "0", "нет", "no", "false",
                "снять", "сброс")


def ai_html(chat_id: int | None, arg: str = "") -> str:
    """`/ai` — «ИИ-поиск» для режима «исследование»: аспекты определяет модель.

    Без флага план размазывает вопрос по списку `research.facets` из профиля; с флагом
    модель сначала понимает смысл вопроса, сама называет аспекты (обычно 2–5) и сама
    формулирует запросы. Флаг живёт за чатом и переживает перезапуск бота
    (`kb/data/bot_state.json`), как /mode и /scope.
    """
    st = strings()
    if not research_mod.bot_enabled():
        return esc(st.get("mode_research_off") or
                   "режим «исследование» выключен в профиле (research.bot)")
    state = chat_state(chat_id)
    cur = bool(state.get("ai_research"))
    token = scopes.norm((arg or "").strip())
    if not token:
        new = not cur
    elif token in AI_ON_WORDS:
        new = True
    elif token in AI_OFF_WORDS:
        new = False
    else:
        return esc(st["ai_unknown"].format(arg=arg.strip()))
    state["ai_research"] = new
    save_chat_state(chat_id)
    head = f"{st['ai_state']}: {st['ai_on_short'] if new else st['ai_off_short']}"
    return esc(head + "\n\n" + (st["ai_on"] if new else st["ai_off"]))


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
            return esc(strings()["chunks_empty"])
        help_st = strings()
        src = sources_of(chat_id)
        scope_note = (f" · {esc(help_st['src_current'])}: {esc(sources_label(src))}"
                      if src else "")
        lines = [f"<b>{esc(help_st['chunks_last'])}</b>{scope_note}"]
        for i, g in enumerate(groups[:8], 1):
            ids = [x for x in (g.get("ids") or []) if x] or [(g.get("first") or {}).get("id")]
            ids = [x for x in ids if x]
            id_note = f" id {ids[0]}" if ids else ""
            lines.append(f"S{i}{esc(id_note)} — {esc((g.get('label') or '')[:90])} — "
                         f"{len(ids)} {help_st['chunks_frag']}")
        for i, h in enumerate(hits[:10], 1):
            text = (h.get("text") or "").strip()
            lines.append(f"{i} — id {h.get('id')} — {esc(search.describe(h)[:150])} — "
                         f"{len(text)} {help_st['chunks_chars']}")
        lines.append("\n" + esc(help_st["chunks_hint"]))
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


def chunk_by_id_html(chunk_id: int, offset: int = 0) -> str:
    """`/id N` — фрагмент по номеру, который бот печатает рядом с цитатой.

    Номер берётся прямо из текста ответа (`[S5] /id 8652`): так цитату можно
    проверить в самом Telegram — выделил команду, вставил, получил фрагмент.
    `offset` — продолжение длинного текста: `/id 8652 2600`.
    """
    con = store.connect()
    try:
        found = store.get_chunks(con, [int(chunk_id)])
    finally:
        con.close()
    ch = found.get(int(chunk_id))
    if not ch:
        return esc(f"фрагмент /id {chunk_id} в базе не найден")
    head = f"<b>Фрагмент {chunk_id}</b>: {esc(search.describe(ch)[:200])}"
    return head + "\n\n" + _chunk_page(
        [(chunk_title(ch), (ch.get("text") or "").strip())], offset, f"/id {chunk_id}")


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


# ── язык справки и меню: тот же, что язык синтеза ───────────────────────────
# Строки справки и описания меню живут здесь, а не в коде команд: смена языка
# (/language en) должна менять и /help, и подписи в меню Telegram.
# Язык без перевода (zh) показывает английский — это честнее машинного перевода.
STRINGS: dict[str, dict] = {
    "ru": {
        "head": "Я — база знаний проекта {name}.",
        "text_question": "Вопрос можно задать и без команды — просто текстом.",
        "fr_title": "Карточка /fr показывает:",
        "fr_points": [" • ФТ и ФР из реестра мастер-файла (лист «Реестр ФР (новый)»);",
                      " • реализован ли ФР в ЧТЗ — со ссылкой или пометкой «ЧТЗ не заведено»;",
                      " • обсуждения по коду: Telegram, почта, встречи, БИТ.Линк, Confluence."],
        "examples": "Примеры:",
        "example_items": ["/ask что решили по контролю веса",
                          "/ask кто ответственный за АРМ кладовщика ПРД181"],
        "footer": "Отвечаю только по собранным материалам базы. Если данных нет — "
                  "прямо скажу и покажу, где тема упоминается ещё.",
        "lang_title": "Язык ответа и цитат",
        "lang_answer": "ответ",
        "lang_citations": "цитаты",
        "lang_synth": "как ответ",
        "lang_original": "оригинал",
        "lang_hint": "сменить ответ: /language en · цитаты: /language цитаты en | "
                     "/language цитаты оригинал",
        "lang_available": "доступно",
        "lang_saved": "сохранено",
        "lang_owner_only": "Менять язык может владелец базы. Сейчас ответ на: {lang}.",
        "lang_unknown": "не знаю язык «{arg}». Доступно: {list}",
        "lang_citations_choices": "для цитат: оригинал, как ответ или код языка",
        "proj_title": "Проект поиска",
        "proj_current": "сейчас",
        "proj_available": "Доступные",
        "proj_hint": "/project {code} — переключить · /project всё — искать по всем",
        "proj_remember": "Выбор запоминается за этим чатом.",
        "proj_none_defined": "В профиле не описаны проекты (project.projects в project.yaml). "
                             "Срез источников задаётся командой /scope.",
        "proj_no_access": "Доступ к проектам базы для этого адреса не выдан — "
                          "напишите администратору базы{contact}.",
        "proj_stale": "прежний выбор «{name}» этому адресату больше не выдан — "
                      "ищу по доступным",
        "proj_already_none": "проект уже не выбран: ищу по всей базе",
        "proj_none_allowed": "проект не выбран: ищу по доступным — {list}",
        "proj_cleared": "проект снят: ищу по всей базе",
        "proj_cleared_limited": "проект снят: ищу по всем доступным проектам ({list})",
        "proj_unknown": "не знаю проект «{arg}». Доступно: {list}",
        "proj_denied": "проект «{name}» этому адресату не выдан. Доступно: {list}",
        "proj_set": "проект: {name} — искать буду только по нему",
        "proj_clear_hint": "снять: /project всё",
        "proj_current_hint": "/project — показать текущий",
        "base_fallback": "база знаний",
        "src_title": "Источники",
        "src_current": "фильтр",
        "src_all": "все источники",
        "src_available": "Доступные источники",
        "src_hint": "/scope e05_03 — один источник · /scope e05 e03_2 — несколько или "
                    "по префиксу · /scope всё — снять фильтр",
        "src_set": "фильтр: {list} — искать буду только в этих источниках",
        "src_cleared": "фильтр по источникам снят: ищу по всей базе",
        "src_clear_hint": "снять: /scope всё",
        "src_unknown": "не знаю источник «{arg}». Коды: {list}",
        "mode_title": "Режим ответа",
        "mode_current": "сейчас",
        "mode_ask": "синтез ответа",
        "mode_find": "только фрагменты",
        "mode_research": "исследование темы",
        "mode_hint": "сменить: /mode поиск | /mode синтез | /mode исследование — так "
                     "отвечаю на обычный текст",
        "mode_set": "режим: {mode} — так отвечаю на текст без команды",
        "mode_unknown": "не знаю режим «{arg}»: /mode поиск, /mode синтез или /mode исследование",
        "mode_research_off": "режим «исследование» выключен в профиле (research.bot или bot.disabled)",
        "ai_state": "ИИ-поиск в исследовании",
        "ai_on_short": "включён",
        "ai_off_short": "выключен",
        "ai_on": "ИИ-поиск включён: в режиме «исследование» модель сама понимает смысл вопроса " \
                 "и сама называет аспекты (обычно 2–5), а не берёт список из профиля. " \
                 "Разово, не меняя настройку: /research ai <вопрос>",
        "ai_off": "ИИ-поиск выключен: аспекты плана берутся из списка профиля " \
                  "(research.facets в настройках базы)",
        "ai_hint": "/ai — переключить · /ai вкл | /ai выкл · разово: /research ai <вопрос>",
        "ai_unknown": "не понял «{arg}»: /ai — переключить, /ai вкл, /ai выкл",
        "mode_ai_line": "ИИ-поиск в исследовании: {state} · /ai — переключить",
        "find_nothing": "ничего не найдено",
        "find_hint": "/c N — полный текст фрагмента · /c SN — источника",
        "find_sources": "источники: {list}",
        "find_project": "проект: {name}",
        "find_src_empty": "в выбранных источниках ({list}) пусто — /scope всё",
        "find_proj_empty": "в проекте «{name}» пусто — /project всё",
        "chunks_last": "Последняя выдача",
        "chunks_hint": "/c N — фрагмент · /c SN — источник · /c N 2600 — продолжение",
        "chunks_empty": "нечего показывать: сначала вопрос или /find, затем /c N",
        "chunks_frag": "фр.",
        "chunks_chars": "симв.",
    },
    "en": {
        "head": "I am the knowledge base of the project “{name}”.",
        "text_question": "You can also just type a question without any command.",
        "fr_title": "The /fr card shows:",
        "fr_points": [" • functional and business requirements from the master registry;",
                      " • whether a requirement is implemented in the spec, with a link;",
                      " • discussions by code: Telegram, mail, meetings, Confluence."],
        "examples": "Examples:",
        "example_items": ["/ask what was decided about weight control",
                          "/ask who owns the warehouse workstation requirement"],
        "footer": "I answer only from the collected knowledge-base materials. "
                  "If there is no data, I will say so and show where the topic appears.",
        "lang_title": "Answer and citation language",
        "lang_answer": "answer",
        "lang_citations": "citations",
        "lang_synth": "same as answer",
        "lang_original": "original",
        "lang_hint": "change answer: /language ru · citations: /language citations ru | "
                     "/language citations original",
        "lang_available": "available",
        "lang_saved": "saved",
        "lang_owner_only": "Only the base owner can change the language. "
                           "Answer language now: {lang}.",
        "lang_unknown": "unknown language «{arg}». Available: {list}",
        "lang_citations_choices": "for citations: original, same as answer, or a language code",
        "proj_title": "Search project",
        "proj_current": "current",
        "proj_available": "Available",
        "proj_hint": "/project {code} — switch · /project all — search everywhere",
        "proj_remember": "The choice is remembered for this chat.",
        "proj_none_defined": "No projects are described in the profile "
                             "(project.projects in project.yaml). "
                             "Source scope is set with /scope.",
        "proj_no_access": "No project access for this address — "
                          "contact the knowledge-base administrator{contact}.",
        "proj_stale": "previous choice “{name}” is no longer allowed here — "
                      "searching available projects",
        "proj_already_none": "no project selected: searching the whole base",
        "proj_none_allowed": "no project selected: searching available — {list}",
        "proj_cleared": "project cleared: searching the whole base",
        "proj_cleared_limited": "project cleared: searching all available projects ({list})",
        "proj_unknown": "unknown project “{arg}”. Available: {list}",
        "proj_denied": "project “{name}” is not allowed for this address. Available: {list}",
        "proj_set": "project: {name} — searching this project only",
        "proj_clear_hint": "clear: /project all",
        "proj_current_hint": "/project — show current",
        "base_fallback": "knowledge base",
        "src_title": "Sources",
        "src_current": "filter",
        "src_all": "all sources",
        "src_available": "Available sources",
        "src_hint": "/scope e05_03 — one source · /scope e05 e03_2 — several or by prefix "
                    "· /scope all — clear the filter",
        "src_set": "filter: {list} — searching these sources only",
        "src_cleared": "source filter cleared: searching the whole base",
        "src_clear_hint": "clear: /scope all",
        "src_unknown": "unknown source “{arg}”. Codes: {list}",
        "mode_title": "Answer mode",
        "mode_current": "current",
        "mode_ask": "answer synthesis",
        "mode_find": "fragments only",
        "mode_research": "topic research",
        "mode_hint": "switch: /mode find | /mode ask | /mode research — replies to plain text",
        "mode_set": "mode: {mode} — replies to text without a command",
        "mode_unknown": "unknown mode “{arg}”: /mode find, /mode ask or /mode research",
        "mode_research_off": "research mode is disabled in the profile (research.bot or bot.disabled)",
        "ai_state": "AI search in research",
        "ai_on_short": "on",
        "ai_off_short": "off",
        "ai_on": "AI search is on: in research mode the model reads the question itself and " \
                 "names the aspects (usually 2–5) instead of taking the profile list. " \
                 "One-off, without changing the setting: /research ai <question>",
        "ai_off": "AI search is off: plan aspects come from the profile list " \
                  "(research.facets in the base settings)",
        "ai_hint": "/ai — toggle · /ai on | /ai off · one-off: /research ai <question>",
        "ai_unknown": "did not understand “{arg}”: /ai — toggle, /ai on, /ai off",
        "mode_ai_line": "AI search in research: {state} · /ai — toggle",
        "find_nothing": "nothing found",
        "find_hint": "/c N — full fragment · /c SN — source",
        "find_sources": "sources: {list}",
        "find_project": "project: {name}",
        "find_src_empty": "nothing in the selected sources ({list}) — /scope all",
        "find_proj_empty": "nothing in project “{name}” — /project all",
        "chunks_last": "Last result",
        "chunks_hint": "/c N — fragment · /c SN — source · /c N 2600 — continuation",
        "chunks_empty": "nothing to show: ask a question or use /find first, then /c N",
        "chunks_frag": "frag.",
        "chunks_chars": "chars",
    },
}


def help_language() -> str:
    """Язык справки и меню: язык синтеза, а без перевода — английский."""
    code = (config.synth_language() or "ru").strip().lower()
    return code if code in STRINGS else "en"


def strings() -> dict:
    return STRINGS[help_language()]


def admin_contact() -> str:
    """Контакт администратора базы для отказа в доступе — `bot.admin_email`.

    Возвращает « (адрес)» или пустую строку: сообщение остаётся осмысленным,
    даже если адрес в профиле не заполнен.
    """
    email = str(project_config.get("bot.admin_email") or "").strip()
    return f" ({email})" if email else ""


# ── реестр команд: единственное место, где описано, что бот умеет ───────────
# key        — ключ для project.yaml → bot.commands / bot.disabled;
# names      — как команду можно набрать (русские синонимы сведены aliases.py);
# line/line_en — строка в /help и /start на языке синтеза;
# menu/menu_en — (команда, описание) для меню Telegram; None — не в меню;
# owner_only — служебная команда: в меню владельца есть, в общем меню нет.
# Новая команда добавляется здесь и попадает в справку и меню сама.
COMMANDS: list[dict] = [
    {"key": "start", "names": ("start",),
     "menu": ("start", "Начать: что умеет бот"),
     "menu_en": ("start", "Start over: what the bot can do"),
     "line": "/start — начать заново: эта же справка",
     "line_en": "/start — start over: same help"},
    {"key": "help", "names": ("help",),
     "menu": ("help", "Все команды бота"),
     "menu_en": ("help", "All bot commands"),
     "line": "/help — эта справка",
     "line_en": "/help — this help"},
    {"key": "ask", "names": ("ask",),
     "menu": ("ask", "Ответ по базе с цитатами и страницами"),
     "menu_en": ("ask", "Answer from the base with citations"),
     "line": "/ask <вопрос> — ответ по материалам проекта с источниками",
     "line_en": "/ask <question> — answer from the project materials with sources"},
    {"key": "research", "names": ("research",),
     "menu": ("research", "Исследование: план, поиск по аспектам, ответ"),
     "menu_en": ("research", "Research: plan, multi-aspect search, answer"),
     "line": "/research <вопрос> — исследование темы: план из нескольких запросов, "
             "ответ по разделам и что в базе не нашлось",
     "line_en": "/research <question> — research a topic: a multi-query plan, "
                "a sectioned answer and what the base lacks"},
    {"key": "find", "names": ("find",),
     "menu": ("find", "Найденные фрагменты без синтеза ответа"),
     "menu_en": ("find", "Matching fragments, no synthesis"),
     "line": "/find <слова> — только фрагменты, без синтеза ответа",
     "line_en": "/find <words> — fragments only, no synthesized answer"},
    {"key": "mode", "names": ("mode",),
     "menu": ("mode", "Режим ответа: синтез, фрагменты или исследование"),
     "menu_en": ("mode", "Answer mode: synthesis, fragments or research"),
     "line": "/mode — режим ответа на текст: /mode поиск | /mode синтез | /mode исследование",
     "line_en": "/mode — reply mode for plain text: /mode find | /mode ask | /mode research"},
    {"key": "ai", "names": ("ai", "ии", "иипоиск"),
     "menu": ("ai", "ИИ-поиск: аспекты исследования по смыслу вопроса"),
     "menu_en": ("ai", "AI search: research aspects from the question itself"),
     "line": "/ai — ИИ-поиск в исследовании: аспекты определяет модель по смыслу вопроса "
             "(вкл/выкл: /ai вкл, /ai выкл; разово: /research ai <вопрос>)",
     "line_en": "/ai — AI search in research: the model names the aspects itself "
                "(on/off: /ai on, /ai off; one-off: /research ai <question>)"},
    {"key": "project", "names": ("project",),
     "menu": ("project", "Проект базы: выбрать или снять"),
     "menu_en": ("project", "Knowledge-base project: select or clear"),
     "line": "/project — проект базы: /project Design, /project всё (доступные — по правам)",
     "line_en": "/project — base project: /project Design, /project all (permissions apply)"},
    {"key": "scope", "names": ("scope",),
     "menu": ("scope", "Фильтр по источникам: выбрать или снять"),
     "menu_en": ("scope", "Filter by source: select or clear"),
     "line": "/scope — фильтр по источникам: список, /scope e05_03, /scope всё",
     "line_en": "/scope — filter by source: list, /scope e05_03, /scope all"},
    {"key": "c", "names": ("c", "chunk"),
     "menu": ("c", "Полный текст фрагмента из выдачи"),
     "menu_en": ("c", "Full text of a found fragment"),
     "line": "/c <номер> — полный текст фрагмента из последней выдачи "
             "(/c S1 — всех фрагментов источника)",
     "line_en": "/c <number> — full text of a fragment from the last result "
                "(/c S1 — all fragments of a source)"},
    {"key": "fr", "names": ("fr",),
     "menu": ("fr", "Карточка требования по коду"),
     "menu_en": ("fr", "Requirement card by code"),
     "line": "/fr <код> — карточка требования: ФТ, ФР, ЧТЗ и обсуждения, напр. /fr ЗКП37",
     "line_en": "/fr <code> — requirement card: spec, requirement and discussions, e.g. /fr ZKP37"},
    {"key": "where", "names": ("where", "attr"),
     "menu": ("where", "Где элемент в интерфейсе (по коду)"),
     "menu_en": ("where", "Where an element lives in the UI"),
     "line": "/where <код> — где элемент в интерфейсе: раздел, путь в меню",
     "line_en": "/where <code> — where an element lives in the UI: section, menu path"},
    {"key": "obj", "names": ("obj",),
     "menu": ("obj", "Объекты, затронутые доработкой"),
     "menu_en": ("obj", "Objects affected by a change"),
     "line": "/obj <код> — объекты, затронутые доработкой (по коду ФР)",
     "line_en": "/obj <code> — objects affected by a change (by requirement code)"},
    {"key": "tasks", "names": ("tasks",),
     "menu": ("tasks", "Открытые поручения"),
     "menu_en": ("tasks", "Open action items"),
     "line": "/tasks — открытые поручения",
     "line_en": "/tasks — open action items"},
    {"key": "digest", "names": ("digest",),
     "menu": ("digest", "Сводка за неделю"),
     "menu_en": ("digest", "Weekly digest"),
     "line": "/digest — сводка за неделю",
     "line_en": "/digest — weekly digest"},
    {"key": "language", "names": ("language", "lang"),
     "menu": ("language", "Язык ответа и цитат"),
     "menu_en": ("language", "Answer and citation language"),
     "line": "/language — язык ответа и цитат: /language en, /language цитаты en",
     "line_en": "/language — answer and citation language: /language en, "
                "/language citations en"},
    {"key": "stats", "names": ("stats",), "owner_only": True,
     "menu": ("stats", "Покрытие базы (только владельцу)"),
     "menu_en": ("stats", "Base coverage (owner only)"),
     "line": "/stats — покрытие базы (только владельцу)",
     "line_en": "/stats — knowledge-base coverage (owner only)"},
    {"key": "usage", "names": ("usage",), "owner_only": True,
     "menu": ("usage", "Расход на ИИ (только владельцу)"),
     "menu_en": ("usage", "AI spend by user (owner only)"),
     "line": "/usage [дней] — расход на ИИ по авторам (только владельцу)",
     "line_en": "/usage [days] — AI spend by user (owner only)"},
    {"key": "id", "names": ("id",),
     "menu": ("id", "Мой user_id; /id N — фрагмент из ответа"),
     "menu_en": ("id", "My user_id; /id N — fragment from an answer"),
     "line": "/id — ваш user_id и chat_id (для настройки доступа); "
             "/id 8652 — фрагмент по номеру из ответа",
     "line_en": "/id — your user_id and chat_id (for access setup); "
                "/id 8652 — a fragment by the number printed in an answer"},
]


def enabled_commands() -> set[str]:
    """Состав команд из профиля: `bot.commands` (белый список) и `bot.disabled`.

    Ни одного из ключей нет — включены все команды: база, которой нечего скрывать,
    не должна описывать список вручную.
    """
    known = {c["key"] for c in COMMANDS}
    raw = project_config.get("bot.commands")
    disabled = project_config.get("bot.disabled") or []
    keys = known
    if isinstance(raw, (list, tuple)) and raw:
        keys = {str(x).strip() for x in raw} & known
    keys = keys - {str(x).strip() for x in disabled if str(x).strip()}
    # отдельный выключатель именно для бота: /research — платная команда (2–3
    # вызова модели), в группе её включают осознанно, независимо от bot.commands
    if not research_mod.bot_enabled():
        keys.discard("research")
    return keys


def command_by_name(name: str) -> dict | None:
    name = (name or "").strip().lower().lstrip("/")
    if "@" in name:                      # «/ask@my_bot» в группе
        name = name.split("@", 1)[0]
    for cmd in COMMANDS:
        if name in cmd["names"]:
            return cmd
    return None


def requested_command(text: str) -> str | None:
    """Ключ команды, если сообщение начинается с /команда, иначе None."""
    m = re.match(r"^/([A-Za-zА-Яа-яЁё_]+)", (text or "").strip())
    if not m:
        return None
    cmd = command_by_name(m.group(1))
    return cmd["key"] if cmd else None


def menu_commands(enabled: set[str], owner: bool = False,
                  lang: str | None = None) -> list[dict]:
    """Команды для меню Telegram в порядке реестра, подписи — на языке справки."""
    lang = lang or help_language()
    out = []
    for cmd in COMMANDS:
        if cmd["key"] not in enabled:
            continue
        menu = cmd.get("menu") if lang == "ru" else (cmd.get("menu_en") or cmd.get("menu"))
        if not menu:
            continue
        if cmd.get("owner_only") and not owner:
            continue
        out.append({"command": menu[0], "description": menu[1]})
    return out


def sync_menu(tok: str, allow: dict) -> None:
    """Меню у кнопки «/»: общее — всем, расширенное — владельцам.

    Telegram сам не скрывает команды по правам, поэтому служебные показываем
    только в личном меню владельца (scope=chat). Ошибка меню не мешает работе бота.
    Язык описаний — язык синтеза: после /language меню пересобирается.
    """
    enabled = enabled_commands()
    common = menu_commands(enabled)
    res = api(tok, "setMyCommands", commands=common)
    if res.get("ok"):
        print(f"меню обновлено: команд {len(common)}, язык {help_language()}", flush=True)
    else:
        print(f"меню не обновилось: {res.get('description')}", flush=True)
    full = menu_commands(enabled, owner=True)
    if len(full) == len(common):
        return
    for owner in (allow.get("owners") or []):
        r = api(tok, "setMyCommands", commands=full,
                scope={"type": "chat", "chat_id": owner})
        if not r.get("ok"):
            print(f"меню владельца {owner}: {r.get('description')}", flush=True)


def command_aliases(cmd: dict, latin_only: bool = False) -> list[str]:
    """Дополнительные написания команды: латинские из `names` + русские из aliases.py.

    Один источник — ALIASES: если добавить синоним там, он сразу появится в /help,
    а не разойдётся между справкой и реальным разбором ввода. В английской справке
    русские синонимы не показываем (`latin_only`).
    """
    main = cmd["names"][0]
    out: list[str] = [name for name in cmd["names"][1:] if name != main]
    for alias, target in ALIASES.items():
        if target == f"/{main}" and alias not in out and alias != main:
            if latin_only and not re.fullmatch(r"[A-Za-z0-9_]+", alias):
                continue
            out.append(alias)
    return out


def _help_line(cmd: dict, lang: str = "ru") -> str | None:
    """Строка справки с алиасами: «/ask <вопрос>, /спросить, /вопрос — текст»."""
    line = cmd.get("line") if lang == "ru" else (cmd.get("line_en") or cmd.get("line"))
    if not line and cmd.get("menu"):
        menu = cmd.get("menu") if lang == "ru" else (cmd.get("menu_en") or cmd["menu"])
        line = f"/{menu[0]} — {menu[1]}"
    if not line:
        return None
    extra = command_aliases(cmd, latin_only=(lang != "ru"))
    if not extra:
        return line
    if " — " in line:
        usage, desc = line.split(" — ", 1)
        return ", ".join([usage] + [f"/{a}" for a in extra]) + " — " + desc
    return line + " (" + ", ".join(f"/{a}" for a in extra) + ")"


def _help(owner: bool = False) -> str:
    """Полный список команд этого адресата — на языке синтеза (см. help_language)."""
    lang = help_language()
    st = STRINGS[lang]
    enabled = enabled_commands()
    name = project_config.project_name()
    if lang != "ru":
        # название базы тоже всегда английское: перевод профиля, иначе нейтральное
        name = project_config.get("project.name_en") or st["base_fallback"]
    lines = [st["head"].format(name=name), ""]
    for cmd in COMMANDS:
        if cmd["key"] not in enabled:
            continue
        if cmd.get("owner_only") and not owner:
            continue
        line = _help_line(cmd, lang)
        if line:
            lines.append(line)
    if "ask" in enabled:
        lines += ["", st["text_question"]]
    if "fr" in enabled:
        lines += ["", st["fr_title"]] + list(st["fr_points"])
    if "ask" in enabled:
        lines += ["", st["examples"]] + list(st["example_items"])
    lines += ["", st["footer"]]
    return "\n".join(lines)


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


def research_html(question: str, chat_id: int | None = None, allow: dict | None = None,
                  user_id: int | None = None, ai: bool = False) -> str:
    """`/research` — исследование темы: план, поиск по аспектам, ответ по разделам.

    Отличие от `/ask` в том, что вопрос разбирается на аспекты и по каждому идёт
    отдельный поиск. План и покрытие показываем явно: иначе ответ выглядит как
    обычный, только длиннее, и непонятно, почему часть темы не раскрыта.

    `ai=True` — «ИИ-поиск» (`/research ai …` или включённый `/ai`): аспекты называет
    модель по смыслу вопроса, список `research.facets` не используется.
    """
    params = search_params(chat_id, allow, user_id)
    try:
        result = research_mod.run(
            question, k=6, lang=config.synth_language(), ai=ai,
            synth_hint="Ответ дай компактно: до 20 строк, разделы — по аспектам плана.",
            **params)
    except Exception as exc:                       # noqa: BLE001 — сеть/ключ/режим выключен
        return esc(f"исследование не удалось: {type(exc).__name__}: {exc}")
    remember(chat_id, result.get("hits"), result.get("groups"), question)

    plan = result.get("plan") or {}
    blocks = ["<b>Исследование" + (" · ИИ-поиск" if ai else "") + "</b>"]
    subs = plan.get("subqueries") or []
    if subs:
        blocks.append(esc(f"план: {len(subs)} аспект.") + "\n" + "\n".join(
            f"{i}. {esc(s.get('aspect') or 'аспект')} — «{esc(s.get('q') or '')}»"
            for i, s in enumerate(subs, 1)))
    if plan.get("reason"):
        blocks.append(esc(f"({plan['reason']})"))
    coverage = result.get("coverage") or []
    if coverage:
        if result.get("partial"):
            blocks.append(esc(research_mod.format_coverage(
                coverage, result.get("aspects_ok"), result.get("aspects_total"))))
        else:
            blocks.append(esc(f"покрытие: все {len(coverage)} аспектов — материалы есть"))
    if result.get("answer"):
        groups = result.get("groups") or []
        blocks.append(cite_links(
            ref_links.linkify_answer(esc(result["answer"]), groups, html=True), groups))
    groups = result.get("groups") or []
    if groups and result.get("found", True):
        blocks.append(format_sources(groups,
                                     mentioned_indices(groups, result.get("answer") or "")))
    tail = metrics(result)
    if tail:
        blocks.append(tail)
    return trim("\n\n".join(filter(None, blocks)))


def answer_html(result: dict) -> str:
    groups = result.get("groups") or []
    # имя документа в тексте ответа — ссылка на первоисточник из книги-реестра
    # (текст уже экранирован: подстановка идёт тегами <a>, а не разметкой)
    text = ref_links.linkify_answer(esc(result["answer"].strip()), groups, html=True)
    # каждая метка [Sn] в ответе — ссылка на источник, даже если url у него нет
    text = cite_links(text, groups)
    blocks = [text]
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
           user_id: int | None = None, allow: dict | None = None) -> str:
    text = apply_alias(text.strip())
    low = text.lower()
    enabled = enabled_commands()
    cmd_key = requested_command(text)
    # /help и /start остаются всегда: иначе выключенная команда превращает бота
    # в молчащий ящик — пользователю негде узнать, что осталось
    if cmd_key and cmd_key not in enabled and cmd_key not in ("start", "help"):
        available = ", ".join(
            "/" + c["menu"][0] for c in COMMANDS
            if c["key"] in enabled and c.get("menu") and (owner or not c.get("owner_only")))
        return esc(f"Команда /{cmd_key} в этой базе отключена.\nДоступно: {available}")
    if cmd_key is None and not text.startswith("/"):
        # свободный текст обслуживает режим чата: синтез (/ask), фрагменты (/find)
        # или исследование (/research)
        mode = chat_state(chat_id).get("mode") or "ask"
        if mode == "research" and "research" not in enabled:
            mode = "ask"                    # режим выключили в профиле — отвечаем синтезом
        need = mode if mode in ("find", "research") else "ask"
        if need not in enabled:
            return esc(f"Режим «{_mode_label(need)}» в этой базе отключён — /mode.\n\n"
                       + _help(owner))
    if low in ("/start", "/help", "start", "помощь") or low.startswith("/start "):
        return esc(_help(owner))
    if low.startswith("/id") or low.startswith("/кто"):
        # с аргументом-номером — фрагмент по ссылке из ответа (`[S5] /id 8652`),
        # без аргумента — прежнее: chat_id и user_id для настройки доступа
        rest = text.split(maxsplit=1)[1].strip() if " " in text else ""
        parts = rest.split()
        num_text = re.sub(r"\D", "", parts[0]) if parts else ""
        if num_text:
            offset = 0
            if len(parts) > 1:
                off = re.sub(r"\D", "", parts[1])
                offset = max(0, int(off)) if off else 0
            return chunk_by_id_html(int(num_text), offset)
        return esc(f"chat_id: {chat_id}\nuser_id: {user_id}")
    if low == "/project" or low.startswith(("/project ", "/проект")):
        rest = text.split(maxsplit=1)[1].strip() if " " in text else ""
        return project_html(chat_id, rest, allow, user_id)
    if low == "/language" or low.startswith(("/language ", "/lang")):
        rest = text.split(maxsplit=1)[1].strip() if " " in text else ""
        return language_html(rest, owner)
    if low == "/mode" or low.startswith(("/mode ", "/режим")):
        rest = text.split(maxsplit=1)[1].strip() if " " in text else ""
        return mode_html(chat_id, rest)
    if allowed_projects(allow, chat_id, user_id) == []:
        return esc(strings()["proj_no_access"].format(contact=admin_contact()))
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
            return esc("Укажите код: /fr ПРД43 или /fr ТПП03\n" + _help(owner))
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
        return find_html(chat_id, q, allow, user_id)
    elif low == "/scope" or low.startswith(("/scope ", "/срез", "/фильтр", "/только")):
        return sources_html(chat_id, text.split(maxsplit=1)[1].strip() if " " in text else "")
    elif low == "/c" or low.startswith(("/c ", "/chunk", "/текст", "/фрагмент")):
        return chunk_html(chat_id, text.split(maxsplit=1)[1].strip() if " " in text else "")
    elif low.startswith("/research"):
        q = text.split(maxsplit=1)[1].strip() if " " in text else ""
        # «ИИ-поиск» разово: /research ai <вопрос> — состояние чата не меняется
        ai = False
        head, _, rest = q.partition(" ")
        if scopes.norm(head) in ("ai", "ии", "ai поиск", "ии поиск"):
            ai, q = True, rest.strip()
        if not q:
            return esc("Напишите вопрос: /research какие результаты оценки "
                       "предусмотрены программой\n\n"
                       "Режим разбирает вопрос на аспекты, ищет по каждому и "
                       "отвечает по разделам с указанием, чего в базе нет.\n"
                       "Аспекты по смыслу вопроса — /research ai <вопрос> или /ai.")
        return research_html(q, chat_id, allow, user_id, ai=ai)
    elif low == "/ai" or low.startswith(("/ai ", "/ии", "/ai-поиск")):
        return ai_html(chat_id, text.split(maxsplit=1)[1].strip() if " " in text else "")
    elif low.startswith("/ask"):
        q = text[4:].strip() or text
    elif low.startswith("/"):
        return esc("Не знаю такую команду.\n\n" + _help(owner))
    else:
        q = text
        mode = chat_state(chat_id).get("mode") or "ask"
        if mode == "find":
            return find_html(chat_id, q, allow, user_id)
        if mode == "research" and "research" in enabled:
            return research_html(q, chat_id, allow, user_id,
                                 ai=bool(chat_state(chat_id).get("ai_research")))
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
                         **search_params(chat_id, allow, user_id))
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
    sync_menu(tok, allow)
    # каталог источников для /scope: connect+scan ~2 с — греем заранее, не в ответе
    threading.Thread(target=source_catalog, daemon=True).start()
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
                answer = handle(clean, owner=is_owner(allow, user_id),
                                chat_id=chat_id, user_id=user_id, allow=allow)
            except Exception as e:
                answer = esc(f"Ошибка: {type(e).__name__}: {e}")
            finally:
                stop.set()
            log_ask(user, chat, clean, request_kind(clean))
            send(tok, chat_id, answer)
            if requested_command(clean) == "language":
                # меню живёт на стороне Telegram: после смены языка его надо пересобрать
                threading.Thread(target=sync_menu, args=(tok, allow), daemon=True).start()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
