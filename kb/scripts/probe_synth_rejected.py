"""Проба: отклонённые документы не попадают в промпт сводки, а в отчёт — попадают.

Проверяет три вещи:
1. в промпте сводки нет ни названий, ни причин отклонённых документов, нет строки
   «НЕРЕЛЕВАНТНЫЕ» и нет голого плейсхолдера {rejected};
2. раздел «Рассмотрены и признаны нерелевантными» собирает код (`_rejected_block`)
   и приклеивает к отчёту модели — один раз, в конце;
3. старый шаблон из профиля с `{rejected}` не оставляет в промпте мусора.

Живой вызов — один (сводка по одной находке), стоимость ~$0.0005.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from kb import analysis, config   # noqa: E402

OK_DOC = {"title": "Интеграция через ESB", "source": "confluence", "relevant": True,
          "sections": ["1"], "summary": "Документ описывает интеграцию через ESB.",
          "findings": [{"aspect": "интеграция",
                        "finding": "Обмен идёт через корпоративную сервисную шину.",
                        "quote": "Обмен идёт через корпоративную сервисную шину."}],
          "reason": ""}
BAD1 = {"title": "Регламент отпусков", "source": "docs", "relevant": False,
        "summary": "", "findings": [], "reason": "документ про кадры, к интеграции не относится"}
BAD2 = {"title": "Прайс-лист оборудования", "source": "xlsx", "relevant": False,
        "summary": "", "findings": [], "reason": "только цены, технических сведений нет"}


def main() -> int:
    os.environ["KB_SYNTH_LANG"] = "ru"
    cfg = config.analysis_settings()

    prompt = analysis._synth_prompt("Как устроена интеграция с 1С:ERP?", ["интеграция"],
                                    [OK_DOC], cfg, config.synth_language())[0]["content"]
    print("=" * 24, "промпт сводки")
    print(prompt[:900])
    print()
    checks = {
        "название отклонённого BAD1 в промпте": "Регламент отпусков" in prompt,
        "причина BAD1 в промпте": "кадры" in prompt,
        "заголовок НЕРЕЛЕВАНТНЫЕ": "НЕРЕЛЕВАНТНЫЕ" in prompt,
        "голый {rejected}": "{rejected}" in prompt,
    }
    for k, v in checks.items():
        print(f"  {k}: {v}  → {'ПЛОХО' if v else 'ок'}")
    print()

    # старый шаблон из профиля с {rejected} — плейсхолдер не должен утечь в промпт
    old_cfg = dict(cfg)
    old_cfg["prompt"] = {"doc": "x", "synth": "Вопрос: {question}\nНЕРЕЛЕВАНТНЫЕ:\n{rejected}"}
    old_prompt = analysis._synth_prompt("q", ["a"], [OK_DOC], old_cfg,
                                        config.synth_language())[0]["content"]
    print("старый шаблон, голый {rejected}:", "{rejected}" in old_prompt)
    print("   →", old_prompt.splitlines()[-1][:160])
    print()

    print("=" * 24, "отчёт модели + доклеенный раздел")
    summary = analysis.synth("Как устроена интеграция с 1С:ERP?",
                             {"question": "q", "variants": []},
                             [OK_DOC, BAD1, BAD2], cfg)
    report = summary.get("report") or ""
    print(report[:1400])
    print()
    print("раздел в отчёте:", "Рассмотрены и признаны нерелевантными" in report)
    print("встретился раз:", report.count("## Рассмотрены и признаны нерелевантными"))
    print("BAD1 в разделе:", "Регламент отпусков" in report, "| причина из анализа:",
          "кадры" in report)
    print("BAD2 в разделе:", "Прайс-лист оборудования" in report)
    print("стоимость сводки, $:", (summary.get("stats") or {}).get("cost_usd"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
