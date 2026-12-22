# shorts-bot

Автоматический конвейер коротких вертикальных видео: выбирает тему, пишет сценарий,
генерирует кадры и анимацию, озвучивает, собирает ролик и публикует его на площадках
(YouTube Shorts, VK Клипы, Telegram). Основной режим работы — по расписанию в
GitHub Actions, с ручным запуском и локальным запуском из командной строки.

## Что делает

1. **Тема** — LLM (YandexGPT; провайдеры в `gs_llm.py`) выбирает тему с антиповтором:
   дословные повторы, похожие формулировки и «остывшие» темы отсекаются по журналу.
2. **Сценарий** — 6 сцен: текст для озвучки, подписи на экране, промпты кадров.
3. **Картинки** — кадры 1080×1920 через HF Space (FLUX.1-schnell) или резервный провайдер.
4. **Оживление** — каждый кадр превращается в короткий клип через HF Space (ZeroGPU);
   при неудаче/исчерпании квоты возможен fallback на Kaggle (Wan2GP + LTX 2.3).
   Оживление идёт **параллельно** (`HF_ANIM_PARALLEL`, по умолчанию 2, максимум 4).
5. **Клипы** — озвучка (Silero / SpeechKit), музыка, подписи, тизеры, апскейл
   HF-клипов до 1080p (`ANIM_UPSCALE`).
6. **Рендер** — русская и (опционально) английская версия ролика, обложка, сведение
   звука до −14 LUFS, контроль качества (`gs_qa.py`).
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

Основные переключатели (полный список — в `.env.example` и `gs_config.py`):

| Переменная | Назначение |
|---|---|
| `USE_HF_ANIM` | оживление кадров через HF Space (по умолчанию `on`) |
| `USE_KAGGLE` | резервный Kaggle-батч: `off`/`on`/не задано (авто — только при наличии секретов) |
| `HF_ANIM_PARALLEL` | сколько сцен оживлять одновременно: `1`–`4` (по умолчанию `2`; `1` — последовательно) |
| `HF_FORCE_REANIMATE` | перегенерировать клипы даже при готовом кэше |
| `ANIM_UPSCALE` | апскейл HF-клипов до 1080p (по умолчанию `on`) |
| `PIPELINE_BUDGET_SEC` | бюджет пайплайна, по умолчанию 1800 с; стадии уважают абсолютный дедлайн |

### GitHub Actions

- [`.github/workflows/shorts.yml`](.github/workflows/shorts.yml) — генерация и публикация:
  запуск по расписанию (несколько cron-слотов) или вручную (`workflow_dispatch`);
  после прогона job `save-state` коммитит `state.json`, job `rotate-token` обновляет
  зашифрованный VK refresh-токен.
- [`.github/workflows/tests.yml`](.github/workflows/tests.yml) — CI: `unittest`, `ruff`,
  `mypy`, проверка `requirements.txt`/`requirements.lock`.

## Структура репозитория

```
generate_short.py          оркестратор пайплайна (9 этапов), точка входа
gs_*.py                    44 модуля: подсистемы, вынесенные из оркестратора
tests/                     unittest-набор (44 файла + заглушки); ~1100 тестов
scripts/                   служебные скрипты CI (lock-файлы, проверка requirements)
docs/                      метрики, отчёт о проверке, ADR
prompts/styles.json        стили/шаблоны подсказок
.github/workflows/         CI и расписание генерации
requirements.txt / .lock   зависимости и lock с sha256-хешами
kaggle_kernel_template.txt шаблон ядра для Kaggle-fallback
state.json, used_topics.txt  состояние публикаций и журнал тем (см. ниже)
```

Подсистемы (подробная карта модулей и импортов — в `docs/verification.md` и в истории
коммитов; файлы пока лежат в корне):

| Подсистема | Модули |
|---|---|
| Оркестрация | `generate_short.py`, `gs_cli.py`, `gs_stage_policy.py`, `gs_run_summary.py`, `gs_progress.py`, `gs_animate_batch.py` |
| Инфраструктура | `gs_settings.py`, `gs_config.py`, `gs_config_check.py`, `gs_env.py`, `gs_dotenv.py`, `gs_logging.py`, `gs_redact.py`, `gs_http.py`, `gs_state.py`, `gs_topics.py`, `gs_cache.py`, `gs_manifest.py`, `gs_token_seal.py`, `gs_pil_compat.py` |
| Контент и текст | `gs_llm.py`, `gs_script.py`, `gs_topic_choice.py`, `gs_tts.py`, `gs_styles.py`, `gs_utils.py` |
| HF и оживление | `gs_hf_animate.py`, `gs_hf_image.py`, `gs_hf_common.py`, `gs_gradio_client.py` |
| Медиа | `gs_api.py`, `gs_imaging.py`, `gs_thumbnail.py`, `gs_sound.py`, `gs_render.py`, `gs_clips.py`, `gs_captions.py`, `gs_duration_fit.py`, `gs_kaggle.py` |
| Публикация | `gs_publish.py`, `gs_publish_tg.py`, `gs_publish_youtube.py`, `gs_publish_stage.py`, `gs_notify.py` |
| QA | `gs_qa.py` |

### Оживление кадров: параллельный режим

`gs_hf_animate.py` оживляет сцены батчем через прямые HTTP-вызовы Gradio API.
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

## Тесты и проверки

```powershell
python -X utf8 -m unittest discover -s tests -v
python -m ruff check .
python -m mypy
python scripts/check_lock.py
python scripts/test_requirements.py
```

Тесты не требуют сети и реальных генераций: сетевые вызовы замоканы, moviepy
подменяется заглушкой (`tests/_stubs.py`).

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
В логах секреты маскируются (`gs_redact.py`). Не коммитьте `.env`, `*.key`, `*.pem`,
`kaggle.json`, `vk_tokens.json`.
