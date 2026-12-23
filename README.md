# shorts-bot

Автоматический конвейер коротких вертикальных видео: выбирает тему, пишет сценарий,
генерирует кадры и анимацию, озвучивает, собирает ролик и публикует его на площадках
(YouTube Shorts, VK Клипы, Telegram). Основной режим работы — по расписанию в
GitHub Actions, с ручным запуском и локальным запуском из командной строки.

## Что делает

1. **Тема** — LLM (YandexGPT; провайдеры в `shorts_bot/content/gs_llm.py`) выбирает тему с антиповтором:
   дословные повторы, похожие формулировки и «остывшие» темы отсекаются по журналу.
2. **Сценарий** — 6 сцен: текст для озвучки, подписи на экране, промпты кадров.
3. **Картинки** — кадры 1080×1920 через HF Space (FLUX.1-schnell) или резервный провайдер.
4. **Оживление** — каждый кадр превращается в короткий клип через HF Space (ZeroGPU);
   при неудаче/исчерпании квоты возможен fallback на Kaggle (Wan2GP + LTX 2.3).
   Оживление идёт **параллельно** (`HF_ANIM_PARALLEL`, по умолчанию 2, максимум 4).
5. **Клипы** — озвучка (Silero / SpeechKit), музыка, подписи, тизеры, апскейл
   HF-клипов до 1080p (`ANIM_UPSCALE`).
6. **Рендер** — русская и (опционально) английская версия ролика, обложка, сведение
   звука до −14 LUFS, контроль качества (`shorts_bot/qa/gs_qa.py`).
7. **Публикация** — YouTube, VK, Telegram; статусы площадок хранятся в `state.json`,
   поэтому повторный запуск не публикует один и тот же ролик дважды.

Подробные логи прогонов и baseline-замеры — в [`docs/metrics.md`](docs/metrics.md),
отчёт о проверках — в [`docs/verification.md`](docs/verification.md).

## Быстрый старт

Нужен **Python 3.12** и `ffmpeg` в `PATH`.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env    # заполнить секреты в .env (в git не попадает)
python generate_short.py --help
```

Полезные режимы запуска:

```powershell
python generate_short.py --check-config          # проверить окружение/настройки
python generate_short.py                         # полный прогон
python generate_short.py --stage publish --dry-run   # только этап публикации, без отправки
```

Основные переключатели (полный список — в `.env.example` и `shorts_bot/infra/gs_config.py`):

| Переменная | Назначение |
|---|---|
| `USE_HF_ANIM` | оживление кадров через HF Space (по умолчанию `on`) |
| `USE_KAGGLE` | резервный Kaggle-батч: `off`/`on`/не задано (авто — только при наличии секретов) |
| `HF_ANIM_PARALLEL` | сколько сцен оживлять одновременно: `1`–`4` (по умолчанию `2`; `1` — последовательно) |
| `IMAGES_PARALLEL` | сколько кадров сцен генерировать одновременно: `1`–`4` (по умолчанию `1` — прежний последовательный путь) |
| `TTS_PARALLEL` | сколько сцен озвучивать одновременно: `1`–`4` (по умолчанию `1` — прежний последовательный путь) |
| `HF_FORCE_REANIMATE` | перегенерировать клипы даже при готовом кэше |
| `ANIM_UPSCALE` | апскейл HF-клипов до 1080p (по умолчанию `on`) |
| `ANIM_INTERP_FPS` | интерполяция кадров оживлённых клипов до N fps (`24`–`120`, обычно `60`; по умолчанию `0` — выключено, прежнее поведение) |
| `PIPELINE_BUDGET_SEC` | бюджет пайплайна, по умолчанию 1800 с; стадии уважают абсолютный дедлайн |

### GitHub Actions

- [`.github/workflows/shorts.yml`](.github/workflows/shorts.yml) — генерация и публикация:
  запуск по расписанию (несколько cron-слотов) или вручную (`workflow_dispatch`);
  после прогона job `save-state` коммитит `state.json`, job `rotate-token` обновляет
  зашифрованный VK refresh-токен.
- [`.github/workflows/tests.yml`](.github/workflows/tests.yml) — CI: `pytest`, `ruff`,
  `mypy`, проверка `requirements.txt`/`requirements.lock`.

## Структура репозитория

```
generate_short.py          тонкая точка входа (делегирует в shorts_bot.pipeline)
shorts_bot/                пакет подсистем:
  pipeline.py              оркестратор пайплайна (9 этапов)
  gs_cli.py                CLI: аргументы, этапы, publish-only
  infra/                   настройки, окружение, состояние, темы, логирование, кэш, HTTP, секреты (17)
  hf/                      Hugging Face: Gradio-клиент, общие хелперы, анимация, картинки (4)
  media/                   видео, звук, кадры, рендер, композит, Kaggle + шаблон ядра (12 + ресурс)
  content/                 LLM-текст, сценарий, выбор темы, TTS, стили + prompts/styles.json (5 + ресурс)
  publish/                 публикация в Telegram/YouTube/VK и уведомления (5)
  qa/                      контроль качества ролика (1)
tests/                     pytest-набор (43 файла test_*.py + conftest.py и заглушки); ~1210 тестов
scripts/                   служебные скрипты CI (lock-файлы, проверка requirements)
docs/                      метрики, отчёт о проверке, ADR
.github/workflows/         CI и расписание генерации
requirements.txt / .lock   зависимости и lock с sha256-хешами
state.json, used_topics.txt  состояние публикаций и журнал тем (см. ниже)
```

Подсистемы (новые импорты — `from shorts_bot.<пакет> import gs_<модуль>` или
`from shorts_bot.<пакет>.gs_<модуль> import ...`):

| Подсистема | Пакет | Модули |
|---|---|---|
| Оркестрация | корень и пакеты | `generate_short.py` (корень репозитория), `gs_cli.py` (корень пакета), `infra/gs_stage_policy.py`, `infra/gs_run_summary.py`, `infra/gs_progress.py`, `media/gs_animate_batch.py` |
| Инфраструктура | `shorts_bot/infra` | `gs_settings.py`, `gs_config.py`, `gs_config_check.py`, `gs_env.py`, `gs_dotenv.py`, `gs_logging.py`, `gs_redact.py`, `gs_http.py`, `gs_state.py`, `gs_topics.py`, `gs_cache.py`, `gs_manifest.py`, `gs_token_seal.py`, `gs_pil_compat.py` (ещё три модуля инфраструктуры — `gs_stage_policy.py`, `gs_run_summary.py`, `gs_progress.py` — отнесены к оркестрации) |
| Контент и текст | `shorts_bot/content` | `gs_llm.py`, `gs_script.py`, `gs_topic_choice.py`, `gs_tts.py`, `gs_styles.py`, ресурс `prompts/styles.json` |
| HF и оживление | `shorts_bot/hf` | `gs_hf_animate.py`, `gs_hf_image.py`, `gs_hf_common.py`, `gs_gradio_client.py` |
| Медиа | `shorts_bot/media` | `gs_api.py`, `gs_imaging.py`, `gs_thumbnail.py`, `gs_sound.py`, `gs_render.py`, `gs_compose.py`, `gs_clips.py`, `gs_captions.py`, `gs_duration_fit.py`, `gs_kaggle.py`, `gs_utils.py`, `gs_animate_batch.py`, ресурс `kaggle_kernel_template.txt` |
| Публикация | `shorts_bot/publish` | `gs_publish.py`, `gs_publish_tg.py`, `gs_publish_youtube.py`, `gs_publish_stage.py`, `gs_notify.py` |
| QA | `shorts_bot/qa` | `gs_qa.py` |

Весь код подсистем находится в пакете `shorts_bot`; старые плоские модули `gs_*.py`
из корня репозитория удалены. Импортируйте пакетные модули
(`from shorts_bot.<пакет> import gs_<модуль>` или
`from shorts_bot.<пакет>.gs_<модуль> import ...`) и запускайте их как
`python -m shorts_bot.<пакет>.gs_<модуль> ...`. Точка входа — `python generate_short.py`.

### Оживление кадров: параллельный режим

`shorts_bot/hf/gs_hf_animate.py` оживляет сцены батчем через прямые HTTP-вызовы Gradio API.
`HF_ANIM_PARALLEL` задаёт число одновременных сцен (1–4, по умолчанию 2):

- у каждого воркера свой HTTP-клиент на Space; порядок результатов всегда совпадает
  с порядком входных сцен, кэш готовых клипов (`scene{i}_anim.mp4`) сохраняется;
- исчерпание квоты ZeroGPU останавливает **новые** сцены и ретраи, уже запущенные
  сцены дожидаются и сохраняют результат; ошибка одной сцены не теряет остальные;
- Space с серией неудач помечается мёртвым до конца батча, последний удачный Space
  используется первым; переводы промптов кэшируются потокобезопасно.

Ориентир по ускорению: этап оживления занимает ~4–5 минут из ~13 минут генерации;
при независимых сценах одинаковой длительности время этапа ≈ длительность одной
сцены × ⌈N / HF_ANIM_PARALLEL⌉, т.е. 4–6 сцен при 2 воркерах ускоряются примерно
в 1,7–2 раза, при 4 — до ~2,5–3 раз (на практике — меньше из-за старта Space,
квоты и разброса длительности сцен). Дефолт 2 выбран как безопасный компромисс
против лимитов ZeroGPU.

### Изображения и озвучка: ограниченный параллелизм

По умолчанию обе стадии работают последовательно, как раньше. Включить
ограниченный пул воркеров можно переменными окружения (целое 1–4; нечисловое,
пустое или меньшее 1 значение логируется и заменяется на 1; больше 4 —
ограничивается 4):

| Переменная | Смысл | Дефолт |
|---|---|---|
| `IMAGES_PARALLEL` | число сцен, кадры которых готовятся одновременно (`1` — прежний последовательный путь без пула) | `1` |
| `TTS_PARALLEL` | число сцен, озвучиваемых одновременно (`1` — прежний последовательный путь без пула) | `1` |

- **Изображения (`IMAGES_PARALLEL`).** Пул `ThreadPoolExecutor` с окном не более
  чем из `IMAGES_PARALLEL` сцен: перед запуском каждой новой сцены, как и раньше,
  проверяются таймаут стадии и бюджет прогона (`PIPELINE_BUDGET_SEC`); при
  исчерпании бюджета новые сцены не запускаются, уже запущенные дорабатывают.
  Последняя CTA-сцена по-прежнему переиспользует кадр предыдущей (`img{i-1}.png`)
  и готовится в главном потоке после пула. `st.items_ru` и учёт кэш-хитов/промахов
  сохраняют порядок сцен. Запись `img{i}.png` и файлового кэша атомарная
  (уникальный временный файл + `os.replace`), предохранители HF Space-картинок
  (квота, мёртвые Space, серии неудач, последний удачный Space) и счётчики
  `gs_cache` защищены блокировками. Ошибка воркера пробрасывается — стадия падает
  и ретраится `stage_policy`, как в последовательном режиме.
- **Озвучка (`TTS_PARALLEL`).** Каждая сцена синтезируется целиком одним вызовом
  `_tts.tts(text, vo{i}.wav, cap_t{i}.json, lang="ru")` в воркере пула (внутренний
  пул реплик Yandex внутри `_tts_yandex` сохранён). `raw_dur` и число слов
  собираются в порядке сцен; `durs`, `total_words`, `total_audio_sec`,
  `record_tts_speed(total_words, total_audio_sec, "ru")` и проверка
  `MAX_TOTAL_SEC` выполняются после пула в прежнем порядке. Silero (локальная
  torch-модель) не потокобезопасна, поэтому её загрузка и синтез сериализованы под
  `RLock`; Yandex-сцены синтезируются параллельно. Кэш TTS использует отдельный
  лок на ключ (backend/lang/текст), запись файла скорости — под своим локом.
- `python generate_short.py --check-config` показывает оба значения и сообщает об
  ошибке при значении вне 1–4.

## Тесты и проверки

```powershell
python -m pip install pytest          # однократно; в CI ставится пином pytest==9.2.0
python -X utf8 -m pytest              # или: python -X utf8 -m pytest -v
python -m ruff check .
python -m mypy
python -X utf8 scripts/check_lock.py
python -X utf8 scripts/test_requirements.py
```

Настройки pytest — в `pyproject.toml` (`[tool.pytest.ini_options]`: `testpaths = ["tests"]`,
`addopts = "-ra --strict-markers --strict-config"`). Конверт набора — pytest: часть модулей
уже написана в нативном pytest-стиле (функции, `parametrize`, `tmp_path`), остальные
по-прежнему `unittest.TestCase` и собираются pytest без изменений; `python -m unittest`
больше не является штатной командой (в CI и workflow генерации — только pytest).

Тесты не требуют сети и реальных генераций: сетевые вызовы замоканы, moviepy
подменяется заглушкой (`tests/_stubs.py`, ставится в `tests/conftest.py`).

## Состояние и данные

- `state.json` — единственный источник истины о публикациях и темах. Файл в
  `.gitignore`, но **осознанно коммитится** job'ом `save-state` (`git add -f`), см.
  [ADR-0001](docs/adr/0001-state-and-topic-journal-in-git.md).
- `used_topics.txt` — legacy-журнал тем, лениво мигрирует в `state.json.topics_used`.
- `runs/`, `.cache/`, `ЛОГИ/`, `tmp_ru/`, `tmp_en/` — локальные рабочие артефакты,
  в git не попадают.
- VK refresh-токен хранится зашифрованным, ротация — job `rotate-token`, см.
  [ADR-0002](docs/adr/0002-vk-refresh-token-sealing.md).

## Документация

- [`docs/metrics.md`](docs/metrics.md) — baseline-метрики реальных прогонов и как их пересобрать.
- [`docs/verification.md`](docs/verification.md) — отчёт о проверках (волны 1–3b).
- [`docs/adr/`](docs/adr/README.md) — архитектурные решения (ADR-0001, ADR-0002).
- [`ROADMAP.md`](ROADMAP.md) — что сделано и что планируется дальше.

## Безопасность

Секреты (токены LLM, HF, YouTube, VK, Telegram, Kaggle) задаются только через
переменные окружения/секреты GitHub Actions и локальный `.env` (он в `.gitignore`).
В логах секреты маскируются (`shorts_bot/infra/gs_redact.py`). Не коммитьте `.env`, `*.key`, `*.pem`,
`kaggle.json`, `vk_tokens.json`.
