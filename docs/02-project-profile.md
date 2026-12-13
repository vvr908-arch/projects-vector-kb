# 02. Профиль проекта: справочник по `project.yaml`

`project.yaml` — единственный файл, который нужно править руками. Код проектной
специфики не содержит.

Где ищется профиль (первое найденное):

1. `KB_PROJECT_CONFIG` — переменная окружения с полным путём;
2. `<KB_HOME>/project.yaml` (или `.yml`, или `.json`);
3. `<корень пакета>/kb/project.yaml`.

`KB_HOME` — переменная окружения, иначе родительский каталог пакета `kb/`.
Каталог данных: `KB_DATA`, иначе `<KB_HOME>/kb/data`.

Профиль можно писать в JSON вместо YAML (тогда `project.json`) — удобно, если не
хочется ставить pyyaml.

---

## project — что за проект и как его узнавать

```yaml
project:
  key: ПроектХ              # метка, которой помечается КАЖДЫЙ фрагмент
  name: Внедрение ПроектХ   # название для интерфейса и ответов
  customer: ООО «Заказчик»  # подставляется в промпты
  product: 1С:ERP           # внедряемый продукт
  default: не определено    # метка для материалов «не про проект»
  email_fallback: другое    # метка для писем вне проектов
  projects:
    - key: ПроектХ
      keywords: ['проектх', 'заказчик']    # регулярные выражения, регистр не важен
      domains: ['customer.ru']             # домены почты участников
      spaces: ['PROJ']                     # пространства Confluence
      chats: ['Рабочий чат']               # названия чатов
      paths: ['Проектная документация']    # подстроки путей к файлам
      use_fr_refs: false                   # узнавать по кодам требований
  source_defaults:
    meeting: ПроектХ         # эти источники целиком принадлежат проекту
```

**Зачем метка.** В одну базу могут попадать материалы нескольких проектов (общий
ящик, общий Confluence). Выдача по умолчанию фильтруется по `key`; чужие материалы
доступны через срез (`--project '*'` или `--project '!ПроектХ'`).

**Как работает опознание** (`kb/projects.py`): по каждому фрагменту сначала проверяются
атрибутивные метаданные (домены, имена файлов, пространство, название чата, ключевые
слова), затем коды из справочника (`use_fr_refs`), затем `source_defaults`, иначе —
`default`/`email_fallback`.

---

## provider, embeddings, llm — модели и провайдер

```yaml
provider:
  api_base: https://api.openai.com/v1   # любой OpenAI-совместимый эндпоинт
  api_key_env: KB_API_KEY
  api_key_fallback_env: ''              # второе имя переменной (смена шлюза)
  api_key_file: ''                      # либо путь к .env с ключом

embeddings:
  model: text-embedding-3-small
  dim: 1536          # ОБЯЗАТЕЛЬНО соответствует модели: иначе векторы несовместимы
  backend: api       # api | local | auto
  batch: 32
  local_dir: ''      # каталог ONNX-модели для backend: local

llm:
  chat_model: gpt-4o-mini      # разбор, дайджесты
  answer_model: gpt-4o-mini    # ответы на вопросы (быстрее/дешевле)
  cheap_model: gpt-4o-mini     # черновые задачи

  # Язык синтеза ответа и перевод цитат. Меняются в строке фильтров панели
  # (селект «язык», кнопка «цитаты: перевод») и в мастере настроек → шаг «Языки».
  answer_language: ru          # код из languages; auto — язык вопроса
  translate_citations: false   # true — дословные цитаты с переводом на язык синтеза
  languages:                   # варианты для селекта: код → как называть
    ru: русский
    en: английский
    auto: как в вопросе

  # Тексты правил — настройка, а не константа кода. Правятся в мастере → «Языки».
  # Плейсхолдеры: {language} — название языка, {code} — код, {target} — язык перевода.
  prompt:
    language: 'Пиши ответ на языке: {language} ({code}). …'
    language_auto: 'Пиши на языке вопроса; …'
    quote_on: 'Каждую дословную цитату переводи на {target}: …'
    quote_off: 'Цитаты приводи дословно на языке оригинала …'

  # Служебные фразы отказа пишет код, а не модель. Незнакомый язык получает `en`.
  refusal:
    ru: {no_answer: '…', no_answer_empty: '…', no_answer_document: '…'}
    en: {no_answer: '…', no_answer_empty: '…', no_answer_document: '…'}
```

Правила:

- **`dim` — критично.** Сменили модель эмбеддингов — обновите `dim` и **пересоберите
  индекс** (`kb.cli build`). Старые векторы с новой моделью несопоставимы.
- **`backend: auto`** — сначала API, при недоступности локальная модель. Полезно,
  когда провайдер иногда лежит.
- **`backend: local`** — только офлайн (ONNX на CPU), нужен `embeddings.local_dir`.
- **`answer_language` / `translate_citations` / `languages` / `prompt` / `refusal`** —
  весь языковой блок. Правки в мастере настроек (шаг «Языки») пишутся в `project.yaml`
  одной записью, комментарии файла сохраняются. Действуют только на синтез (режим
  «Синтез», `kb.cli ask`, бот, TUI): поиск и фрагменты не переводятся. `auto` —
  отвечать на языке вопроса. Разово переопределяются переменными `KB_SYNTH_LANG`
  и `KB_TRANSLATE_QUOTES`. Коды, номера и формулы не переводятся никогда — это
  правило промпта, а не настройка.
- Ключ ищется в порядке: переменная окружения → `<KB_HOME>/.env` → `<KB_HOME>/kb/.env`
  → `~/.kb/secrets.env` → `provider.api_key_file`.

---

## search — пороги и веса выдачи

```yaml
search:
  rrf_k: 60                       # сглаживание слияния рангов (обычно 60)
  top_k: 8                        # сколько фрагментов по умолчанию
  cos_threshold: 0.45             # порог косинуса (своя шкала у каждой модели!)
  cos_threshold_code: 0.35        # мягче, когда в вопросе явный код
  origin_boost:                   # множители веса по подтипу источника
    'Confluence': 1.2
```

Диагностика качества: если на осмысленный вопрос возвращается «в материалах нет
ответа» — понижайте `cos_threshold` на 0.05 и проверяйте снова. Если в выдаче мусор
(оглавления, глоссарии) — повышайте.

### search.cross_language — перевод запроса на язык корпуса

Запрос на одном языке ищется и по другому языку корпуса: перевод делает модель,
результаты сливаются по RRF. Настройка целиком доступна в мастере → шаг «Языки».

```yaml
search:
  cross_language:
    enabled: true
    languages: [en, ru]        # языки корпуса: переводим на каждый, кроме языка запроса
    target_lang: en            # основной язык корпуса
    apply_to: all              # all | definition (только запросы-определения)
    model: ''                  # пусто — llm.answer_model
    prompt: 'Переведи поисковый запрос на {target_language}. … {text}'
    term_map:                  # канонические соответствия: срабатывают раньше модели
      theory of change: теория изменений
```

`term_map` экономит вызовы модели и держит терминологию проекта стабильной: если
запрос целиком совпал с ключом, перевод берётся из словаря.

---

## sources — источники данных

Ненужные секции можно удалить целиком: ночной прогон пропустит такие шаги
(`requires` в `pipeline.steps`).

### sources.confluence

| Параметр | Смысл |
|---|---|
| `base_url` | `https://confluence.company.ru` (Cloud: `https://xxx.atlassian.net`) |
| `space` / `spaces` | ключ пространства или список |
| `auth` | `bearer` (PAT, Server/DC) или `basic` (Cloud: email + токен) |
| `token_env`, `email_env` | имена переменных с токеном/email |
| `rest_prefix` | `/rest/api` (Cloud: `/wiki/rest/api`) |
| `verify_ssl` | `false` для самоподписанных сертификатов |
| `attachments` | `links_only` — вложения не скачиваем, храним ссылки |
| `chunk_chars` | размер фрагмента страницы (по умолчанию 1800) |
| `legacy_creds`, `legacy_field` | запасной путь: Windows DPAPI-файл с токеном |

### sources.mail

| Параметр | Смысл |
|---|---|
| `customer_domains` | домены заказчика (влияет на подтип «Почта (заказчик)») |
| `internal_domains` | свои домены |
| `folders` | папки: `INBOX`, `SENT`, можно свои по имени |
| `since` | начало периода загрузки (догрузка идёт по `message_id`) |
| `timezone` | часовой пояс периода (по умолчанию Europe/Moscow) |
| `service_senders`, `service_subjects` | признаки служебных рассылок |
| `project_markers` | слова, по которым «письмо про проект» отличается от рассылки |
| `creds_file` | путь к DPAPI-файлу; пусто — учётные данные из `.env` |
| `owa_base` | база OWA для ссылок на письма (пусто — ссылок не будет) |
| `own_addresses` | «наши» адреса (для разбора пересылок) |

### sources.telegram

| Параметр | Смысл |
|---|---|
| `api_id_env`, `api_hash_env` | имена переменных с `api_id`/`api_hash` |
| `session_dir` | каталог файла сессии (по умолчанию `<data>/tg_session`) |
| `chats` | список чатов: `title` (точное название), `role`, `is_customer`, `include`, `roster_source` |
| `dm.enabled` | собирать ли личные переписки участников команды |
| `dm.skip_noise` | что считать шумом (описание для отбраковки) |

`include: false` — чат известен, но в корпус не идёт (например, флудилка).
`roster_source: true` — по этому чату определяется состав команды.

### sources.docs (локальные документы)

| Параметр | Смысл |
|---|---|
| `paths` | каталоги или файлы относительно `KB_HOME` |
| `recursive` | обходить вложенные папки |
| `chunk_chars`, `max_chars` | нарезка |
| `extensions` | `[docx, pdf, md, txt, html]` |

### sources.meetings

Расшифровки встреч, уже выгруженные на диск:

```yaml
sources:
  meetings:
    room_url: ''
    chunk_chars: 1400
    sources: [{path: transcripts, kind: bitlink_full}]
```

---

## 1c — предметная область (опционально)

Нужна, только если хотите карточки требований (`kb.cli fr`) и состав метаданных
конфигурации (`kb.cli meta`, `kb.cli req`). Без этих файлов механика работает: коды
просто не распознаются.

```yaml
1c:
  extension_label: доработка   # как называть доработки в карточках
  fr_ref: ''                   # JSON: [{code, section, desc, crit}]
  ft_ref: ''                   # JSON: [{code, name, dept, desc}]
  chtz_base: ''                # реестр ЧТЗ: [{code, fr, objects, ntz_objects}]
  config_index: ''             # кэш состава метаданных
  erp_xml: ''                  # каталог XML-выгрузки конфигурации
  code_pattern: '\b([А-ЯЁA-Z]{2,4})[.\-]?(\d{2,3}(?:\.\d{1,2})?)\b'
```

Пути относительные считаются от `KB_HOME`; абсолютные — как есть.

---

## pipeline — ночной прогон

```yaml
pipeline:
  steps:
    - {num: 1, title: Confluence, cmd: ['{python}', '-m', 'kb.ingest_confluence'],
       requires: confluence, quick_args: ['--limit', '10']}
    - {num: 2, title: Почта, cmd: ['{python}', '-m', 'kb.ingest_mail', '--since', '{since_14d}'],
       requires: mail, python_key: mail_python, env: {PYTHONPATH: ''}}
```

Подстановки: `{python}`, `{mail_python}`, `{home}`, `{today}`, `{since_14d}`, `{since_30d}`.

Поля шага: `num` (порядок, может быть дробным), `title`, `cmd` (список аргументов),
`requires` (имя источника: шаг пропускается, если источник не настроен), `quick_args`
(добавляются в режиме `--quick`), `full_args` (в обычном режиме), `env` (доп.
переменные), `python_key` (`python` или `mail_python`).

---

## scopes — именованные срезы поиска

Встроенные срезы есть всегда: `почта`, `почта-отправленные`, `почта-входящие`, `чат`,
`переписка`, `confluence`, `встречи`, `весь-корпус`.

Свои добавляются так:

```yaml
scopes:
  - key: документы
    label: 'Документы проекта (docx/pdf)'
    params: {source: doc}
    names: [документы, доки, docs]
```

Параметры (`params`): `source` (тип корпуса или список), `origin` (подстрока по подтипу),
`project` (`*` — все, `!Метка` — всё кроме), `folder` (`INBOX`/`SENT`), `lemma_like`
(подстрока по леммам текста).

Использование: `python -m kb.cli search "запрос" --scope документы`.

---

## chunking

```yaml
chunking:
  confluence_chars: 1800
  meetings_chars: 1400
  min_text_mail: 40
  min_text_confluence: 80
```

Меньше фрагмент — точнее поиск, но ответ фрагментарнее. Ориентир: 800–1800 символов
для прозы, 400–900 для таблиц.

---

## runtime

```yaml
runtime:
  python: ''            # интерпретатор для шагов (пусто — текущий)
  mail_python: ''       # отдельный интерпретатор для почты (exchangelib в другом venv)
```

---

## Проверка после правки профиля

```bash
python -m kb.cli doctor        # профиль читается, источники видны
python -m kb.night_run --dry-run   # план шагов и подставленные команды
```

Профиль перечитывается на каждом запуске процесса; в живом процессе (TUI, бот) —
`kb.project_config.reload()`.
