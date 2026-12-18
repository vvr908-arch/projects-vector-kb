# -*- coding: utf-8 -*-
"""Веб-сервер базы знаний: JSON API поверх `kb.service` и статика.

Запуск:
    python -m kb.web                 # http://127.0.0.1:8770 (откроется браузер)
    python -m kb.web --port 8771 --no-browser

Почему stdlib, а не FastAPI: маршрутов полтора десятка, все локальные, а лишний
ASGI-стек — это ещё один способ сломать запуск на машине без интернета.

Потоки: ThreadingHTTPServer обслуживает каждый запрос в своём потоке, поэтому
соединения SQLite открываются внутри вызова (см. `kb.service`) и никогда не делятся
между потоками — иначе sqlite3 бросает `SQLite objects created in a thread…`.
"""
from __future__ import annotations

import argparse
import json
import mimetypes
import os
import queue
import re
import sys
import threading
import time
import traceback
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .. import (analysis as analysis_mod, config, embed, enrich_links, exclusions, jobs,
                overrides, research as research_mod, search, service, setup_check,
                source_ingest, source_registry, store)

STATIC_DIR = Path(__file__).with_name("static")
DEFAULT_PORT = int(os.environ.get("KB_WEB_PORT") or 8770)
ALLOWED_HOSTS = ("127.0.0.1", "localhost", "[::1]")
WARMED = threading.Event()
WARM_INFO: dict = {}
WEB_LOG = config.KB_DIR / "web_service.log"


def _ensure_streams() -> None:
    """Под pythonw.exe (запуск ярлыком без окна) stdout/stderr = None.

    Без этого `print` в main падает, а `BaseHTTPRequestHandler.send_response`
    умирает на `log_message` → браузер получает «Empty reply from server»
    при живом слушающем порте. Тот же приём, что в `kb/bot.py`.
    """
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        WEB_LOG.parent.mkdir(parents=True, exist_ok=True)
        stream = open(WEB_LOG, "a", encoding="utf-8", buffering=1)
    except OSError:
        return
    if sys.stdout is None:
        sys.stdout = stream
    if sys.stderr is None:
        sys.stderr = stream


# --------------------------------------------------------------------------- SSE

def _sse_start(h: BaseHTTPRequestHandler) -> None:
    h._streaming = True          # заголовки ушли: второй ответ в этот сокет писать нельзя
    h.send_response(200)
    h.send_header("Content-Type", "text/event-stream; charset=utf-8")
    h.send_header("Cache-Control", "no-store")
    h.send_header("Transfer-Encoding", "chunked")
    h.end_headers()


def _sse_write(h: BaseHTTPRequestHandler, raw: bytes) -> bool:
    """Записать кусок тела в chunked-поток. False — клиент ушёл, писать некуда.

    Кадр обязан идти в chunked-обёртке: ответ объявлен `Transfer-Encoding: chunked`,
    и голая строка (например, комментарий-keepalive) превращается в «битую длину
    чанка» — клиент рвёт соединение, и в панели это «поток прервался».
    """
    try:
        h.wfile.write(f"{len(raw):X}\r\n".encode())
        h.wfile.write(raw)
        h.wfile.write(b"\r\n")
        h.wfile.flush()
        return True
    except (BrokenPipeError, ConnectionResetError, OSError):
        return False


def _sse_send(h: BaseHTTPRequestHandler, event: str, data) -> bool:
    """Один SSE-кадр. False — клиент ушёл, писать больше некуда."""
    payload = f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, default=str)}\n\n"
    return _sse_write(h, payload.encode("utf-8"))


def _sse_end(h: BaseHTTPRequestHandler) -> None:
    try:
        h.wfile.write(b"0\r\n\r\n")
        h.wfile.flush()
    except OSError:
        pass


def _sse_comment(h: BaseHTTPRequestHandler, text: str = "") -> bool:
    """SSE-комментарий (`: текст`): браузер его игнорирует, а соединение остаётся живым.

    Нужен на время синтеза: между кадром `stage(synth)` и `answer` бывает минута
    тишины, и любая прослойка (антивирус, прокси, таймаут сокета) успевает закрыть
    поток — в панели это выглядит как «поток прервался» при живом сервере.
    """
    return _sse_write(h, f": {text}\n\n".encode("utf-8"))


# --------------------------------------------------------------------------- прогрев

def prewarm() -> None:
    """Греет модель, агрегаты и список документов — чтобы первый клик не ждал.

    Порядок важен: сначала то, что открывается на первом экране (источники, дерево),
    потом эмбеддинги: загрузка ONNX bge-m3 занимает секунды и держит GIL.
    """
    t0 = time.perf_counter()
    steps: dict = {}
    try:
        t = time.perf_counter()
        service.stats()
        steps["stats_ms"] = round((time.perf_counter() - t) * 1000)
        t = time.perf_counter()
        # счётчики источников — сразу по проекту панели: без этого первый экран
        # показывал объём всего корпуса, а дерево раскрывалось уже по проекту
        sources = service.sources(config.DEFAULT_PROJECT or None)
        service.project_list()          # панель спрашивает список проектов на старте (7 с холода)
        steps["sources_ms"] = round((time.perf_counter() - t) * 1000)
        t = time.perf_counter()
        # греём ветки в том виде, в каком их просит панель — с фильтром проекта: кэш
        # ключуется по (источник, проект), и без этого первый клик после перезапуска
        # ждал счётчики проекта по всей базе. Только три самых частых источника:
        # полный обход всех корпусов растягивает старт и сам тормозит первые клики.
        for s in sources[:3]:
            try:
                service.tree(s["source"], limit=100,
                             project=config.DEFAULT_PROJECT or None)
            except Exception:            # noqa: BLE001 — прогрев не критичен
                pass
        steps["tree_ms"] = round((time.perf_counter() - t) * 1000)
        t = time.perf_counter()
        warm = service.warm()
        steps["search_ms"] = round((time.perf_counter() - t) * 1000)
        steps["embed_backend"] = embed.status_light().get("backend")
        steps["warm"] = warm
        steps["ok"] = bool(warm.get("ok"))
    except Exception as exc:                      # noqa: BLE001 — прогрев не должен ронять сервер
        steps["ok"] = False
        steps["error"] = f"{type(exc).__name__}: {exc}"
    steps["total_ms"] = round((time.perf_counter() - t0) * 1000)
    WARM_INFO.clear()
    WARM_INFO.update(steps)
    WARMED.set()


# --------------------------------------------------------------------------- HTTP

class Server(ThreadingHTTPServer):
    """Многопоточный локальный сервер.

    request_queue_size по умолчанию 5: при серии кликов браузер открывает больше
    соединений, очередь переполняется и часть fetch падает с «Failed to fetch».
    """
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 128


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "kb-web/1.0"
    # без этого браузер держит соединение открытым, а серверный поток живёт до его закрытия:
    # на серии клик-запросов потоки копятся и часть fetch падает с «Failed to fetch»
    close_after_response = True

    # ----- служебное
    def log_message(self, fmt, *args):            # noqa: A003
        try:
            sys.stderr.write("[%s] %s\n" % (self.log_date_time_string(), fmt % args))
        except (AttributeError, ValueError, OSError):
            # под pythonw без перенаправленного stderr логирование не должно
            # валить ответ клиенту («Empty reply from server»)
            pass

    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").split(":")[0]
        return host in ALLOWED_HOSTS or host == ""

    def _json(self, obj, status: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.close_connection = True
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _ok(self, data) -> None:
        self._json({"ok": True, "data": data})

    def _err(self, message: str, status: int = 400) -> None:
        self._json({"ok": False, "error": {"message": message}}, status)

    # ----- маршрутизация
    @staticmethod
    def _flag(values) -> bool | None:
        """Трёхзначный флаг из query: пусто — не задан (действует профиль), иначе да/нет."""
        raw = (values or [""])[0]
        if raw == "":
            return None
        return str(raw).strip().lower() in ("1", "true", "on", "yes")

    @staticmethod
    def _search_args(qs) -> dict:
        """Общие параметры поиска: источники, код, период, участник, вложения, чат."""
        att_raw = (qs.get("att") or [""])[0]
        return {
            "k": int((qs.get("k") or ["6"])[0]),
            # лента: страница и режим «шире» (кнопка «искать далее» в панели выдачи)
            "limit": int((qs.get("limit") or ["0"])[0]) or None,
            "offset": int((qs.get("offset") or ["0"])[0] or 0),
            "wider": (qs.get("wider") or [""])[0] in ("1", "true", "on"),
            "sources": qs.get("source") or None,
            "chtz": (qs.get("chtz") or [None])[0],
            "fr": (qs.get("fr") or [None])[0],
            "date_from": (qs.get("from") or [None])[0],
            "date_to": (qs.get("to") or [None])[0],
            "project": (qs.get("project") or [None])[0],
            "author": (qs.get("author") or [None])[0],
            # роль в отборе по имени: author — только свои сообщения, member — участие
            "author_role": (qs.get("role") or [None])[0],
            "has_att": True if att_raw in ("1", "true", "on") else None,
            "doc_id": (qs.get("chat") or [None])[0],
            "section": (qs.get("section") or [None])[0],
            # единый фильтр «подчинённые»: несколько значений chat:/section:/doc:/file:
            "under": qs.get("under") or None,
            # отбор по конкретным документам дерева: «источник\x1fключ документа»
            "docs": qs.get("docs") or None,
        }

    def do_GET(self) -> None:                      # noqa: N802
        if not self._host_ok():
            self._err("доступ только с localhost", 403)
            return
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)
        started = time.perf_counter()
        service.check_generation()      # после пересборки индекса кэш не должен врать
        try:
            if self._library_get(path, qs):
                return
            if path == "/api/health":
                self._ok({**service.health(), "warmed": WARMED.is_set(), "warm": WARM_INFO})
            elif path == "/api/stats":
                self._ok(service.stats())
            elif path == "/api/projects":
                self._ok(service.project_list())
            elif path == "/api/sources":
                # проект обязателен: счётчик узла должен совпадать со списком под ним
                self._ok(service.sources((qs.get("project") or [None])[0]))
            elif path == "/api/chats":
                self._ok(service.chats())
            elif path == "/api/sections":
                self._ok(service.sections(source=(qs.get("source") or [None])[0]))
            elif path == "/api/subitems":
                self._ok(service.subitems(sources=qs.get("source") or None))
            elif path == "/api/authors":
                self._ok(service.authors())
            elif path == "/api/tree":
                self._ok(service.tree(
                    (qs.get("source") or [""])[0],
                    query=(qs.get("q") or [""])[0],
                    limit=int((qs.get("limit") or ["100"])[0]),
                    offset=int((qs.get("offset") or ["0"])[0]),
                    doc_id=(qs.get("doc_id") or [None])[0],
                    project=(qs.get("project") or [None])[0]))
            elif path == "/api/doc":
                self._ok(service.doc_chunks((qs.get("source") or [""])[0],
                                            (qs.get("doc_id") or [""])[0],
                                            file=(qs.get("file") or [None])[0],
                                            project=(qs.get("project") or [None])[0]))
            elif path == "/api/browse":
                self._ok(service.browse(
                    source=qs.get("source") or None,
                    query=(qs.get("q") or [None])[0],
                    date_from=(qs.get("from") or [None])[0],
                    date_to=(qs.get("to") or [None])[0],
                    author=qs.get("author") or None,
                    chat=qs.get("chat") or None,
                    section=qs.get("section") or None,
                    has_att=(qs.get("att") or [None])[0],
                    sort=(qs.get("sort") or ["date"])[0],
                    order=(qs.get("order") or ["asc"])[0],
                    limit=int((qs.get("limit") or ["50"])[0]),
                    offset=int((qs.get("offset") or ["0"])[0]),
                    under=qs.get("under") or None,
                    docs=qs.get("docs") or None))
            elif path == "/api/chunk":
                data = service.chunk(int((qs.get("id") or ["0"])[0]))
                self._ok(data) if data else self._err("фрагмент не найден", 404)
            elif path == "/api/locate":
                # где фрагмент лежит в дереве (корпус-узел + документ): правила ключей
                # дерева знает сервер, а не каждый клиент по-своему
                data = service.locate(int((qs.get("id") or ["0"])[0]))
                self._ok(data) if data else self._err("фрагмент не найден", 404)
            elif path == "/api/neighbors":
                self._ok(service.neighbors(int((qs.get("id") or ["0"])[0])))
            elif path.startswith("/api/fr/"):
                # код требования в пути приходит percent-encoded (кириллица)
                self._ok(service.fr(urllib.parse.unquote(path[len("/api/fr/"):])))
            elif path == "/api/search":
                self._ok(service.find((qs.get("q") or [""])[0], **self._search_args(qs)))
            elif path == "/api/settings/synth":
                # язык синтеза и перевод цитат: текущие значения + варианты для селекта
                self._ok(config.synth_settings())
            elif path == "/api/settings/language":
                # полный набор языковых настроек: языки, шаблоны промпта, фразы
                # отказа, кросс-языковой поиск — для формы «Языки»
                self._ok(config.language_settings())
            elif path == "/api/warm":
                if not WARMED.is_set():
                    prewarm()
                self._ok(WARM_INFO)
            elif path == "/api/ask/stream":
                self._ask_stream(qs)
                return
            elif path == "/api/research/stream":
                self._research_stream(qs)
                return
            elif path == "/api/analysis/screen":
                if self._flag(qs.get("json")):
                    self._analysis_screen_json(qs)
                else:
                    self._analysis_screen(qs)
                return
            elif path == "/api/analysis/stream":
                self._analysis_stream(qs)
                return
            elif path == "/api/settings/analysis":
                self._ok(config.analysis_settings())
            elif path == "/api/analysis/runs":
                self._ok({"runs": analysis_mod.list_runs(40),
                          "cache": analysis_mod.cache_stats()})
            elif path == "/api/analysis/run":
                run_id = (qs.get("id") or [""])[0].strip()
                try:
                    self._ok(analysis_mod.load_run(run_id))
                except FileNotFoundError as exc:
                    self._err(str(exc), 404)
                except ValueError as exc:
                    self._err(str(exc), 400)

            elif path == "/api/research":
                args = self._search_args(qs)
                self._ok(service.research(
                    (qs.get("q") or [""])[0],
                    **{key: args.get(key) for key in self._FIND_KEYS},
                    k=args["k"], plan_only=self._flag(qs.get("plan")),
                    ai_search=self._flag(qs.get("ai")),
                    lang=(qs.get("lang") or [None])[0],
                    translate_quotes=self._flag(qs.get("tq"))))
            elif path == "/api/settings/research":
                self._ok(config.research_settings())
            elif path == "/api/ask":
                self._ok(service.ask((qs.get("q") or [""])[0], **self._search_args(qs),
                                     lang=(qs.get("lang") or [None])[0],
                                     translate_quotes=self._flag(qs.get("tq"))))
            elif path == "/" or path == "/index.html":
                self._static("index.html")
            elif path.startswith("/api/"):
                self._err("неизвестный маршрут: " + path, 404)
            else:
                # любой файл статики: app.css, app.js, chat.js, tree.js, util.js…
                self._static(path.lstrip("/"))
        except BrokenPipeError:
            return
        except Exception as exc:                   # noqa: BLE001 — в браузер уходит текст, не трейс
            self.log_message("ERROR %s: %s", path, exc)
            if getattr(self, "_streaming", False):
                # поток уже открыт: JSON-ответ сюда дописался бы вторым HTTP-ответом
                # в тот же сокет, и браузер вместо ошибки увидел бы «поток прервался»
                print(traceback.format_exc(), file=sys.stderr, flush=True)
                _sse_send(self, "error", {"message": f"{type(exc).__name__}: {exc}"})
                _sse_end(self)
            else:
                self._err(f"{type(exc).__name__}: {exc}", 500)
        finally:
            del started

    def do_POST(self) -> None:                     # noqa: N802
        if not self._host_ok():
            self._err("доступ только с localhost", 403)
            return
        parsed = urllib.parse.urlparse(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        # загрузка файла идёт сырым телом: multipart в stdlib разбирать незачем —
        # имя передаётся заголовком X-KB-Filename (percent-encoded UTF-8)
        if parsed.path.startswith("/api/sources/") and parsed.path.endswith("/files"):
            if length > source_registry.MAX_FILE_BYTES:
                self._err(f"файл больше {source_registry.MAX_FILE_BYTES // (1024 * 1024)} МБ", 413)
                return
            self._upload_file(parsed.path, length)
            return
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw.decode("utf-8") or "{}")
        except UnicodeDecodeError:
            # curl из cp1251-консоли — частая причина: тело приходит не в UTF-8
            self._err("тело запроса не в UTF-8: JSON нужно отправлять в UTF-8", 400)
            return
        except ValueError:
            self._err("тело запроса — не JSON", 400)
            return
        try:
            if self._library_post(parsed.path, body):
                return
            if parsed.path == "/api/settings/language":
                # вся языковая настройка одной формой: сохраняется в project.yaml
                self._ok(config.save_language_settings(body))
            elif parsed.path == "/api/settings/synth":
                # сохранение в project.yaml: настройка должна действовать и вне панели
                lang = body.get("language")
                tq = body.get("translate_citations")
                self._ok(config.save_synth_settings(
                    language=lang if lang is not None else None,
                    translate_citations=None if tq is None else bool(tq)))
            elif parsed.path == "/api/settings/research":
                # лимиты и промпты режима «исследование» — тоже профиль, не код.
                # Кэш ответов сбрасываем: иначе правка промпта не видна до TTL,
                # и выглядит как «настройка не применилась»
                out = config.save_research_settings(body)
                service.reset_cache()
                self._ok(out)
            elif parsed.path == "/api/settings/analysis":
                # режим «анализ»: лимиты, модели, цены и промпты — в project.yaml
                self._ok(config.save_analysis_settings(body))
            elif parsed.path == "/api/analysis/resynth":
                # сводка по сохранённым результатам: платится один вызов модели
                run_id = str(body.get("id") or "").strip()
                if not run_id:
                    self._err("не указан id прогона", 400)
                    return
                try:
                    self._ok(analysis_mod.resynth(run_id, model=body.get("model") or None))
                except FileNotFoundError as exc:
                    self._err(str(exc), 404)
                except ValueError as exc:
                    self._err(str(exc), 400)
                except Exception as exc:          # noqa: BLE001 — текст уйдёт в браузер
                    print(traceback.format_exc(), file=sys.stderr, flush=True)
                    self._err(f"пересборка не удалась: {type(exc).__name__}: {exc}", 500)
            elif parsed.path == "/api/ask":
                self._ok(service.ask(
                    str(body.get("q") or ""),
                    k=int(body.get("k") or 6),
                    sources=body.get("source") or None,
                    chtz=body.get("chtz"),
                    fr=body.get("fr"),
                    date_from=body.get("from"),
                    date_to=body.get("to"),
                    project=body.get("project"),
                    author=body.get("author"),
                    has_att=True if body.get("att") else None,
                    doc_id=body.get("chat"),
                    lang=body.get("lang") or None,
                    translate_quotes=None if body.get("tq") is None
                    else bool(body.get("tq"))))
            else:
                self._err("неизвестный маршрут: " + parsed.path, 404)
        except Exception as exc:                   # noqa: BLE001
            self.log_message("ERROR POST %s: %s", parsed.path, exc)
            self._err(f"{type(exc).__name__}: {exc}", 500)

    # ----- библиотека: источники, файлы, задания, мастер первого запуска
    def _library_get(self, path: str, qs) -> bool:
        """Маршруты этапа 2. True — запрос обработан здесь (ответ уже отправлен)."""
        if path == "/api/sources/registry":
            self._ok({"items": source_registry.overview()})
            return True
        if path == "/api/project/overrides":
            con = store.connect()
            try:
                self._ok({"items": overrides.items(con)})
            finally:
                con.close()
            return True
        if path == "/api/exclusions":
            con = store.connect()
            try:
                self._ok({"items": exclusions.items(con)})
            finally:
                con.close()
            return True
        if path == "/api/jobs":
            self._ok({"items": jobs.list_jobs(), "active": jobs.active()})
            return True
        if path == "/api/setup/state":
            self._ok(setup_check.state())
            return True
        m = re.match(r"^/api/jobs/([^/]+)/stream$", path)
        if m:
            since = int((qs.get("since") or ["0"])[0] or 0)
            self._job_stream(m.group(1), since)
            return True
        m = re.match(r"^/api/jobs/([^/]+)$", path)
        if m:
            job = jobs.get(m.group(1))
            if job is None:
                self._err("задание не найдено", 404)
            else:
                self._ok(job.snapshot(include_events=True))
            return True
        m = re.match(r"^/api/sources/([^/]+)$", path)
        if m and m.group(1) != "registry":
            slug = urllib.parse.unquote(m.group(1))
            item = source_registry.get(slug)
            if item is None:
                self._err(f"источник не найден: {slug}", 404)
                return True
            out = {"item": item, "files": source_registry.disk_files(item),
                   "stats": (source_registry.db_stats().get(slug)
                             or {"chunks": 0, "docs": 0})}
            try:
                out["estimate"] = source_ingest.estimate(slug)
            except Exception:                    # noqa: BLE001 — оценка не критична
                out["estimate"] = {}
            self._ok(out)
            return True
        return False

    def _library_post(self, path: str, body: dict) -> bool:
        body = body or {}
        if path in ("/api/project", "/api/project/reset"):
            con = store.connect()
            try:
                if path.endswith("/reset"):
                    from .. import projects as _projects
                    self._ok(overrides.reset_override(
                        con, body.get("kind"), body.get("key"),
                        project_for=_projects.project_for))
                else:
                    self._ok(overrides.set_override(con, body.get("kind"),
                                                    body.get("key"), body.get("project")))
            finally:
                con.close()
            service.reset_cache()
            return True
        if path == "/api/sources":
            self._ok({"item": source_registry.create(body)})
            return True
        if path == "/api/docs/rename":
            # ручное название документа: пустое title — вернуть автоматическое
            self._ok(service.rename_doc(
                str(body.get("source") or ""), str(body.get("doc_id") or ""),
                str(body.get("title") or ""),
                restore=(str(body.get("restore")) if body.get("restore") else None)))
            return True
        if path in ("/api/exclusions", "/api/exclusions/remove"):
            con = store.connect()
            try:
                if path.endswith("/remove"):
                    n = exclusions.remove(con, body.get("kind"), body.get("key"))
                    self._ok({"removed": n})
                else:
                    self._ok(exclusions.add(con, body.get("kind"), body.get("key"),
                                            body.get("reason") or "",
                                            mode=body.get("mode") or "hide"))
            finally:
                con.close()
            service.reset_cache()
            return True
        if path == "/api/setup/settings":
            self._ok(setup_check.save_settings(body))
            return True
        if path == "/api/setup/probe":
            self._ok(setup_check.probe(model=str(body.get("model") or ""),
                                       api_base=str(body.get("api_base") or ""),
                                       api_key=str(body.get("api_key") or "")))
            return True
        if path == "/api/setup/init-db":
            self._ok(setup_check.init_db())
            return True
        if path == "/api/setup/dismiss":
            self._ok(setup_check.dismiss(bool(body.get("value", True))))
            return True
        if path == "/api/index/build":
            job = jobs.submit("build", "полная сборка индекса",
                              lambda j: source_ingest.full_build(job=j), meta={})
            self._ok({"job": job.snapshot(include_events=False)})
            return True
        if path == "/api/links/enrich":
            job = jobs.submit("links", "ссылки в метаданных фрагментов",
                              lambda j: enrich_links.enrich_all(job=j), meta={})
            self._ok({"job": job.snapshot(include_events=False)})
            return True
        m = re.match(r"^/api/jobs/([^/]+)/cancel$", path)
        if m:
            self._ok({"cancelled": jobs.cancel(m.group(1))})
            return True
        m = re.match(r"^/api/sources/([^/]+)/(update|delete|ingest|drop|sync|files/remove)$", path)
        if not m:
            return False
        slug = urllib.parse.unquote(m.group(1))
        action = m.group(2)
        if action == "update":
            self._ok({"item": source_registry.update(slug, body)})
        elif action == "delete":
            try:
                result = source_ingest.delete_source(
                    slug, drop_index=bool(body.get("drop_index", True)))
            except KeyError as exc:          # повторное удаление не должно давать 500
                self._err(str(exc).strip("'\""), 404)
                return
            self._ok(result)
        elif action == "drop":
            self._ok(source_ingest.drop_source(slug))
        elif action == "files/remove":
            name = str(body.get("name") or "")
            removed = source_registry.remove_file(slug, name)
            job = jobs.submit("ingest", f"чистка «{slug}» после удаления файла",
                              lambda j: source_ingest.ingest(slug, job=j),
                              meta={"slug": slug})
            self._ok({"removed": removed, "job": job.snapshot(include_events=False)})
        else:                                    # ingest | sync
            item = source_registry.require(slug)
            title = f"ингест «{item.get('name') or slug}»"
            job = jobs.submit(
                "ingest", title,
                lambda j: source_ingest.ingest(slug, rebuild=bool(body.get("rebuild")), job=j),
                meta={"slug": slug, "rebuild": bool(body.get("rebuild"))})
            self._ok({"job": job.snapshot(include_events=False)})
        return True

    def _upload_file(self, path: str, length: int) -> None:
        m = re.match(r"^/api/sources/([^/]+)/files$", path)
        if not m:
            self._err("плохой путь загрузки", 400)
            return
        slug = urllib.parse.unquote(m.group(1))
        name = urllib.parse.unquote(self.headers.get("X-KB-Filename") or "")
        if not name:
            self._err("не передано имя файла (заголовок X-KB-Filename)", 400)
            return
        if length <= 0:
            self._err("пустое тело запроса", 400)
            return
        data = self.rfile.read(length)
        try:
            record = source_registry.add_file(slug, name, data)
        except KeyError as exc:
            self._err(str(exc).strip("'\""), 404)
            return
        except ValueError as exc:
            self._err(str(exc), 400)
            return
        self._ok({"file": record, "source": slug})

    def _job_stream(self, job_id: str, since: int = 0) -> None:
        """SSE прогресса задания: пачки событий до финального статуса."""
        job = jobs.get(job_id)
        if job is None:
            self._err("задание не найдено", 404)
            return
        _sse_start(self)
        deadline = time.time() + 1800
        try:
            while True:
                state = job.snapshot(include_events=False)
                events = job.snapshot(include_events=True, since=since).get("events") or []
                for ev in events[:200]:
                    since = max(since, int(ev.get("seq") or 0))
                    if not _sse_send(self, "job", {"state": state, "event": ev}):
                        return
                if state["status"] in ("done", "error", "cancelled") and not events:
                    _sse_send(self, "final", state)
                    break
                if time.time() > deadline:
                    break
                time.sleep(0.35)
        except (BrokenPipeError, ConnectionResetError, OSError):
            return
        _sse_end(self)

    # ----- синтез потоком
    _FIND_KEYS = ("sources", "chtz", "fr", "date_from", "date_to", "project", "author",
                  "has_att", "doc_id", "section", "under", "author_role", "docs")

    def _ask_stream(self, qs) -> None:
        """SSE: stage(search) → hits → stage(synth) → answer → done.

        Любая ошибка после `_sse_start` обязана уйти кадром `error` с текстом причины.
        Обычный JSON-500 здесь недопустим: заголовки уже отправлены, и браузер видит
        не ответ, а оборванный поток — в панели это «поток прервался» без причины.
        """
        question = (qs.get("q") or [""])[0].strip()
        if not question:
            self._err("пустой вопрос", 400)
            return
        args = self._search_args(qs)
        k = args["k"]
        lang = (qs.get("lang") or [None])[0]
        tq = self._flag(qs.get("tq"))

        _sse_start(self)
        t0 = time.perf_counter()
        try:
            if not _sse_send(self, "stage", {"stage": "search"}):
                return
            raw = service.find_raw(question, k=k,
                                   **{key: args.get(key) for key in self._FIND_KEYS})
            t_search = round((time.perf_counter() - t0) * 1000)
            hits = service.hits_payload(raw, question)
            # выдача могла собраться без векторов (нет матрицы / провайдер недоступен):
            # в ленте это должно быть видно, а не выглядеть как полный ответ
            degraded = any(h.get("degraded") for h in raw)
            if not _sse_send(self, "hits", {"hits": hits, "ms": t_search,
                                            "cached": False, "degraded": degraded,
                                            "plan": dict(search.LAST_PLAN)}):
                return
            if not _sse_send(self, "stage", {"stage": "synth", "found": len(raw)}):
                return

            # синтез — в отдельном потоке: пока модель думает, кадры-комментарии
            # держат соединение открытым (на корпусе это десятки секунд)
            box: dict = {}

            def _work() -> None:
                try:
                    box["result"] = service.synthesize(raw, question, lang=lang,
                                                       translate_quotes=tq)
                except BaseException as exc:      # noqa: BLE001 — текст уйдёт в браузер
                    box["error"] = exc
                    box["trace"] = traceback.format_exc()

            worker = threading.Thread(target=_work, name="kb-synth", daemon=True)
            worker.start()
            waited = 0
            while worker.is_alive():
                worker.join(3.0)
                if worker.is_alive():
                    waited += 3
                    if not _sse_comment(self, f"синтез, {waited} с"):
                        return                    # клиент ушёл — работу не ждём
            if "error" in box:
                exc = box["error"]
                print(box.get("trace") or "", file=sys.stderr, flush=True)
                _sse_send(self, "error", {"message": f"синтез не удался: "
                                                      f"{type(exc).__name__}: {exc}"})
                _sse_end(self)
                return
            result = box.get("result") or {}
            result["total_ms"] = round((time.perf_counter() - t0) * 1000)
            result["degraded"] = degraded
            if _sse_send(self, "answer", result):
                _sse_send(self, "done", {"ms": result["total_ms"]})
        except (BrokenPipeError, ConnectionResetError):
            return                                # браузер закрыл вкладку — это не ошибка
        except Exception as exc:                  # noqa: BLE001
            print(traceback.format_exc(), file=sys.stderr, flush=True)
            _sse_send(self, "error", {"message": f"{type(exc).__name__}: {exc}"})
        _sse_end(self)

    def _research_stream(self, qs) -> None:
        """SSE исследования: stage → plan → progress → hits → stage(synth) → answer → done.

        Работа идёт в отдельном потоке и общается с главным через очередь: писать
        в сокет из двух потоков нельзя — кадры перемешаются. Фоновый поток кладёт
        события, главный их отправляет и держит соединение комментариями, пока
        модель думает (иначе поток закрывает антивирус/прокси/таймаут сокета).
        """
        question = (qs.get("q") or [""])[0].strip()
        if not question:
            self._err("пустой вопрос", 400)
            return
        if not research_mod.enabled():
            self._err("режим «исследование» выключен в профиле (research.enabled)", 400)
            return
        args = self._search_args(qs)
        plan_only = self._flag(qs.get("plan"))
        ai_search = self._flag(qs.get("ai"))
        lang = (qs.get("lang") or [None])[0]
        tq = self._flag(qs.get("tq"))

        _sse_start(self)
        t0 = time.perf_counter()
        try:
            events: queue.Queue = queue.Queue()
            box: dict = {}

            def _emit(name: str, payload: dict) -> None:
                events.put((name, payload))

            def _work() -> None:
                try:
                    box["result"] = service.research(
                        question, **{key: args.get(key) for key in self._FIND_KEYS},
                        k=args["k"], plan_only=plan_only, lang=lang,
                        translate_quotes=tq, ai_search=ai_search, emit=_emit)
                except BaseException as exc:      # noqa: BLE001 — текст уйдёт в браузер
                    box["error"] = exc
                    box["trace"] = traceback.format_exc()
                finally:
                    events.put(("__end__", {}))

            worker = threading.Thread(target=_work, name="kb-research", daemon=True)
            worker.start()
            waited = 0
            while True:
                try:
                    name, payload = events.get(timeout=2.0)
                except queue.Empty:
                    waited += 2
                    if not _sse_comment(self, f"исследование, {waited} с"):
                        return                    # клиент ушёл — работу не ждём
                    continue
                waited = 0
                if name == "__end__":
                    break
                if not _sse_send(self, name, payload):
                    return
            if "error" in box:
                exc = box["error"]
                print(box.get("trace") or "", file=sys.stderr, flush=True)
                _sse_send(self, "error", {"message": f"исследование не удалось: "
                                                      f"{type(exc).__name__}: {exc}"})
                _sse_end(self)
                return
            result = box.get("result") or {}
            result["total_ms"] = round((time.perf_counter() - t0) * 1000)
            if result.get("plan_only"):
                _sse_send(self, "done", {"ms": result["total_ms"], "plan_only": True})
            elif _sse_send(self, "answer", result):
                _sse_send(self, "done", {"ms": result["total_ms"]})
        except (BrokenPipeError, ConnectionResetError):
            return                                # браузер закрыл вкладку — это не ошибка
        except Exception as exc:                  # noqa: BLE001
            print(traceback.format_exc(), file=sys.stderr, flush=True)
            _sse_send(self, "error", {"message": f"{type(exc).__name__}: {exc}"})
        _sse_end(self)

    # ----- режим «Анализ»: отдельный скрининг и отдельный анализ отбора

    @staticmethod
    def _screen_payload(question: str, plan: dict) -> dict:
        """Ответ скрининга для панели: документы отбора + смета следующего шага."""
        docs = [{"key": f"{doc.get('source')}\x1f{doc.get('doc_id')}",
                 "source": doc.get("source"), "doc_id": doc.get("doc_id"),
                 "title": doc.get("title"), "sections": doc.get("sections") or [],
                 "hits": doc.get("hits"), "best_cos": doc.get("best_cos"),
                 "chars": doc.get("chars")}
                for doc in plan.get("docs") or []]
        return {"question": question, "docs": docs, "estimate": plan.get("estimate") or {},
                "by_source": plan.get("by_source") or {},
                "candidates": plan.get("candidates"), "searches": plan.get("searches"),
                "dropped": plan.get("dropped_below_threshold"),
                "elapsed": plan.get("elapsed"), "failed": plan.get("failed") or [],
                "threshold": plan.get("threshold")}

    def _analysis_screen_json(self, qs) -> None:
        """Тот же скрининг без потока (`?json=1`): один JSON-ответ — для скриптов."""
        question = (qs.get("q") or [""])[0].strip()
        if not question:
            self._err("пустой запрос", 400)
            return
        if not analysis_mod.enabled():
            self._err("режим «анализ» выключен в профиле (analysis.enabled)", 400)
            return
        args = self._search_args(qs)
        top = (qs.get("top") or [None])[0]
        try:
            plan = analysis_mod.screen(
                question, top_docs=int(top) if top else None,
                **{key: args.get(key) for key in self._FIND_KEYS})
        except Exception as exc:                   # noqa: BLE001 — текст уйдёт в браузер
            print(traceback.format_exc(), file=sys.stderr, flush=True)
            self._err(f"скрининг не удался: {type(exc).__name__}: {exc}", 500)
            return
        self._ok(self._screen_payload(question, plan))

    def _analysis_screen(self, qs) -> None:
        """Шаг 1 кнопкой «Заполнить фильтр по запросу»: поток SSE, в конце — отбор и смета.

        Кадры: stage → progress (какой источник ищется, сколько найдено) → answer
        (документы + смета) → done. Скрининг идёт в отдельном потоке и кладёт события
        в очередь: писать в сокет из двух потоков нельзя — кадры перемешаются.
        """
        question = (qs.get("q") or [""])[0].strip()
        if not question:
            self._err("пустой запрос", 400)
            return
        if not analysis_mod.enabled():
            self._err("режим «анализ» выключен в профиле (analysis.enabled)", 400)
            return
        args = self._search_args(qs)
        top = (qs.get("top") or [None])[0]

        _sse_start(self)
        t0 = time.perf_counter()
        try:
            events: queue.Queue = queue.Queue()
            box: dict = {}

            def _emit(name: str, payload: dict) -> None:
                events.put((name, payload))

            def _work() -> None:
                try:
                    box["plan"] = analysis_mod.screen(
                        question, top_docs=int(top) if top else None, emit=_emit,
                        **{key: args.get(key) for key in self._FIND_KEYS})
                except BaseException as exc:       # noqa: BLE001 — текст уйдёт в браузер
                    box["error"] = exc
                    box["trace"] = traceback.format_exc()
                finally:
                    events.put(("__end__", {}))

            worker = threading.Thread(target=_work, name="kb-screen", daemon=True)
            worker.start()
            waited = 0
            while True:
                try:
                    name, payload = events.get(timeout=2.0)
                except queue.Empty:
                    waited += 2
                    if not _sse_comment(self, f"скрининг, {waited} с"):
                        return                    # клиент ушёл — работу не ждём
                    continue
                waited = 0
                if name == "__end__":
                    break
                if name == "plan":
                    _sse_send(self, "answer", self._screen_payload(question, payload))
                    continue
                if not _sse_send(self, name, payload):
                    return
            if "error" in box:
                exc = box["error"]
                print(box.get("trace") or "", file=sys.stderr, flush=True)
                _sse_send(self, "error", {"message": f"скрининг не удался: "
                                                      f"{type(exc).__name__}: {exc}"})
            elif "plan" not in box:
                _sse_send(self, "error", {"message": "скрининг завершился без плана"})
            else:
                _sse_send(self, "done", {"ms": round((time.perf_counter() - t0) * 1000)})
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:                   # noqa: BLE001
            print(traceback.format_exc(), file=sys.stderr, flush=True)
            _sse_send(self, "error", {"message": f"{type(exc).__name__}: {exc}"})
        _sse_end(self)

    def _analysis_stream(self, qs) -> None:
        """Шаг 2 кнопкой «Анализ подобранных документов»: SSE по документам из отбора.

        Если пришли `docs` (пары «источник ␟ ключ» из фильтра панели) — скрининга нет
        вовсе: анализируется ровно то, что пользователь оставил в фильтре. Без `docs`
        режим сам делает скрининг по запросу (CLI и бот работают так).
        """
        question = (qs.get("q") or [""])[0].strip()
        if not question:
            self._err("пустой запрос", 400)
            return
        if not analysis_mod.enabled():
            self._err("режим «анализ» выключен в профиле (analysis.enabled)", 400)
            return
        args = self._search_args(qs)
        doc_keys = [d for d in (qs.get("docs") or []) if d.strip()]
        parallel = (qs.get("parallel") or [None])[0]
        aspects = [a for a in (qs.get("aspects") or []) if a.strip()]

        _sse_start(self)
        t0 = time.perf_counter()
        try:
            events: queue.Queue = queue.Queue()
            box: dict = {}

            def _emit(name: str, payload: dict) -> None:
                events.put((name, payload))

            def _work() -> None:
                try:
                    plan = (analysis_mod.plan_from_docs(question, doc_keys, emit=_emit)
                            if doc_keys else None)
                    box["result"] = analysis_mod.run(
                        question, plan=plan, emit=_emit,
                        parallelism=int(parallel) if parallel else None,
                        aspects=aspects or None,
                        **{key: args.get(key) for key in self._FIND_KEYS})
                except BaseException as exc:       # noqa: BLE001 — текст уйдёт в браузер
                    box["error"] = exc
                    box["trace"] = traceback.format_exc()
                finally:
                    events.put(("__end__", {}))

            worker = threading.Thread(target=_work, name="kb-analysis", daemon=True)
            worker.start()
            waited = 0
            while True:
                try:
                    name, payload = events.get(timeout=2.0)
                except queue.Empty:
                    waited += 2
                    if not _sse_comment(self, f"анализ, {waited} с"):
                        return                    # клиент ушёл — работу не ждём
                    continue
                waited = 0
                if name == "__end__":
                    break
                if not _sse_send(self, name, payload):
                    return
            if "error" in box:
                exc = box["error"]
                print(box.get("trace") or "", file=sys.stderr, flush=True)
                _sse_send(self, "error", {"message": f"анализ не удался: "
                                                     f"{type(exc).__name__}: {exc}"})
                _sse_end(self)
                return
            result = box.get("result") or {}
            result["total_ms"] = round((time.perf_counter() - t0) * 1000)
            if _sse_send(self, "answer", result):
                _sse_send(self, "done", {"ms": result["total_ms"]})
        except (BrokenPipeError, ConnectionResetError):
            return                                # браузер закрыл вкладку — это не ошибка
        except Exception as exc:                  # noqa: BLE001
            print(traceback.format_exc(), file=sys.stderr, flush=True)
            _sse_send(self, "error", {"message": f"{type(exc).__name__}: {exc}"})
        _sse_end(self)

    def _static(self, rel: str) -> None:
        name = rel.split("?")[0].lstrip("/")
        if not name or ".." in name:
            self._err("плохой путь", 400)
            return
        file = STATIC_DIR / name
        if not file.is_file():
            self._err("файл не найден: " + name, 404)
            return
        body = file.read_bytes()
        ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "image/svg+xml"):
            ctype += "; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store, must-revalidate")
        self.send_header("Connection", "close")
        self.close_connection = True
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass


# --------------------------------------------------------------------------- запуск

def main(argv=None) -> int:
    _ensure_streams()                             # pythonw: stderr = None (см. выше)
    ap = argparse.ArgumentParser(prog="kb.web", description="GUI базы знаний проекта")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--no-warm", action="store_true", help="не прогревать модель и агрегаты")
    args = ap.parse_args(argv)

    if not config.DB_PATH.exists():
        # Не выходим: пустая база — это первый запуск, его ведёт мастер в интерфейсе.
        # Схему создаём сразу, иначе первые же запросы дерева упадут на «no such table».
        info = setup_check.init_db()
        print(f"kb.web: индекса нет — создана пустая база {info['db']} "
              f"({info['size_mb']} МБ). Сборка — через мастер в интерфейсе "
              f"или python -m kb.cli build", flush=True)

    srv = Server((args.host, args.port), Handler)
    url = f"http://{args.host}:{args.port}/"
    print(f"kb.web: {url}", flush=True)

    if args.no_warm:
        WARMED.set()
    else:
        threading.Thread(target=prewarm, name="prewarm", daemon=True).start()

    if not args.no_browser:
        threading.Timer(0.7, lambda: webbrowser.open(url)).start()

    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nkb.web: остановлен", flush=True)
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
