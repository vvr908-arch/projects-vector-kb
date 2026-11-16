# -*- coding: utf-8 -*-
"""Ингест Confluence: страницы пространства + ссылки на вложения (файлы не скачиваются).

Настройка — профиль проекта (`project.yaml`, секция `sources.confluence`):
    sources:
      confluence:
        base_url: https://confluence.example.ru
        space: PROJ                  # или spaces: [PROJ, ARCH]
        verify_ssl: false
        auth: bearer                 # bearer (PAT) | basic (Cloud: email + token)
        token_env: CONFLUENCE_TOKEN
        email_env: CONFLUENCE_EMAIL  # только для auth: basic
        rest_prefix: /rest/api       # Cloud: /wiki/rest/api

Токен берётся из окружения/.env проекта (`project_config.secret`), а не из кода.

Пишет JSONL: <data>/raw/confluence/<space>.jsonl
Запуск: python -m kb.ingest_confluence [--limit N] [--space KEY]
"""
from __future__ import annotations

import argparse
import base64
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import requests
import urllib3

from . import config, project_config

urllib3.disable_warnings()

TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")


def plain(html: str) -> str:
    """Разметка страницы в плоский текст."""
    return WS_RE.sub(" ", TAG_RE.sub(" ", html or "")).strip()


def _legacy_token(conf: dict) -> str:
    """Совместимость с Windows creds.dat: DPAPI-расшифровка через PowerShell."""
    path = Path(str(conf.get("legacy_creds") or "").replace("%LOCALAPPDATA%",
                __import__("os").environ.get("LOCALAPPDATA", "")).replace("%USERPROFILE%",
                __import__("os").environ.get("USERPROFILE", ""))).expanduser()
    if not path or not path.exists() or not shutil.which("powershell"):
        return ""
    field = conf.get("legacy_field") or "CONFLUENCE_PERSONAL_TOKEN"
    ps = (f"$enc = Get-Content '{path}' -Raw | ConvertFrom-Json; "
          f"$sec = $enc.{field} | ConvertTo-SecureString; "
          f"[Runtime.InteropServices.Marshal]::PtrToStringAuto("
          f"[Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec))")
    out = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                         capture_output=True, text=True, timeout=60)
    return (out.stdout or "").strip()


def auth_headers(conf: dict) -> dict:
    """Заголовки авторизации: bearer (PAT) или basic (Cloud: email + API-токен)."""
    token_env = conf.get("token_env") or "CONFLUENCE_TOKEN"
    token = project_config.secret(token_env)
    if not token:
        token = _legacy_token(conf)
    if not token:
        raise SystemExit(
            f"нет токена Confluence: задайте {token_env} в окружении или "
            f"{config.BASE}/.env (либо legacy_creds в профиле)")
    if (conf.get("auth") or "bearer").lower() == "basic":
        email = project_config.secret(conf.get("email_env") or "CONFLUENCE_EMAIL")
        if not email:
            raise SystemExit("auth: basic требует CONFLUENCE_EMAIL (email_env в профиле)")
        raw = f"{email}:{token}".encode("utf-8")
        return {"Authorization": "Basic " + base64.b64encode(raw).decode(),
                "Accept": "application/json"}
    return {"Authorization": f"Bearer {token}", "Accept": "application/json"}


def spaces_from(conf: dict, override: str = "") -> list[str]:
    if override:
        return [s.strip() for s in override.split(",") if s.strip()]
    many = conf.get("spaces") or []
    if many:
        return [str(s) for s in many]
    one = conf.get("space") or ""
    return [one] if one else []


def fetch_space(s: requests.Session, api: str, space: str, limit: int = 0) -> list[dict]:
    pages, start = [], 0
    while True:
        r = s.get(f"{api}/content", timeout=90,
                  params={"spaceKey": space, "type": "page", "limit": 100, "start": start,
                          "expand": "body.storage,version,ancestors"})
        if not r.ok:
            print(f"  ошибка списка страниц: {r.status_code} {r.text[:200]}", flush=True)
            break
        batch = r.json().get("results", [])
        pages.extend(batch)
        if len(batch) < 100 or (limit and len(pages) >= limit):
            break
        start += 100
    return pages[:limit] if limit else pages


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="ingest_confluence")
    ap.add_argument("--limit", type=int, default=0, help="страниц на пространство (0 — все)")
    ap.add_argument("--space", default="", help="переопределить пространство(а) через запятую")
    ap.add_argument("--out-dir", default="")
    args = ap.parse_args(argv)

    conf = project_config.source("confluence")
    base = (conf.get("base_url") or "").rstrip("/")
    if not base:
        raise SystemExit("в профиле не задан sources.confluence.base_url")
    api = base + (conf.get("rest_prefix") or "/rest/api")
    spaces = spaces_from(conf, args.space)
    if not spaces:
        raise SystemExit("в профиле не задан sources.confluence.space (или spaces)")

    s = requests.Session()
    s.verify = bool(conf.get("verify_ssl", True))
    s.headers.update(auth_headers(conf))

    out_dir = Path(args.out_dir) if args.out_dir else config.RAW_DIR / "confluence"
    out_dir.mkdir(parents=True, exist_ok=True)
    written_total = 0

    for space in spaces:
        pages = fetch_space(s, api, space, args.limit)
        print(f"[{space}] страниц получено: {len(pages)}", flush=True)
        out_path = out_dir / f"{space}.jsonl"
        written = 0
        with out_path.open("w", encoding="utf-8") as f:
            for p in pages:
                pid = p["id"]
                html = ((p.get("body") or {}).get("storage") or {}).get("value") or ""
                atts = []
                try:
                    ra = s.get(f"{api}/content/{pid}/child/attachment", timeout=60,
                               params={"limit": 200})
                    for a in ra.json().get("results", []):
                        ext = a.get("extensions") or {}
                        download = ((a.get("_links") or {}).get("download") or "")
                        atts.append({
                            "title": a.get("title"),
                            "size": ext.get("fileSize"),
                            "media_type": ext.get("mediaType"),
                            "url": (base + download) if download else None,
                            "attachment_id": a.get("id"),
                        })
                except Exception as e:
                    print(f"  вложения {pid}: {type(e).__name__}: {e}", flush=True)

                rec = {
                    "page_id": pid,
                    "title": p.get("title"),
                    "space": space,
                    "url": base + ((p.get("_links") or {}).get("webui") or ""),
                    "version": (p.get("version") or {}).get("number"),
                    "updated": (p.get("version") or {}).get("when"),
                    "author": ((p.get("version") or {}).get("by") or {}).get("displayName"),
                    "ancestors": [a.get("title") for a in (p.get("ancestors") or [])][-3:],
                    "text": plain(html),
                    "html_chars": len(html),
                    "attachments": atts,
                }
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                written += 1
                if written % 50 == 0:
                    f.flush()
                    print(f"  {written} страниц...", flush=True)

        size = out_path.stat().st_size if out_path.exists() else 0
        print(f"[{space}] записано {written} страниц -> {out_path} ({size / 1e6:.1f} МБ)",
              flush=True)
        written_total += written

    if not written_total:
        print("ничего не записано: проверьте space, права токена и base_url", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
