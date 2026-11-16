"""Выгрузка EWS ItemId для писем, уже лежащих в raw/mail/*.jsonl.

Зачем: прямая ссылка на письмо в OWA строится из EWS ItemId (`kb/mail_url.py`), но в
выгрузке от августа поля `entry_id` не было — все ссылки деградировали до поиска по теме.
Полная перевыгрузка тел не нужна: берём только `message_id` + `id` через `.only()`.

Запускать интерпретатором venv exchange-mcp (там exchangelib):
  PYTHONPATH= C:/Users/<user>/AppData/Local/exchange-mcp/server/.venv/Scripts/python.exe \
      python -m kb.fetch_mail_ids --since 2026-01-01 --out <data>/mail_ids.json

Файл-результат: {"fetched": iso, "count": N, "ids": {"<message_id>": "<ItemId>"}}.
`make_episodes.load_mail` подставляет ItemId в `mail_url.message_url`, поэтому пересборка
эпизодов даёт прямые ссылки на письма.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from kb import project_config  # noqa: E402


def unpack_creds() -> dict:
    from kb.ingest_mail import unpack_creds as _unpack
    return _unpack()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="fetch_mail_ids")
    ap.add_argument("--since", default=str(project_config.source("mail").get("since") or ""))
    ap.add_argument("--limit", type=int, default=0, help="писем на папку (0 — все), для проб")
    ap.add_argument("--out", default=str(project_config.data_dir() / "mail_ids.json"))
    args = ap.parse_args(argv)

    from exchangelib import Account, Configuration, Credentials, DELEGATE, FaultTolerance, NTLM
    from zoneinfo import ZoneInfo

    c = unpack_creds()
    creds = Credentials(username=c["EXCHANGE_USER"], password=c["EXCHANGE_PASSWORD"])
    cfg = Configuration(server=c["EXCHANGE_SERVER"], credentials=creds, auth_type=NTLM,
                        retry_policy=FaultTolerance(max_wait=30))
    acct = Account(primary_smtp_address=c["EXCHANGE_EMAIL"], config=cfg,
                   autodiscover=False, access_type=DELEGATE)

    since = datetime.fromisoformat(args.since).replace(tzinfo=ZoneInfo("Europe/Moscow"))
    out_path = Path(args.out)
    ids: dict[str, str] = {}
    if out_path.exists():                       # докачиваем: старое не теряем
        try:
            ids.update(json.loads(out_path.read_text(encoding="utf-8")).get("ids") or {})
        except ValueError:
            pass
    before = len(ids)

    folders = {"INBOX": (acct.inbox, "datetime_received__gte"),
               "SENT": (acct.sent, "datetime_sent__gte")}
    for name, (folder, flt) in folders.items():
        qs = folder.filter(**{flt: since}).only("message_id", "id").order_by("datetime_received" if name == "INBOX" else "datetime_sent")
        if args.limit:
            qs = qs[: args.limit]
        n = 0
        for m in qs:
            mid = m.message_id
            if not mid:
                continue
            item_id = getattr(m, "id", None)
            if not item_id:
                continue
            ids[str(mid)] = str(item_id)
            n += 1
            if n % 500 == 0:
                print(f"  {name}: {n}...", flush=True)
        print(f"{name}: просмотрено {n}", flush=True)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps({"fetched": datetime.now().isoformat(timespec="seconds"),
                                    "count": len(ids), "ids": ids},
                                   ensure_ascii=False, indent=0), encoding="utf-8")
    print(f"ItemId: всего {len(ids)} (добавлено {len(ids) - before}) -> {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
