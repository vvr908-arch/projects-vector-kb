# 10. Свой источник данных

Если нужной системы нет среди готовых коннекторов (Confluence, Exchange/IMAP,
Telegram, документы, Excel, встречи) — есть три пути по возрастанию сложности.

---

## Вариант A. Выгрузить в файлы и скормить `ingest_docs` (5 минут, без кода)

Подходит для Jira, YouTrack, Notion, Nextcloud, баз 1С, самописных систем — чего
угодно, из чего можно получить **текст**.

1. Выгрузить данные в каталог как `.md` / `.txt` (один файл = один документ/задача):
   имя файла станет заголовком, дата из имени (`2026-03-05_встреча.md`) — датой.
2. В профиле:

```yaml
sources:
  docs:
    paths: ['Выгрузки/jira']
    chunk_chars: 1200
```

3. Запустить `python -m kb.ingest_docs`, затем `make_episodes`, `build`.

Ограничение: не сохраняются ссылки на оригинал и точные поля (автор, статус). Если
это важно — вариант B.

---

## Вариант B. Свой коннектор (полчаса кода)

Коннектор — это скрипт, который пишет JSONL в `kb/data/raw/<имя>/*.jsonl`. Больше
ничего не требуется: `make_episodes` читает каталоги `raw/` и превращает записи в
фрагменты.

### Шаг 1. Формат записи

Одна строка JSONL = один исходный объект (письмо, сообщение, страница, задача):

```json
{
  "doc_id": "JIRA-1234",
  "doc_title": "Не проводится документ Отбор",
  "text": "полный текст объекта без разметки",
  "date_from": "2026-03-05T14:20:00+03:00",
  "author": "Иванов Иван",
  "url": "https://jira.company.ru/browse/JIRA-1234",
  "chunk": 0
}
```

Обязательные: `doc_id`, `doc_title`, `text`. Остальное — по возможности: чем больше
полей, тем лучше работает поиск по датам, авторам и ссылкам.

### Шаг 2. Сам коннектор

```python
# kb/ingest_jira.py
from __future__ import annotations
import json
import requests
from . import config, project_config


def main() -> int:
    conf = project_config.source("jira")
    base = (conf.get("base_url") or "").rstrip("/")
    token = project_config.secret(conf.get("token_env") or "JIRA_TOKEN")
    if not base or not token:
        raise SystemExit("задайте sources.jira.base_url и JIRA_TOKEN")

    out_dir = config.RAW_DIR / "jira"          # → kb/data/raw/jira/
    out_dir.mkdir(parents=True, exist_ok=True)

    r = requests.get(f"{base}/rest/api/2/search", timeout=60,
                     headers={"Authorization": f"Bearer {token}"},
                     params={"jql": conf.get("jql") or "order by updated DESC",
                             "maxResults": int(conf.get("limit") or 100),
                             "fields": "summary,description,updated,reporter,status"})
    r.raise_for_status()

    rows = []
    for issue in r.json().get("issues", []):
        f = issue.get("fields") or {}
        text = "\n\n".join(x for x in (f.get("summary"), f.get("description")) if x)
        if len(text) < 40:
            continue
        rows.append({
            "doc_id": issue.get("key"),
            "doc_title": (f.get("summary") or "")[:180],
            "text": text,
            "date_from": f.get("updated"),
            "author": ((f.get("reporter") or {}).get("displayName")),
            "url": f"{base}/browse/{issue.get('key')}",
            "chunk": 0,
        })

    with (out_dir / "issues.jsonl").open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    print(f"задач: {len(rows)} -> {out_dir / 'issues.jsonl'}")
    return 0 if rows else 1


if __name__ == "__main__":
    raise SystemExit(main())
```

Профиль:

```yaml
sources:
  jira:
    base_url: https://jira.company.ru
    jql: 'project = PROJ ORDER BY updated DESC'
    limit: 500
    token_env: JIRA_TOKEN
```

### Шаг 3. Подключить к конвейеру

В `make_episodes.py` добавьте загрузчик и вызов (по образцу `load_docs`):

```python
def load_jira(path):
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        r = json.loads(line)
        rows.append({
            "doc_id": r["doc_id"], "doc_title": r["doc_title"],
            "text": r["text"], "date_from": r.get("date_from"), "date_to": r.get("date_from"),
            "author": r.get("author"), "participants": [],
            "from_msg": None, "to_msg": None, "chunk_no": r.get("chunk"),
            "fr_codes": "", "ft_codes": "", "bp_code": None, "bp_name": None,
            "fr_title": None, "messages": 1, "acks": 0, "images": 0, "has_task": False,
            "source": "jira", "origin": "Jira", "url": r.get("url"),
        })
    return rows
```

и в `main()` — блок по образцу остальных:

```python
    jira_dir = RAW / "jira"
    if jira_dir.exists():
        for path in sorted(jira_dir.glob("*.jsonl")):
            episodes.extend(load_jira(path))
```

Дальше: `make_episodes` → `build`. Срез для своего источника:

```yaml
scopes:
  - key: задачи
    label: 'Задачи Jira'
    params: {source: jira}
    names: [задачи, jira, тикеты]
```

И в `build.ORIGIN` добавьте подпись: `"jira": "Jira"` — она попадёт в выдачу.

---

## Вариант C. Полная интеграция (если источник «первого класса»)

Дополнительно к B:

1. `build.ORIGIN` — человекочитаемая подпись источника.
2. `projects.project_for()` — метка проекта по домену/пути/ключевому слову (обычно
   достаточно заполнить `projects[].paths/keywords` в профиле).
3. `pipeline.steps` — шаг с `requires: jira`, чтобы источник обновлялся ночью.
4. `cli._add_search_args` → `--source` — добавить имя, если нужен фильтр из CLI.
5. `docs/` — короткая страница по образцу `03-ingest-confluence.md`.

---

## Чек-лист проверки своего коннектора

1. `python -m kb.ingest_jira` → в `raw/jira/issues.jsonl` есть строки.
2. `head -c 400 kb/data/raw/jira/issues.jsonl` → видно текст, без «кракозябр».
3. `python -m kb.make_episodes` → в выводе ваш источник и число эпизодов.
4. `python -m kb.cli build` → число чанков выросло.
5. `python -m kb.cli search "слово из задачи" --source jira` → находит.
6. `python -m kb.cli doctor` → источник виден, `FAIL` нет.

## Правила, которые стоит соблюсти

- **Инкрементальность.** Если источник умеет отдавать «изменённое с даты» — храните
  курсор в `kb/data/<источник>_cursor.json` (как Telegram). Иначе каждый запуск
  тянет всё заново.
- **Идемпотентность.** Повторный запуск не должен плодить дубли: используйте
  стабильный `doc_id` (id объекта в системе) и перезапись файла/словаря.
- **Секреты — через `project_config.secret()`**, не в коде и не в профиле.
- **Никакой обработки смысла в коннекторе.** Нарезка, чистка и метки проекта — дело
  `make_episodes`, иначе конвейер начнёт расходиться между источниками.
- **Понятный stderr.** Если данных нет — печатайте почему и возвращайте код 1,
  иначе ночной прогон будет считать шаг успешным при пустом результате.
