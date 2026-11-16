# 00. Быстрый старт: от нуля до ответа за 15 минут

Цель: убедиться, что механизм работает, **не подключая внешние системы**. Используем
демонстрационный корпус из `examples/sample_corpus/`.

## 1. Что нужно

- Python 3.10+ (проверить: `python -V`).
- Ключ любого OpenAI-совместимого API (эмбеддинги + чат). Без ключа тоже можно —
  если поставить локальную модель (`docs/` → раздел «Офлайн-эмбеддинги»).

## 2. Установка

```bash
cd <папка, куда распакован дистрибутив>
python install.py --venv
```

Скрипт создаст `.venv`, поставит зависимости, скопирует `project.example.yaml` →
`project.yaml` и `.env.example` → `.env`, затем запустит проверку.

Дальше все команды — внутри виртуального окружения:

```bash
# Windows (cmd/powershell):
.venv\Scripts\activate
# Windows (git bash):
source .venv/Scripts/activate
# Linux / macOS:
source .venv/bin/activate
```

## 3. Настройка профиля

Откройте `project.yaml` и заполните минимум:

```yaml
project:
  key: Демо                # метка проекта
  name: Демо-проект

provider:
  api_base: https://api.openai.com/v1
  api_key_env: KB_API_KEY

embeddings:
  model: text-embedding-3-small
  dim: 1536                # ВАЖНО: размерность именно вашей модели
  backend: api

sources:
  docs:
    paths: [examples/sample_corpus]   # демо-корпус
```

В `.env`:

```
KB_API_KEY=sk-...
```

Проверка:

```bash
python -m kb.cli doctor
```

Ожидаемо: профиль и метка найдены, ключ API распознан, `WARN` про отсутствие
индекса (его ещё нет). Строк `FAIL` быть не должно.

## 4. Первая индексация

```bash
python -m kb.ingest_docs      # разобрать документы → kb/data/raw/docs/*.jsonl
python -m kb.make_episodes    # собрать эпизоды → episodes_all.json
python -m kb.cli build        # построить индекс
```

Фактический вывод последнего шага (демо-корпус из двух документов):

```
  chat: 6 эпизодов из episodes_all.json
  готово за 13.6 с: 6 чанков, БД 0.1 МБ, векторы 0.0 МБ
```

## 5. Проверка поиска и ответа

```bash
python -m kb.cli stats
python -m kb.cli search "когда начинается опытная эксплуатация"
python -m kb.cli ask "когда начинается опытная эксплуатация и на каком участке?"
```

Ответ `ask` выглядит так:

```
Опытная эксплуатация начинается 2026-05-04 на участке отбора и длится до 2026-06-12 [S1].

Источники:
  [S1] 01_ustav_proekta, Документ

токены: in=1525 out=35 cost=$0.000319 · время 1.6 с
```

Если это работает — механизм собран правильно. Дальше подключайте свои источники:

- `03-ingest-confluence.md` — Confluence
- `04-exchange.md` — почта Exchange
- `05-telegram.md` — чаты Telegram
- `06-local-docs.md` — папки с документами (docx/pdf/md/txt/html)

## 6. Что дальше

1. Заполнить `project.yaml` под свой проект (`02-project-profile.md`).
2. Сделать пробные ингесты с `--limit` (быстро, мало данных).
3. Полные ингесты + `make_episodes` + `build`.
4. Настроить расписание: `08-operations.md`.
5. Если разворачивает агент — он идёт по `AGENTS.md`.

## Типичные ошибки первого запуска

| Сообщение | Что сделать |
|---|---|
| `нет учётных данных`, `не найден ключ API` | проверить `.env` рядом с `project.yaml`, имя переменной в `provider.api_key_env` |
| `для project.yaml нужен pyyaml` | `pip install pyyaml` (или `python install.py --venv`) |
| `в индексе нет ни одного фрагмента` | порядок нарушен: сначала `ingest_docs`, потом `make_episodes`, потом `build` |
| `ModuleNotFoundError: kb` | запускать из корня дистрибутива (там, где лежит папка `kb/`) |
