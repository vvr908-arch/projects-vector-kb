# 04. Почта: Exchange (EWS) и универсальный IMAP

Два коннектора, один формат выгрузки (`raw/mail/<folder>.jsonl`) — остальной
конвейер одинаковый.

| Вариант | Когда использовать | Модуль |
|---|---|---|
| **A. EWS** | Exchange 2010+ с включённым EWS (корпоративная почта) | `kb.ingest_mail` |
| **B. IMAP** | Exchange с IMAP, Gmail, Яндекс, Mail.ru, Dovecot, Zimbra | `kb.ingest_mail_imap` |

## Что попадает в базу

Одно письмо — одна запись: `folder`, `message_id`, `entry_id`, `subject`, `sender`,
`sender_name`, `to`, `cc`, `date`, `text`, `attachments` (только метаданные),
`conversation_id`.

Что делается по пути:

- **цитаты предыдущих писем вырезаются** (`cut_quotes`), при этом пересылки
  сохраняются, если внутри чужое содержательное письмо;
- **служебные рассылки отбрасываются**, если в теме и тексте нет проектных маркеров
  (`service_senders`, `service_subjects`, `project_markers`);
- **HTML приводится к тексту** (сущности раскодируются, теги снимаются);
- повторный запуск **докачивает** историю: ключ — `message_id`.

---

## Вариант A: EWS (exchangelib)

### Настройка

```yaml
sources:
  mail:
    protocol: ews
    customer_domains: ['customer.ru']
    internal_domains: ['company.ru']
    folders: [INBOX, SENT]
    since: '2026-01-01'
    timezone: Europe/Moscow
    service_senders: [noreply, no-reply, do-not-reply, notification, mailer-daemon]
    service_subjects: [undelivered, 'delivery status']
    project_markers: [название-проекта, продукт]
    owa_base: https://mail.company.ru/owa/    # для ссылок на письма (необязательно)
    own_addresses: ['me@company.ru']          # «мы в копии» (для пересылок)
    creds_file: ''                            # пусто — учётные данные из .env
```

Учётные данные в `.env`:

```
EXCHANGE_USER=DOMAIN\\user
EXCHANGE_PASSWORD=...
EXCHANGE_SERVER=mail.company.ru
EXCHANGE_EMAIL=user@company.ru
```

Альтернатива — файл, зашифрованный Windows DPAPI: укажите путь в `creds_file`,
ключи внутри файла те же (`EXCHANGE_USER`, `EXCHANGE_PASSWORD`, `EXCHANGE_SERVER`,
`EXCHANGE_EMAIL`).

### Запуск

```bash
pip install -r requirements-mail.txt        # или: python install.py --extras mail
python -m kb.ingest_mail --limit 5 --since 2026-06-01     # проба
python -m kb.ingest_mail                                  # период из профиля
python -m kb.ingest_mail --folders INBOX                  # только входящие
python -m kb.ingest_mail --since "" --limit 50             # без ограничения периода
```

Вывод:

```
INBOX: получено 120, добавлено 120, всего в файле 120 -> .../raw/mail/inbox.jsonl
SENT: получено 95, добавлено 95, всего в файле 95 -> .../raw/mail/sent.jsonl
итого писем: 215
```

### Если exchangelib стоит в другом окружении

Частая ситуация: ядро в одном venv, exchangelib — в другом. Профиль:

```yaml
runtime:
  mail_python: '%LOCALAPPDATA%/exchange-mcp/server/.venv/Scripts/python.exe'
```

Шаг почты в `pipeline.steps` тогда выполняется этим интерпретатором
(`python_key: mail_python`, см. `02-project-profile.md`).

---

## Вариант B: IMAP

Подходит, когда EWS недоступен или почта не Exchange.

### Настройка

```yaml
sources:
  mail:
    protocol: imap
    imap_host: imap.company.ru
    imap_port: 993
    imap_ssl: true
    folders: [INBOX, 'Sent Items']     # как папки называются НА СЕРВЕРЕ
    since: '2026-01-01'
    customer_domains: ['customer.ru']
    project_markers: [название-проекта]
```

Учётные данные в `.env`:

```
IMAP_USER=user@company.ru
IMAP_PASSWORD=<app-password>       # Gmail/Яндекс: пароль приложения, не основной
```

Если ящик тот же, что и для EWS, можно не дублировать: коннектор возьмёт
`EXCHANGE_USER`/`EXCHANGE_PASSWORD`.

### Запуск

```bash
python -m kb.ingest_mail_imap --list                 # какие папки есть на сервере
python -m kb.ingest_mail_imap --limit 5              # проба
python -m kb.ingest_mail_imap --folders INBOX        # только входящие
python -m kb.ingest_mail_imap                        # период из профиля
```

Первым делом сделайте `--list`: названия папок на сервере часто не `SENT`, а
`Sent`, `Sent Items`, `Отправленные` — и UTF-7-кодированные (`&BB4EQgQ,BEAEMAQyBDs-`).
Скопируйте точное имя в `folders`.

### Статус проверки

Разбор писем (декодирование заголовков `=?utf-8?b?`, извлечение адресов, HTML→текст,
вложения, даты) покрыт локальными тестами. Сетевая часть (login, search, fetch)
зависит от сервера: обязательно начинайте с `--limit 5` и `--folders INBOX`.

---

## Общие проблемы

| Симптом | Причина | Решение |
|---|---|---|
| `ModuleNotFoundError: exchangelib` | ингест запущен не тем python | поставить пакет или указать `runtime.mail_python` |
| `Unauthorized` / 401 EWS | неверный логин/пароль, нет NTLM | проверить `DOMAIN\user`, попробовать веб-доступ |
| `Autodiscover` падает | сервер не поддерживает autodiscover | коннектор использует явный `EXCHANGE_SERVER`, autodiscover отключён |
| Письма есть, `text` пустой | тело только в `text_body`, письмо как вложение | проверить одну запись; при необходимости расширить `payload_text` |
| В базе нет «исходящих» | папка называется иначе | `--folders "Sent Items"` (точное имя) |
| Писем меньше ожидаемого | фильтр служебных рассылок | ослабить `service_senders`/`service_subjects` или добавить маркер в `project_markers` |
| Дубли писем | разные `message_id` у копий (рассылка в ящик и в копию) | это нормально: письма с разными адресатами — разные записи |

## Этика и гигиена

- Индексируется **рабочая** переписка проекта. Личные темы, поздравления и рассылки
  отбрасываются правилами из профиля — их стоит уточнить под свой проект.
- `.env` и `kb/data/` не попадают в git (`.gitignore`).
- Ссылка на письмо (`owa_base`) ведёт в веб-почту: права доступа остаются прежними,
  база знаний их не ослабляет.
