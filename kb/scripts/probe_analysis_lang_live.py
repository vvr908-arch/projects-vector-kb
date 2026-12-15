"""Живая проверка: язык ответа режима «анализ» на АНГЛОЯЗЫЧНОМ документе (2 дешёвых вызова).

Корпус Проект целиком русский, поэтому взять англоязычный документ из базы нельзя —
подаём синтетический текст прямо в промпт. Проверяем: summary/findings приходят
по-русски, цитата остаётся на языке документа; сводка — по-русски, цитата в ней
не переводится.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from kb import analysis, config   # noqa: E402

DOC = (
    "Integration with 1C:ERP is implemented through the enterprise service bus. "
    "The exchange uses the tMDM system as master data provider. "
    "Synchronization runs every 15 minutes, and failures are logged to the integration queue. "
    "The contractor confirmed that the mapping of counterparties is done by INN and KPP."
)


def main() -> int:
    os.environ["KB_SYNTH_LANG"] = "ru"
    cfg = config.analysis_settings()
    doc = {"source": "probe", "doc_id": "EN-1", "title": "Integration overview (EN)",
           "sections": ["1"], "force_full": True}
    prompt = analysis._doc_prompt("Как устроена интеграция с 1С:ERP?", ["интеграция"],
                                  doc, DOC, "весь документ", cfg)[0]["content"]
    res = analysis._chat([{"role": "user", "content": prompt}],
                         model=cfg.get("model") or config.ANSWER_MODEL,
                         max_tokens=int(cfg.get("max_tokens") or 1400))
    content = res.get("content") or ""
    print("=" * 24, "разбор английского документа")
    print(content[:1200])
    print()

    data = analysis._json_object(content) or {}
    findings = [{"aspect": "интеграция",
                 "finding": f"Документ описывает интеграцию через ESB и синхронизацию раз в 15 минут.",
                 "quote": "Integration with 1C:ERP is implemented through the enterprise service bus."}]
    synth_prompt = analysis._synth_prompt(
        "Как устроена интеграция с 1С:ERP?", ["интеграция"],
        [{"title": doc["title"], "source": doc["source"], "relevant": True,
          "summary": "Документ описывает интеграцию через ESB, обмен раз в 15 минут по ИНН/КПП.",
          "findings": findings, "reason": ""}],
        [], cfg, config.synth_language())[0]["content"]
    res2 = analysis._chat([{"role": "user", "content": synth_prompt}],
                          model=cfg.get("synth_model") or config.ANSWER_MODEL,
                          max_tokens=1500)
    report = res2.get("content") or ""
    print("=" * 24, "сводный отчёт")
    print(report[:1500])
    print()
    print("=" * 24, "признаки")
    print("разбор: ключ relevant:", data.get("relevant"), "| summary:", (data.get("summary") or "")[:120])
    print("цитата в отчёте не переведена:",
          "enterprise service bus" in report.lower())
    print("стоимость, $:",
          round(float(res.get("usage_total", {}).get("cost") or 0)
                + float(res2.get("usage_total", {}).get("cost") or 0), 5))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
