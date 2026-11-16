# 03. Confluence: подключение и загрузка

## Что делает коннектор

`kb.ingest_confluence` забирает страницы пространства через REST API и пишет их в
`<data>/raw/confluence/<SPACE>.jsonl` — по строке на страницу, с полями:

`page_id`, `title`, `space`, `url`, `version`, `updated`, `author`, `ancestors`,
`text` (плоский текст без разметки), `html_chars`, `attachments` (только метаданные
и ссылки — файлы не скачиваются).

Дальше `make_episodes` режет текст на фрагменты по `sources.confluence.chunk_chars`.

## Настройка

```yaml
sources:
  confluence:
    base_url: https://confluence.company.ru   # Cloud: https://company.atlassian.net
    space: PROJ                               # несколько: spaces: [PROJ, ARCH]
    auth: bearer                              # Cloud: basic
    token_env: CONFLUENCE_TOKEN
    email_env: CONFLUENCE_EMAIL               # только для auth: basic
    rest_prefix: /rest/api                    # Cloud: /wiki/rest/api
    verify_ssl: true                          # внутренний сертификат — false
    chunk_chars: 1800
```

В `.env`:

```
CONFLUENCE_TOKEN=<personal access token>
# CONFLUENCE_EMAIL=user@company.ru          # для Cloud
```

Токен создаётся в Confluence: аватар → Settings → Personal access tokens.
Для Cloud вместо PAT используется API-токен (id.atlassian.com → Security →
API tokens) вместе с email и `auth: basic`.

Совместимость: если `CONFLUENCE_TOKEN` не задан, коннектор попробует расшифровать
старый Windows-файл кредов из `legacy_creds` (по умолчанию пусто).

## Запуск

```bash
python -m kb.ingest_confluence --limit 20        # проба на 20 страницах
python -m kb.ingest_confluence --space PROJ      # одно пространство явно
python -m kb.ingest_confluence                   # все пространства профиля
```

Вывод при успехе:

```
[PROJ] страниц получено: 371
  ... 50 страниц...
[PROJ] записано 371 страниц -> D:\kb\kb\data\raw\confluence\PROJ.jsonl (12.3 МБ)
```

## Как проверить, что данные осмысленные

```bash
head -c 600 kb/data/raw/confluence/PROJ.jsonl          # Linux/macOS/git bash
```
Проверьте, что `text` — это связный текст страницы, а не пустая строка и не меню.

Затем:

```bash
python -m kb.make_episodes     # «страниц Confluence: N фрагментов»
python -m kb.cli build
python -m kb.cli search "термин со страницы" --scope confluence
```

## Проблемы и решения

| Симптом | Причина | Решение |
|---|---|---|
| `HTTP 401` | токен неверный/истёк | выпустить новый PAT |
| `HTTP 403` | у токена нет прав на пространство | выдать права или взять токен другого пользователя |
| `HTTP 404` при списке страниц | неверный `space` | проверить ключ пространства в URL страницы (`/display/PROJ/...`) |
| `SSLError: certificate verify failed` | самоподписанный сертификат | `verify_ssl: false` |
| `страниц получено: 0`, ошибок нет | пространство пустое или все страницы — блоги/вложения | проверить `type: page` и ключ пространства |
| Текст страниц «обрезан» | вложения (docx/pdf) не скачиваются намеренно | это `attachments: links_only`; для полного текста используйте `ingest_docs` на локальной копии |
| Cloud: `/rest/api` вместо `/wiki/rest/api` | другой префикс API | `rest_prefix: /wiki/rest/api` |

## Ограничения, о которых стоит знать заранее

- **Вложения не скачиваются.** Это осознанно: в реальном проекте это были гигабайты
  дампов и архивов. Если текст живёт только во вложениях — скачайте их отдельно и
  подключите через `sources.docs` (`06-local-docs.md`): docx/pdf/xlsx разбираются.
- **Инкрементальной загрузки нет.** Каждый запуск перезаписывает JSONL пространства
  целиком. Это дешево (страницы отдаются пачками по 100), а индекс всё равно
  пересобирается.
- **Комментарии к страницам не забираются** — только тело страницы.
- **Права доступа не переносятся**: база знаний — локальная, доступ определяется
  доступом к файлам и интерфейсу (TUI, бот).

## Ссылки на страницы

Поле `url` каждой страницы попадает в `meta_json` и выводится в результатах поиска,
поэтому на вопрос «где это написано» агент возвращает рабочую ссылку в Confluence.
