"""Проба режима «анализ» без платных вызовов: язык промптов, правило цитат, кэш, отбор.

Проверяет три вещи, на которых режим уже спотыкался:
1. подокументный промпт (`_doc_prompt`) и промпт сводки (`_synth_prompt`) несут язык
   синтеза человекочитаемым названием, а не кодом;
2. правило цитат берётся из профиля (`llm.prompt.quote_on/quote_off`): при включённом
   флаге цитата переводится на язык синтеза, при выключенном — остаётся оригиналом;
3. «Анализ подобранных документов» (вход `plan_from_docs`, кнопка в панели) НЕ вызывает
   перевод запроса: поиска по базе там нет, `_variants()` живёт только в скрининге.

Запуск: python scripts/probe_analysis_lang.py
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from kb import analysis, config, query_intent, store   # noqa: E402


def _cfg() -> dict:
    return config.analysis_settings()


def _doc() -> dict:
    return {"source": "confluence", "doc_id": "PROBE-1", "title": "Probe doc",
            "sections": ["1"], "chars": 100, "force_full": True,
            "origin": "", "chunks": [], "queries": [], "best_cos": None, "hits": 0}


def show(title: str, text: str) -> None:
    tail = text if len(text) <= 1200 else "…" + text[-1200:]
    print("=" * 24, title)
    print(tail)
    print()


def main() -> int:
    cfg = _cfg()
    print("язык синтеза:", config.synth_language(),
          "| метка:", analysis._lang_label(config.synth_language()))
    print("перевод цитат:", config.translate_citations(),
          "| язык цитат:", config.citations_language())
    print()

    for flag in ("0", "1"):
        os.environ["KB_TRANSLATE_QUOTES"] = flag
        doc_prompt = analysis._doc_prompt("Сколько лицензий нужно?", ["лицензии"],
                                          _doc(), "ДОКУМЕНТ", "весь документ", cfg)[0]["content"]
        synth_prompt = analysis._synth_prompt("Сколько лицензий нужно?", ["лицензии"],
                                              [], [], cfg, config.synth_language())[0]["content"]
        show(f"цитаты={'переводить' if flag == '1' else 'оригинал'} · разбор документа",
             doc_prompt)
        show(f"цитаты={'переводить' if flag == '1' else 'оригинал'} · сводка", synth_prompt)
        key = analysis._doc_cache_key("вопрос", _doc(), "текст", "model", cfg,
                                      config.synth_language())
        print("ключ кэша:", key[:16])
        print()

    os.environ.pop("KB_TRANSLATE_QUOTES", None)
    os.environ["KB_TRANSLATE_QUOTES"] = "1"
    os.environ["KB_CITATIONS_LANG"] = "synth"
    doc_ru = analysis._doc_prompt("q", ["a"], _doc(), "ДОК", "весь документ", cfg)[0]["content"]
    show("цитаты включены (citations_language=synth) · разбор документа", doc_ru)
    synth_plain = analysis._synth_prompt("q", ["a"], [], [], cfg,
                                         config.synth_language())[0]["content"]
    show("сводка · правило цитат", synth_plain)
    os.environ.pop("KB_TRANSLATE_QUOTES", None)
    os.environ.pop("KB_CITATIONS_LANG", None)

    # развёрнутость summary: значение из профиля меняет и правило, и JSON-схему
    for n in (1, 7):
        cfg_n = dict(cfg)
        cfg_n["summary_sentences"] = n
        text = analysis._doc_prompt("q", ["a"], _doc(), "ДОК", "весь документ", cfg_n)[0]["content"]
        print(f"summary_sentences={n}:", "до %d предложений" % n in text,
              "| в JSON:", f"до {n} предложений" in text)
    print()

    # шаблон из профиля без плейсхолдеров языка/цитат: правило должно дописаться само
    cfg_plain = dict(cfg)
    cfg_plain["prompt"] = {"doc": "Смотри документ и ответь JSON.", "synth": "Собери отчёт."}
    show("профильный шаблон без плейсхолдеров",
         analysis._doc_prompt("q", ["a"], _doc(), "ДОК", "весь документ", cfg_plain)[0]["content"])

    # отбор документов: перевод запроса вызываться не должен
    called: list = []

    def _boom(*a, **k):
        called.append(a)
        raise AssertionError("перевод запроса в отборе документов не нужен")

    original = query_intent.translate
    query_intent.translate = _boom
    try:
        con = store.connect()
        try:
            row = con.execute("SELECT source, doc_id FROM chunks LIMIT 1").fetchone()
        finally:
            con.close()
        key = f"{row['source']}\x1f{row['doc_id']}" if row else ""
        plan = analysis.plan_from_docs("Сколько лицензий нужно?", [key]) if key else {}
        print("=" * 24, "отбор документов (кнопка «Анализ подобранных документов»)")
        print("документов в плане:", len(plan.get("docs") or []),
              "| searches:", plan.get("searches"),
              "| variants:", [v.get("source") for v in plan.get("variants") or []],
              "| вызовов перевода:", len(called))
        print("manual_selection:", plan.get("manual_selection"))
    finally:
        query_intent.translate = original
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
