"""Живая проба: цитата, язык которой совпадает с целевым, в отчёт идёт ОДИН раз.

Три дешёвых вызова модели:
1. документ русский, язык ответа русский → цитата должна быть в кавычках один раз,
   без повтора того же текста в скобках;
2. документ английский, язык ответа русский → перевод в кавычках + оригинал в скобках
   (языки разные, повтор нужен);
3. сводка по русской находке → цитата в отчёте тоже один раз.
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from kb import analysis, config   # noqa: E402

DOC_RU = ("Интеграция с 1С:ERP реализована через корпоративную сервисную шину. "
          "Обмен идёт через tMDM, синхронизация выполняется каждые 15 минут. "
          "Сбои пишутся в очередь интеграции.")
DOC_EN = ("Integration with 1C:ERP is implemented through the enterprise service bus. "
          "The exchange uses the tMDM system as master data provider. "
          "Synchronization runs every 15 minutes.")


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip().lower()


def duplicated(quote: str) -> bool:
    """Похоже ли, что один и тот же текст приведён дважды — в кавычках и в скобках."""
    q = _norm(quote)
    in_quotes = re.findall(r"[«\"]([^»\"]{20,})[»\"]", quote or "")
    in_parens = re.findall(r"[(（]([^)）]{20,})[)）]", quote or "")
    for a in in_quotes:
        for b in in_parens:
            if _norm(a)[:60] == _norm(b)[:60]:
                return True
    return bool(in_quotes and in_parens and _norm(in_quotes[0]) == _norm(in_parens[0]))


def run_doc(title: str, text: str, cfg: dict) -> str:
    doc = {"source": "probe", "doc_id": title, "title": title, "sections": ["1"],
           "force_full": True}
    prompt = analysis._doc_prompt("Как устроена интеграция с 1С:ERP?", ["интеграция"],
                                  doc, text, "весь документ", cfg)[0]["content"]
    res = analysis._chat([{"role": "user", "content": prompt}],
                         model=cfg.get("model") or config.ANSWER_MODEL,
                         max_tokens=int(cfg.get("max_tokens") or 1400))
    data = analysis._json_object(res.get("content") or "") or {}
    quotes = [f.get("quote", "") for f in (data.get("findings") or [])]
    print(f"--- {title}")
    for q in quotes:
        print("   quote:", q[:300])
        print("   дубль перевода и оригинала:", duplicated(q))
    return quotes[0] if quotes else ""


def main() -> int:
    os.environ["KB_SYNTH_LANG"] = "ru"
    os.environ["KB_TRANSLATE_QUOTES"] = "1"
    os.environ["KB_CITATIONS_LANG"] = "synth"
    cfg = config.analysis_settings()

    print("правило цитат:", analysis._quote_rule("ru"))
    print()
    ru_quote = run_doc("Интеграция (RU)", DOC_RU, cfg)
    run_doc("Integration overview (EN)", DOC_EN, cfg)

    findings = [{"aspect": "интеграция",
                 "finding": "Интеграция идёт через корпоративную сервисную шину, обмен раз в 15 минут.",
                 "quote": ru_quote or "Обмен идёт через tMDM, синхронизация выполняется каждые 15 минут."}]
    prompt = analysis._synth_prompt(
        "Как устроена интеграция с 1С:ERP?", ["интеграция"],
        [{"title": "Интеграция (RU)", "source": "probe", "relevant": True,
          "summary": "Документ описывает интеграцию через ESB и обмен раз в 15 минут.",
          "findings": findings, "reason": ""}], [], cfg, config.synth_language())[0]["content"]
    res = analysis._chat([{"role": "user", "content": prompt}],
                         model=cfg.get("synth_model") or config.ANSWER_MODEL,
                         max_tokens=1500)
    report = res.get("content") or ""
    print("--- сводный отчёт")
    print(report[:1200])
    print()
    print("цитата встречается раз:", _norm(report).count(_norm(ru_quote)[:60]) if ru_quote else "n/a")
    print("дубль в отчёте:", duplicated(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
