# 08. Эксплуатация: расписание, бэкапы, обновление

## Ночной прогон

Одна команда делает всё: обновляет источники, пересобирает эпизоды и индекс.

```bash
python -m kb.night_run --dry-run    # план шагов (ничего не запускает)
python -m kb.night_run              # полный прогон
python -m kb.night_run --quick      # проба: лимиты на ингесты, быстро
python -m kb.night_run --resume     # продолжить с последнего успешного шага
python -m kb.night_run --from 5     # начиная с шага 5
python -m kb.night_run --only 9     # только шаг 9 (например, пересборка индекса)
```

Свойства, на которые можно рассчитывать:

- **лок от параллельных запусков** (`data/night.lock` с pid живого процесса):
  второй прогон не стартует и пишет «прогон уже идёт»;
- **состояние** в `data/night_state.json` (`last_ok`), поэтому `--resume` не повторяет
  уже сделанное;
- **пропуск ненастроенных источников**: шаг с `requires: mail` не выполняется, если
  в профиле нет `sources.mail`;
- **лог** в `data/night_run_<дата>_<время>.log` (хвост вывода каждого шага).

### Расписание

**Windows (планировщик задач).** Создать `night_run.cmd`:

```bat
@echo off
chcp 65001 >nul
cd /d D:\kb\project
.venv\Scripts\python.exe -m kb.night_run >> kb\data\night_run_latest.log 2>&1
```

Затем (cmd от администратора):

```bat
schtasks /Create /TN "KB night run" /TR "D:\kb\project\night_run.cmd" /SC DAILY /ST 22:05 /F
schtasks /Run /TN "KB night run"          :: проверить немедленно
schtasks /Query /TN "KB night run" /V /FO LIST
```

**Linux/macOS (cron):**

```
5 22 * * * cd /opt/kb/project && .venv/bin/python -m kb.night_run >> kb/data/night_run_latest.log 2>&1
```

**systemd (таймер), если нужен журнал в journald:**

```ini
# /etc/systemd/system/kb-night.service
[Service]
Type=oneshot
WorkingDirectory=/opt/kb/project
ExecStart=/opt/kb/project/.venv/bin/python -m kb.night_run
User=kb

# /etc/systemd/system/kb-night.timer
[Timer]
OnCalendar=*-*-* 22:05:00
Persistent=true

[Install]
WantedBy=timers.target
```

```bash
systemctl enable --now kb-night.timer
```

## Ежедневные и по требованию

| Задача | Команда |
|---|---|
| «Всё ли живо» | `python -m kb.cli doctor` (для проверки сети — `--net`) |
| Что в индексе | `python -m kb.cli stats` (машинно: `--json`) |
| Поиск | `python -m kb.cli search "запрос"` |
| Ответ моделью | `python -m kb.cli ask "вопрос"` |
| Поручения | `python -m kb.cli tasks` / `--refresh` / `--status done` |
| Дайджест | `python -m kb.cli digest "за последнюю неделю"` |
| Расход на ИИ | `python -m kb.cli usage --days 30` |
| Интерактивный чат | `python -m kb.tui` |

## Бэкапы

Что нужно сохранять:

| Что | Почему |
|---|---|
| `project.yaml` | вся настройка проекта (текст, маленький) |
| `.env` | секреты — **храните отдельно от копий данных** |
| `kb/data/raw/` | выгрузки источников: повторный ингест возможен, но долгий |
| `kb/data/episodes_all.json` | результат нормализации |
| `kb/data/kb.sqlite`, `vectors.npy` | индекс (пересобирается, но дорого) |

Минимум, который не жалко: `project.yaml` + `.env`. Всё остальное восстановимо
повторным ингестом и сборкой.

Простой скрипт (Linux/macOS):

```bash
ts=$(date +%Y%m%d_%H%M)
tar czf /backup/kb_$ts.tgz project.yaml kb/data/episodes_all.json kb/data/raw \
    kb/data/tg_cursor.json kb/data/roster.json kb/data/threads.json
```

Важно: `.env` **не кладите** в тот же архив, который уезжает в общую папку.

Восстановление индекса без пересчёта эмбеддингов: вернуть `kb.sqlite` + `vectors.npy`
(они согласованы между собой). Если менялась модель эмбеддингов — пересобрать
(`python -m kb.cli build`), иначе поиск будет бессмысленным.

## Обновление версии

1. Сохранить `project.yaml` и `.env`.
2. Заменить каталог `kb/` новой версией кода.
3. `python -m kb.cli doctor` — проверить, что профиль читается.
4. Посмотреть `docs/`: в новых версиях могут появиться параметры профиля.
5. Пересобрать индекс, если в релиз-нотах указано изменение формата или нарезки.

Данные (`kb/data/`) обновление кода не затрагивает.

## Мониторинг здоровья

Признаки, что пора вмешаться:

- `doctor` показывает `FAIL` (ключ, каталог, индекс);
- `stats` показывает 0 фрагментов или резкое падение числа фрагментов;
- ночной лог содержит «код 1» у ингеста (смотреть stderr в логе);
- `data/night.lock` остался от убитого процесса: удалить, если pid не жив.

Простой health-check (Linux/macOS):

```bash
python -m kb.cli doctor >/dev/null && echo "KB ok" || echo "KB ТРЕБУЕТ ВНИМАНИЯ"
```

## Расходы на ИИ

`kb.cli usage` показывает, сколько токенов и денег ушло на вопросы (таблица
`llm_usage`). Основной расход — не ответы, а **пересылка контекста** при длинных
диалогах и повторные `build` без изменений. Практика:

- не пересобирать индекс без новых данных (кэш векторов не даст сэкономить, если
  тексты изменились);
- для пробных вопросов использовать дешёвую модель (`llm.cheap_model`);
- батчевые запросы (`kb.cli search "a" "b" "c"`) дешевле трёх отдельных запусков:
  модель эмбеддингов загружается один раз.
