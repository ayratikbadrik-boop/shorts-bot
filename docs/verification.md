# Отчёт о проверке (волны 1–3b)

> Пути к модулям в разделах 1–7 актуализированы под пакет `shorts_bot/` (этап 2,
> 22.12.2026): исторические результаты волн сохранены как есть, актуальные итоги
> рефакторинга — в разделе 8.

Проверка выполнена 20.12.2026 локально, **без сети и без публикаций**, после волн 1–3b
(коммиты `f23fb90`, `d544945`, `d14c108`, `f34858c`, `b754fc7`). Рабочая папка проекта при
проверке не менялась; все ручные запуски выполнялись в отдельной временной папке
(`%TEMP%\verify-shorts-docs`), поэтому `state.json`, `runs/` и `run_summary.json` в
репозиторий не попадали.

## 1. Автоматические проверки

| Команда (из `.sync-repo`) | Результат |
|---|---|
| `python -X utf8 -m unittest discover -s tests` | `Ran 857 tests in 6.127s`, `OK (skipped=23)`, код возврата 0 |
| `python -m ruff check .` | `All checks passed!`, код возврата 0 |

## 2. Ручные проверки CLI

### Как запускалось

- Python 3.12, `cwd` — временная папка, `PYTHONPATH` не задавался, все данные (state, runs,
  run_summary.json, run.log) оставались во временной папке.
- В локальном окружении не установлен `moviepy`, поэтому прямой запуск `generate_short.py`
  падает на импорте: `ModuleNotFoundError: No module named 'moviepy'` (`shorts_bot/media/gs_clips.py:44`).
  Для CLI-проверок использовалась та же заглушка, что и в unit-тестах, —
  `tests/_stubs.py:install_moviepy_stub()` (временный runner: `sys.path` на репозиторий,
  `runpy.run_path("generate_short.py", run_name="__main__")`). На поведение проверяемых
  веток publish-only это не влияет: сеть и рендер не вызывались.
- Токены площадок из окружения намеренно не передавались.

### Фактические результаты

| # | Команда | Код | Ключевые строки вывода |
|---|---|---|---|
| 1 | `generate_short.py --help` | 0 | `usage: generate_short.py [-h] [--dry-run] [--stage {all,script,publish}] [--run-id RUN_ID] [--run-dir RUN_DIR]`; в help: `publish — только публикация из runs/<run_id>/manifest.json без генерации и рендера (--run-id <id>, иначе самый свежий прогон)`; `--run-dir ... (приоритет над --run-id)` |
| 2 | `--stage publish --dry-run` (без `runs/`) | 1 | stderr: `Ошибка: нет папки прогонов runs — сначала нужен обычный прогон`; в `run_summary.json`: `status: failed`, `stage: publish`, `exit_code: 1`, `error` совпадает, `run_id: ""` |
| 3 | `--stage publish --run-id nonexistent` | 1 | stderr: `Ошибка: прогон не найден: нет папки runs\onexistent (прогонов с манифестом нет)`; `run_summary.json`: `run_id: nonexistent`, `status: failed`, `exit_code: 1` |
| 4 | `--stage publish --dry-run` с `runs/verify-run-1/manifest.json` (без `--run-id`) | 0 | `[publish] выбран самый свежий прогон: run_id=verify-run-1 (runs\verify-run-1)`; `[dry-run] план публикации run verify-run-1 «Проверочная тема без сети»:`; `[dry-run] YouTube (youtube): опубликую runs\verify-run-1\video_ru.mp4 (lang=ru, обложка=None)`; `[dry-run] VK: пропущу — нет VK_COMMUNITY_TOKEN`; `[dry-run] Telegram: пропущу — нет TG_BOT_TOKEN / TG_CHAT_ID`; `[dry-run / stage] публикация пропущена`, `Причина: dry-run`. `state.json` не создан; `run_summary.json`: `status: ok`, `stage: publish`, `exit_code: 0`, `run_id: verify-run-1` |
| 5 | `--stage publish --dry-run --run-id verify-run-1` с битым `state.json` (`{broken json`) | 0 | `state: файл повреждён (JSONDecodeError: Expecting property name enclosed in double quotes: line 1 column 2 (char 1)) — сохранён как state.json.corrupt, состояние начинается заново`; план публикации напечатан; появился `state.json.corrupt`, новый `state.json` не создан |
| 6 | `--stage publish --dry-run --run-id verify-old --run-dir <абс. путь к runs\verify-run-1>` | 0 | `--run-dir` приоритетнее `--run-id`: `[publish] run_id=verify-run-1 (...)`; план напечатан, хотя `verify-old` без манифеста |
| 7 | `--stage publish --dry-run` без `--run-id`, когда в `runs/` есть `verify-old` (без манифеста) и `verify-run-1` (с манифестом) | 0 | `[publish] выбран самый свежий прогон: run_id=verify-run-1 (runs\verify-run-1)` — каталоги без `manifest.json` при автовыборе пропускаются |
| 8 | То же, но самый свежий каталог `verify-bad` содержит битый `manifest.json` (`{oops`) | 1 | stderr: `Ошибка: манифест повреждён (runs\verify-bad\manifest.json): JSONDecodeError: Expecting property name enclosed in double quotes: line 1 column 2 (char 1)` |
| 9 | `--stage publish --dry-run --run-id verify-run-1` при state, где YouTube уже `ok` для этого `run_id` (state пишет `record_publication`, `RUNS_DIR` указывает на временный `runs/`) | 0 | `[dry-run] YouTube (youtube): пропущу — уже опубликован`; `state.json` после dry-run не изменился |
| 10 | `--stage publish --dry-run --run-id verify-run-1` с пустым `state.json` (`{}`) | 0 | план публикации напечатан, ошибок нет (отсутствие `topics_used` publish-only не мешает) |
| 11 | `--stage publish --dry-run --run-id verify-old` (каталог без манифеста) | 1 | stderr: `Ошибка: в прогоне verify-old нет manifest.json (runs\verify-old\manifest.json): прогон сделан до появления манифеста — publish-only невозможен` |
| 12 | `--stage publish --dry-run --run-dir runs\verify-old` | 1 | stderr: `Ошибка: в папке прогона нет manifest.json: <...>\runs\verify-old` |
| 13 | Миграция журнала тем: `STATE_PATH=<temp>\mig\state.json` (`{}`), в `cwd` — `used_topics.txt` из двух строк, вызов `gs_topics.read_used_topics()` | 0 | `Журнал тем: перенесено из used_topics.txt в state.json: 2`; результат `['Тема из старого файла', 'Вторая тема']`; в `state.json` появился `"topics_used"` с обеими темами и меткой времени |

Полный `--dry-run` (стадия `all`) **не запускался**: по коду `main()` до публикации вызывает
`_check_secrets()`, `_choose_topic()` (YandexGPT / HF) и `_write_script()` — это сетевые
вызовы платных API, поэтому офлайн-безопасной проверки полного прогона нет. `--stage script`
по той же причине тоже сетевой.

## 3. Что покрыто юнит-тестами

| Граничный случай | Где покрыто |
|---|---|
| Битый `state.json` (бэкап в `.corrupt`, старт с чистого состояния) | `tests/test_gs_state.py`: `load_corrupt_backs_up`; вручную — п. 5 выше |
| `state.json` без `topics_used`, миграция из `used_topics.txt` | `tests/test_gs_topics.py`: `read_migrates_legacy_file_into_state_once`, `save_writes_state_only_not_legacy_file`, `read_respects_memory_limit`; `tests/test_gs_state.py`: `import_used_topics_merges_and_is_idempotent`, `add_dedupe_case_insensitive_and_order`; вручную — п. 13 |
| Превышение лимита/квоты площадкой (YouTube upload limit / quotaExceeded) | `tests/test_gs_publish.py`: `quota_reason_upload_limit_skipped`, `quota_reason_quota_exceeded_skipped`, `quota_text_number_of_videos_skipped`, `quota_text_exceeded_your_quota_no_reason_skipped`, `quota_text_exceeded_your_quota_case_insensitive` |
| Отсутствие манифеста, битый манифест, невалидный `run_id`, пустой `runs/` | `tests/test_publish_stage.py`: `error_when_run_id_missing`, `error_when_manifest_missing`, `error_when_no_runs_dir`, `error_when_no_run_has_manifest`, `error_on_invalid_run_id`; выбор прогона: `latest_run_selected_when_run_id_omitted`, `explicit_run_id_selects_older_run`, `run_dir_option_overrides_run_id`; вручную — п. 2–4, 6–8, 11, 12 |
| Манифест: запись, обложки, dry-run без записи, publish-only без тяжёлых стадий, EN/`yt_made_for_kids` из манифеста | `tests/test_publish_stage.py`: `manifest_created_and_thumbs_persisted`, `dry_run_does_not_write_manifest`, `manifest_write_failure_does_not_break_publish`, `publish_only_does_not_call_heavy_stages`, `youtube_en_from_manifest_not_env`, `yt_made_for_kids_applied_from_manifest_and_restored`, `dry_run_plan_and_no_publisher_calls`, `roundtrip_normal_publish_then_publish_only` |
| Частичный сбой публикации и повторный запуск (дублей нет, упавшая площадка дозапускается) | `tests/test_publish_idempotency.py` (9 тестов): `partial_failure_then_rerun_no_duplicates`, `partial_failure_does_not_block_early_exit_after_resume`, `crash_mid_publication_keeps_earlier_success`, `failed_youtube_is_retried`, `en_published_once_then_skipped`, `ru_fallback_then_en_retried_without_ru_duplicate`, `legacy_youtube_ok_without_lang_blocks_en_duplicate`, `effective_platforms_uses_youtube_en_for_en_plan`, `early_exit_waits_for_en_when_only_ru_published`; `tests/test_publish_stage.py`: `idempotent_skips_published_and_retries_failed`, `failed_platform_retried_partial_status`, `nothing_published_gives_failed_status`; `tests/test_gs_state.py`: `partial_success_recorded_per_platform`, `failed_platform_alone_is_not_published`, `ok_never_downgraded_and_idempotent`; `tests/test_generate_short_stages.py`: `partial_success_skips_already_published_platform`, `failed_platform_recorded_as_failed`, `partial_platforms_resume_without_cooldown_skip` |
| Блокировка `state.json` (lock-файл), параллельные потоки/процессы, stale-lock, ретраи `os.replace` | `tests/test_state_lock.py` (16 тестов): `lock_acquired_and_released`, `lock_released_on_exception`, `reentrant_same_thread`, `nested_state_ops_do_not_deadlock`, `timeout_when_locked_by_other_process`, `waits_for_lock_and_acquires_after_release`, `stale_lock_is_broken`, `release_does_not_remove_foreign_lock`, `parallel_threads_no_lost_updates`, `parallel_processes_no_lost_updates`, `save_retries_permission_error_on_replace`, `lock_env_settings_parsed`, `youtube_en_ok_covers_youtube`, `youtube_ru_does_not_block_en_retry`, `youtube_legacy_without_lang_blocks_en_duplicate`, `youtube_ru_failed_does_not_block_retry` |
| Таймаут стадии (общий и `STAGE_TIMEOUT_<STAGE>`, кооперативные проверки, текст ошибки) | `tests/test_stage_policy.py` (41 тест): `timeout_off_by_default`, `timeout_specific_overrides_common`, `timeout_per_stage_env_names`, `timeout_message_text`, `deadline_check_raises_clear_text`, `timeout_post_check_raises_stage_timeout`, `timeout_cooperative_inside_stage`, `nested_run_stage_restores_deadline`, `images_stage_timeout_before_first_frame`, `clips_stage_timeout_before_first_scene`, `publish_stage_timeout_between_platforms`, `main_timeout_failed_summary` |
| Неретраибельная ошибка (programming errors, квоты/пропуски, бюджет, `StageTimeout`, `publish`) | `tests/test_stage_policy.py`: `programming_errors_not_retryable`, `keyboard_interrupt_and_system_exit_not_retryable`, `stage_timeout_not_retryable`, `budget_errors_not_retryable`, `skip_and_publish_exceptions_not_retryable`, `publish_never_retryable`, `value_error_not_retried`, `keyboard_interrupt_not_retried`, `budget_error_not_retried`, `publish_not_retried`, `script_retries_only_network_errors`, `script_network_retried_runtime_not`, `main_script_network_error_retried`, `main_script_failure_summary_retries_empty` |
| Ретраи исчерпаны (и успешный повтор с backoff) | `tests/test_stage_policy.py`: `default_retries_is_one`, `retries_zero_env`, `publish_forced_zero_retries`, `backoff_grows_and_caps`, `normal_path_single_call_no_sleep`, `retry_then_success_backoff_5_and_10`, `exhaustion_reraises_original_and_counts_retry`, `main_retry_then_success_records_retries`, `main_exhaustion_failed_summary`, `main_success_has_empty_retries` |
| Слой настроек `gs_settings` / фасад `gs_env` / `.env` | `tests/test_gs_settings.py` (17), `tests/test_gs_env.py` (9), `tests/test_gs_dotenv.py` (5) |
| TG-уведомления: включены по умолчанию, `off` выключает, экранирование, маскирование токенов | `tests/test_gs_notify.py` (12): `default_on`, `default_on_sends_via_mocked_requests`, `default_on_without_credentials_skips`, `env_off_disables`, `env_on_explicit`, `disabled_skips`, `escapes_html`, `masks_token_on_http_error`, `masks_token_on_exception`, `failure_escapes`, `non_str`, `flag` |
| `run_summary.json` (успех/ошибка стадии/частичный сбой/ошибка записи) | `tests/test_generate_short_stages.py`: `script_stage_writes_run_summary`, `script_failure_writes_failed_summary`, `summary_write_error_does_not_crash`, `partial_failure_summary_lists_platforms`; `tests/test_stage_policy.py`: `main_success_has_empty_retries`, `main_retry_then_success_records_retries`, `main_exhaustion_failed_summary`, `main_timeout_failed_summary`; `tests/test_publish_stage.py`: `nothing_published_gives_failed_status` |
| Разгруженные модули (реэкспорты `gs_publish`, общие HF-хелперы, Gradio-клиент) | `tests/test_hf_common_refactor.py` (7): `gradio_client_reexport`, `common_reexports`, `common_is_leaf`, `animate_trusted_hosts_uses_patched_spaces_list`, `animate_spaces_list_env`, `image_spaces_list_env`, `mask`; `tests/test_gs_publish.py` (86); `tests/test_generate_short_stages.py`: `stage_help_explains_publish_is_manifest_only` |
| Зависимости и workflow-гарды (точные пины, `pip-audit`, lock с хешами, Dependabot только для docs и т. п.) | `tests/test_requirements_and_audit.py` (11): `exact_pins_present`, `old_wide_ranges_removed`, `pip_audit_is_pinned`, `audit_is_blocking`, `ignore_list_supported`, `torch_checked_separately_via_osv`, `install_uses_hashes_and_binary_only`, `requirements_rotate_file_pinned_with_hashes`, `pip_cache_enabled`, `docs_only_changes_ignored`, `test_pins_satisfy_requirements`; `tests/test_workflow_guards.py` (9) |

Всего в наборе 857 тестов (`unittest discover`), 23 пропущено (skip) — пропуски относятся к
опциональным окружениям/заглушкам, а не к падениям.

## 4. Не проверено в этом проходе

- **Реальный прогон в GitHub Actions** (`shorts.yml` / `tests.yml`, загрузка артефакта
  `run-summary`, `if: always()`, retention 7 дней, job `dependency-audit` с `pip-audit`) — не
  запускался, проверены только сами файлы workflow юнит-тестами.
- **Сетевые публикации** на YouTube, VK и в Telegram и реальные вызовы API (включая токены) —
  запрещены условиями проверки; publish-only проверялся только в `--dry-run`.
- **Реальные HF-таймауты и квоты ZeroGPU**, доступность внешних Space, Kaggle-раннер —
  только mocked unit-тестами (`test_hf_resilience.py`, `test_gs_hf_image.py`,
  `test_budget_and_kaggle.py` и др.).
- **Полный `--dry-run`** пайплайна на реальных ключах — по коду сетевой (см. раздел 2).
- **Реальный рендер с `moviepy`** — локально пакет не установлен, проверялась только
  заглушка из `tests/_stubs.py`.
- **Windows-пути с кириллицей вне unittest**: `unittest` запускались из каталога с
  кириллицей в пути (`...\Рабочий стол\...`), но отдельный CLI-сценарий с `cwd` во временной
  папке с кириллицей не запускался (временная папка — латиница).
- **Установка по `requirements.lock` в реальном CI** — подключена: джоба `generate` (`shorts.yml`) ставит зависимости командой `python -m pip install --require-hashes --extra-index-url https://download.pytorch.org/whl/cpu -r requirements.lock`; актуальность лока относительно `requirements.txt` проверяет `scripts/check_lock.py` (шаг в `dependency-audit` и в `tests.yml`, тесты — `tests/test_requirements_lock.py`). Реальный `pip install` по локу в GitHub Actions без сети не проверялся.

## 5. Чистота рабочей папки

После ручных проверок в `.sync-repo` нет `run_summary.json` и `run.log`; существовавший
`state.json` не изменялся. Игнорируемый git каталог `runs/run1/manifest.json`, который
создаёт прогон unit-тестов, после проверки удалён; `git status --short` показывает только
изменённые файлы документации этого прохода (README.md, ROADMAP.md, .env.example,
docs/verification.md).

## 6. Волна 5 (локально, 20.12.2026)

- `python -X utf8 -m unittest discover -s tests` → `Ran 981 tests in 6.4s`, `OK (skipped=23)`; `python -m ruff check .` → `All checks passed!`.
- Стадия `qa` (`shorts_bot/qa/gs_qa.py`; вызов в `generate_short.py` после миниатюр и до публикации, без ретраев): `QA_ENABLED` (по умолчанию on), `QA_GATE` (по умолчанию on — error-issues останавливают публикацию, текст «QA: брак — публикация остановлена — …»); отчёты `runs/<run_id>/qa_{ru,en}.json`; сводка в `run_summary.json` → `qa`.
- LUFS-цель QA по умолчанию приведена к рендеру loudnorm: `DEFAULT_LUFS_TARGET = -14.0` (было −16).
- Адаптивный темп TTS (`gs_tts.tts_words_per_sec`/`record_tts_speed`, `<TTS_CACHE_DIR>/tts_speed.json`, EMA α=0.3), бюджет слов от скорости (`gs_script.words_budget`), стадия `tts` (`_stage_tts`) с ранним fail при превышении `MAX_TOTAL_SEC`; `timings` и `cache` (hits/misses tts/images) в `run_summary.json`.
- moviepy last-frame и порядок выбора HF Space (`shorts_bot/media/gs_clips.py`, `shorts_bot/hf/gs_hf_common.py`, `shorts_bot/hf/gs_hf_image.py`, `shorts_bot/hf/gs_hf_animate.py`).
- Живые TTS/ffmpeg/сеть/платные API не вызывались — только mocked unit-тесты.

## 7. Волна 6 (локально, 20.12.2026)

- `python -X utf8 -m unittest discover -s tests` → `Ran 1031 tests in 6.9s`, `OK (skipped=23)`; `python -m ruff check .` → `All checks passed!`.
- Библиотека визуальных стилей кадров: `shorts_bot/content/gs_styles.py` + `shorts_bot/content/prompts/styles.json` (версия 1; 14 стилей: `pixar-3d`, `soft-2d`, `flat-2d`, `cinematic-3d`, `netflix-kids`, `realistic-3d`, `pastel-digital`, `neon-cyberpunk`, `watercolor`, `retro-poster`, `claymation`, `comic-ink`, `isometric-3d`, `macro-photo`; поля `id`, `title`, `visual`, `niches`). При отсутствии или поломке файла — встроенный запасной список `FALLBACK_STYLES` и предупреждение в лог. `niches` нормализуются (нижний регистр, обрезка пробелов, без пустых и повторов); Схема и синхронность `styles.json` ↔ `FALLBACK_STYLES` ↔ `gs_config.STYLES` проверяются в `tests/test_gs_styles.py`. Добавленные шаблоны: неоновый киберпанк (технологии, роботы, нейросети), акварель (путешествия, пейзажи), ретро-плакат (ретро, мода, кино), пластилиновая stop-motion (поделки, лепка), комикс (спорт, супергерои), изометрическая инфографика (деньги, финансы, бизнес), макросъёмка (микро-, кристаллы, роса).
- `PROMPT_STYLE` (`auto` по умолчанию — стиль по ключевым словам темы из `niches`, без повтора предыдущего стиля; `random` — случайный, как раньше; `<id>` — закрепить один стиль, напр. `PROMPT_STYLE=pixar-3d`; неизвестный id → предупреждение и откат в `auto`). Выбор — `gs_styles.choose_style(topic, last_id=...)` в `gs_script.make_video_prompt`; в лог пишется строка «Стиль: <title> (<id>), режим <mode>».
- `shorts_bot/infra/gs_state.py`: `last_prompt_style()` / `set_last_prompt_style()` — ключ `last_prompt_style` в `state.json` (запись под `state_lock`), чтобы стиль не повторялся между запусками; `generate_short.py` сохраняет id стиля после успешной стадии `script`.
- `shorts_bot/infra/gs_run_summary.py`: в `run_summary.json` добавлено поле `style`: `{"id", "title", "mode"}` (или `{}`, если стадия `script` не дошла).
- Новые файлы: `shorts_bot/content/gs_styles.py`, `shorts_bot/content/prompts/styles.json`, `tests/test_gs_styles.py`, `tests/test_gs_styles_integration.py`. Изменённые: `shorts_bot/content/gs_script.py`, `shorts_bot/infra/gs_state.py`, `generate_short.py`, `shorts_bot/infra/gs_run_summary.py`, `.env.example`, `README.md`, `ROADMAP.md`, `docs/verification.md`.
- Живые TTS/ffmpeg/сеть/платные API не вызывались — только mocked unit-тесты.

## 8. Этап 2: структурный рефакторинг (локально, 22.12.2026)

Работа выполнена в ветке `refactor/repo-structure` (worktree `.worktrees/repo-structure`) от
актуального `origin/main` (`266b2ba`), без сети и публикаций; `main` не изменялся, push и PR
не выполнялись.

- **Структура.** 43 модуля `gs_*.py` перенесены в пакет `shorts_bot/`:
  `infra/` (17), `hf/` (4), `media/` (11 + `kaggle_kernel_template.txt`), `content/`
  (5 + `prompts/styles.json`), `publish/` (5), `qa/` (1); `gs_cli.py` — в корень пакета.
  Точка входа `generate_short.py` осталась в корне. Импорты кода переведены на пакетные
  пути (129 замен в 33 файлах), динамические имена модулей в `gs_stage_policy` — на
  `shorts_bot.*` (`importlib.import_module`).
- **Обратная совместимость (на этапе 2).** Тогда в корне были оставлены 44 тонких shim-модуля
  `gs_*.py`: при импорте они подменяли себя модулем пакета (`sys.modules[__name__]`), при запуске
  скриптом вызывали `runpy.run_module(..., run_name="__main__")`. На этапе 3 (раздел 9) этот
  переходный слой удалён — основной код и тесты уже используют `shorts_bot`.
- **Тесты.** 41 файл: 86 импортов, 73 строковые цели `mock.patch`, 3 subprocess-строки,
  `test_gs_refactor` (пакетные модули через `importlib.import_module`), ожидание self-test
  в `test_gs_hf_image`. `test_hf_common_refactor` проверяет лист пакетных импортов по
  `common.__file__`. `patch.object`-цели и контракт атрибутов `generate_short` сохранены.
- **CI и конфигурация.** `shorts.yml`: self-test — `python -m shorts_bot.infra.gs_topics`,
  `...content.gs_tts`, `...hf.gs_hf_animate`, `...hf.gs_hf_image`; inline-импорты
  `gs_token_seal` в шагах шифрования и ротации VK refresh-токена — из
  `shorts_bot.infra.gs_token_seal`. `pyproject.toml`: `[tool.mypy].files` — 36 путей
  модулей пакета.
- **Документация.** `README.md`, `ROADMAP.md`, `docs/verification.md`,
  `docs/adr/0002-vk-refresh-token-sealing.md` обновлены под новые пути.

### Результаты проверок

| Команда (в `.worktrees/repo-structure`) | Результат |
|---|---|
| `python -X utf8 -m unittest discover -s tests -v` | `Ran 1155 tests`, `OK (skipped=23)` |
| `python -m ruff check .` | `All checks passed!` |
| `python -m mypy` | `Success: no issues found in 36 source files` |
| `python -X utf8 scripts/check_lock.py` | `OK: requirements.lock актуален: 25 пинов … записей в lock 86` |

Проверки после каждого коммита давали тот же результат (для шагов с промежуточным
состоянием рабочей копии — на чистом checkout HEAD в отдельном worktree). Живые
генерации/оживление, сетевые вызовы, публикации и реальный запуск GitHub Actions не
выполнялись. Разделы 1–7 — исторические результаты волн на 20.12.2026 (857, 981 и 1031
тест соответственно), они не пересчитывались.

## 9. Очистка корня репозитория (22.12.2026)

Ветка `chore/clean-root` (от `origin/main` = `b51367b`): удалены все 44 корневых shim-модуля
`gs_*.py` — после этапа 2 они оставались в корне только для обратной совместимости и не
содержали собственной логики. В корне остались:

- каталоги `.github/`, `docs/`, `scripts/`, `shorts_bot/`, `tests/`;
- точка входа `generate_short.py`;
- стандартные файлы проекта: `README.md`, `ROADMAP.md`, `pyproject.toml`, `requirements.txt`,
  `requirements.lock`, `.env.example`, `.gitignore`, `.gitattributes`;
- рабочие данные бота: `state.json`, `used_topics.txt` (их коммитит job `save-state`).

Весь код — в `shorts_bot/` по подпакетам; импорт и запуск модулей — только через пакет
(`from shorts_bot.<пакет> import gs_<модуль>`, `python -m shorts_bot.<пакет>.gs_<модуль>`).
Запуск `python generate_short.py` сохранён. Плоские `import gs_*` и `python gs_*.py` больше
не поддерживаются: от переходного слоя сознательно отказались ради чистого репозитория.
`README.md` и `ROADMAP.md` обновлены (упоминания shim-модулей убраны). CI, тесты и
`pyproject.toml` правок не потребовали — после этапа 2 они уже использовали пакетные пути.

### Результаты проверок

| Команда (в `.worktrees/repo-structure`) | Результат |
|---|---|
| `python -X utf8 -m unittest discover -s tests -v` | `Ran 1155 tests`, `OK (skipped=23)` |
| `python -m ruff check .` | `All checks passed!` |
| `python -m mypy` | `Success: no issues found in 36 source files` |
| `python -X utf8 scripts/check_lock.py` | `OK: requirements.lock актуален: 25 пинов … записей в lock 86` |
| `python -X utf8 -m shorts_bot.infra.gs_topics --self-test` | `gs_topics blacklist self-test: 74/74 OK` |
| `python -X utf8 generate_short.py --help` | справка точки входа, код возврата 0 |

Живые генерации/оживление, сетевые вызовы и публикации не выполнялись. Изменения
опубликованы в `main` (fast-forward, без отдельной ветки на GitHub).

## 10. Локальные улучшения (22.12.2026)

Работа велась в локальной ветке `feature/local-improvements` (от `main` = `518a0f2`,
клон `.worktrees/repo-structure`), каждый шаг — отдельный коммит. Ничего не
публиковалось в GitHub (`git push`, PR и merge не выполнялись); реальные генерации,
оживление, публикации и сетевые вызовы в тестах не использовались.

### 10.1. Оркестратор вынесен в пакет

- Тело `generate_short.py` перенесено в `shorts_bot/pipeline.py` без изменения логики;
  в корне осталась тонкая точка входа с прежним CLI, стадиями и кодами возврата:
  `--help`/`--check-config` обслуживает `shorts_bot.gs_cli` до импорта пайплайна.
- Ленивые циклические импорты в подсистемах переведены с `generate_short as gs` на
  `shorts_bot.pipeline as gs`: 25 мест в 6 модулях (`content/gs_topic_choice.py`,
  `infra/gs_logging.py`, `infra/gs_run_summary.py`, `media/gs_animate_batch.py`,
  `media/gs_duration_fit.py`, `publish/gs_publish_stage.py`) и 4 ленивых
  `from generate_short import ...` (`gs_cli.py`, `gs_run_summary.py`, `gs_duration_fit.py`,
  `gs_publish_stage.py`). На `main` упоминаний импорта `generate_short` в подсистемах
  было 29 (в ROADMAP фигурировало «7 модулей» — по факту 6); на HEAD — 0.
- Импорты и цели `mock.patch` в тестах (`tests/test_generate_short_stages.py`,
  `test_gs_refactor.py`, `test_stage_policy.py`, `test_budget_and_kaggle.py`,
  `test_config_check.py`, `test_duration_fit.py`, `test_gs_styles_integration.py`,
  `test_hf_anim_parallel.py`, `test_publish_idempotency.py`, `test_publish_stage.py`)
  указывают на `shorts_bot.pipeline`; `pyproject.toml` (`[tool.mypy].files`, ruff)
  дополнен путём `shorts_bot/pipeline.py`.
- Публичные контракты сохранены: `python generate_short.py ...`,
  `shorts_bot.<пакет>.gs_*`, `python -m shorts_bot.<пакет>.gs_<модуль>`. Корневые
  shim-модули `gs_*.py` не возвращались. `test_gs_refactor.py` проверяет, что в корне
  из Python-файлов остался только `generate_short.py` и что `generate_short` —
  алиас `shorts_bot.pipeline`.

### 10.2. Профилирование и оптимизация рендера

Подробный отчёт с методикой и замерами — `docs/RENDER_PROFILING.md`. Стенд —
`scripts/profile_render.py` (синтетический RU-ролик и матрица `gs_render`: 5 сцен,
3:4→9:16, 4:5→9:16, 9:16→9:16, 1:1→9:16 × 3:4→9:16, 16:9→9:16). Узкое место:
попиксельный Python-композит сцен (base-paste + RGBA-alpha в циклах) — ~210 из ~226 с
в `assemble_and_render`. Решения: `shorts_bot/media/gs_compose.py` — FFmpeg-композит
базы с RGBA-оверлеями из готовых PNG (включён по умолчанию, `RENDER_FAST=0/off`
возвращает прежний Pillow-путь) и базовый слой сцен-подложек в один проход `gs_render`
(включён по умолчанию, `RENDER_BASE_SINGLE_PASS=0/off` возвращает прежний путь).
Итог на стенде: `assemble_and_render` 225,9→44,3 с (×5,10), сцены 210,8→27,7 с (×7,60),
весь стенд 229,7→48,2 с (×4,77); PSNR неподвижного слоя 45,51 дБ, SSIM 0,99607,
разрешение/частота/звук без изменений.

### 10.3. Интерполяция кадров до 60 fps

`ANIM_INTERP_FPS` (по умолчанию `0`/выкл; целое 24–120, например `60`) — в
`shorts_bot/media/gs_animate_batch.py::_upscale_anim` клипы оживления после апскейла
прогоняются через `minterpolate` (`fps=<N>:mi_mode=mci:mc_mode=aobmc:me_mode=bidir:vsbmc=1`)
и кодируются прежними параметрами (`libx264 -crf 17 -preset veryfast -pix_fmt yuv420p`,
звук copy). `ANIM_UPSCALE=off` при заданном `ANIM_INTERP_FPS` оставляет только
интерполяцию. При выключенной опции команда ffmpeg в точности прежняя. `gs_config_check`
валидирует значение; `.env.example`, `README.md`, `ROADMAP.md` обновлены. Тесты —
`tests/test_anim_interp.py` (моки subprocess, без сети и реального оживления);
вне тестов проверено реальным ffmpeg: 270×480 30 fps 0,5 с → 1080×1920 60 fps.

### 10.4. Новые шаблоны стилей

В `shorts_bot/content/prompts/styles.json` добавлено 7 шаблонов (всего 14):
`neon-cyberpunk`, `watercolor`, `retro-poster`, `claymation`, `comic-ink`,
`isometric-3d`, `macro-photo`. Синхронизированы `FALLBACK_STYLES` в
`shorts_bot/content/gs_styles.py` и `STYLES` в `shorts_bot/infra/gs_config.py`;
`_normalize_styles` дедуплицирует `niches`. Тесты в `tests/test_gs_styles.py` покрывают
валидацию, авто-подбор по нишам, выбор по фиксированному id и дедупликацию. Новые
площадки публикации не добавлялись.

### 10.5. Переход на pytest

- `pyproject.toml`: `[tool.pytest.ini_options]` (`minversion = "8.0"`,
  `testpaths = ["tests"]`, `python_files = ["test_*.py"]`,
  `addopts = "-ra --strict-markers --strict-config"`, `norecursedirs`).
- CI: `.github/workflows/tests.yml` — шаги `Install pytest` (`pytest==9.2.0`) и
  `Run tests` (`python -X utf8 -m pytest`); `.github/workflows/shorts.yml` — шаг
  `Unit tests (pytest)` (`python -m pip install "pytest==9.2.0"` и `python -X utf8 -m pytest -q`).
  `pytest` — тестовая зависимость и в `requirements.txt` не входит (как `ruff`/`mypy`;
  `scripts/test_requirements.py` проверяет ровно 5 тестовых пинов из `requirements.txt`).
- Guard-тесты `tests/test_workflow_guards.py` обновлены: проверяют `python -X utf8 -m pytest`
  и пин `pytest==9.2.0` в CI и отсутствие `-m unittest discover` в workflow генерации.
- Переведено на нативный pytest (функции, `parametrize`, `pytest.raises`, фикстуры
  `tmp_path`/`monkeypatch`; 9 файлов): `tests/test_anim_interp.py`, `tests/test_gs_compose.py`,
  `tests/test_gs_styles.py`, `tests/test_workflow_guards.py`, `tests/test_requirements_and_audit.py`,
  `tests/test_gs_env.py`, `tests/test_gs_config.py`, `tests/test_duration_fit.py`,
  `tests/test_gs_dotenv.py`. Сохранены все прежние сценарии (включая реальный
  ffmpeg-smoke в `test_gs_compose.py`).
- Остальные 37 файлов `tests/test_*.py` (из 46) остаются на `unittest.TestCase`
  и собираются/исполняются pytest без изменений; штатная команда набора —
  `python -X utf8 -m pytest`.

### 10.6. Ограниченно-параллельные генерация изображений и TTS (ветка feature/parallel-media)

- Флаги `IMAGES_PARALLEL` и `TTS_PARALLEL` — целое число воркеров `1`–`4`,
  дефолт `1` (прежний последовательный путь без пула). Нечисловое, пустое или
  меньшее `1` значение логируется и заменяется на `1`; больше `4` — ограничивается
  `4`; `--check-config` показывает оба значения и сообщает об ошибке при значении
  вне `1`–`4` (с указанием фактически используемого безопасного значения).
- Изображения (`shorts_bot/pipeline.py`, `_stage_images`): при `IMAGES_PARALLEL > 1`
  сцены готовятся в `ThreadPoolExecutor(max_workers=IMAGES_PARALLEL)` с окном не
  более `IMAGES_PARALLEL` одновременных задач (при одной сцене пул не создаётся).
  Перед запуском каждой новой сцены в главном потоке и в начале воркера
  проверяются `_check_stage_deadline` и `_pipeline_left < _MIN_PIPELINE_LEFT`; при
  исчерпании бюджета новые сцены не запускаются (уже запущенные дорабатывают),
  пропущенные сцены логируются один раз (с минимального индекса), поэтому
  пропускается тот же хвост сцен, что и в последовательном режиме. Последняя
  CTA-сцена при `n > 1` переиспользует `img{cta_idx-1}.png` в главном потоке после
  пула. Результаты и `st.items_ru` собираются по индексам сцен, а
  `gs_cache.record_cache_hit/miss("images")` пишет главный поток по
  `expected_hit` из `_probe_image_cache` в порядке сцен. Исключения воркеров
  копятся, новые сцены после ошибки не запускаются, уже запущенные дорабатывают,
  затем пробрасывается исключение сцены с минимальным индексом — стадия падает и
  ретраится `stage_policy`, как и раньше. При `IMAGES_PARALLEL=1` (или одной сцене)
  выполняется прежний последовательный цикл.
- TTS (`shorts_bot/pipeline.py`, `_stage_tts`): при `TTS_PARALLEL > 1` вызовы
  `_tts.tts` + `mp3_to_wav` + `trim_wav_edges` + `_wav_duration` выполняются в пуле
  по сценам (одна сцена — один поток; при одной сцене пул не создаётся) с окном не
  более `TTS_PARALLEL` одновременных сцен: новая сцена подаётся только пока нет
  ошибок, после первой ошибки уже запущенные дорабатывают, новые не запускаются,
  затем пробрасывается исключение сцены с минимальным индексом. Результаты
  собираются по индексам сцен.
  `durs`, `total_words`, `total_audio_sec`, `record_tts_speed(...)`, печать
  хронометража и проверка `MAX_TOTAL_SEC` — после пула в прежнем порядке. Пустое
  аудио сцены — `RuntimeError` из воркера. При `TTS_PARALLEL=1` — прежний цикл.
- Потокобезопасность: счётчики `gs_cache` — под `_CACHE_STATS_LOCK`; предохранители
  `gs_hf_image` (`_quota_exhausted`, `_dead_spaces`, `_fail_streak`,
  `_last_ok_space`) — под `_STATE_LOCK` (успешная генерация снимает Space с пометки
  мёртвого); запись `img{i}.png` и кэша изображений в
  `gs_clips` — атомарная (уникальный временный файл в том же каталоге + `os.replace`);
  в `gs_tts` — лок на ключ кэша, лок файла скорости, `RLock` вокруг загрузки и
  синтеза Silero (Yandex-сцены при этом синтезируются параллельно; внутренний пул
  реплик `_tts_yandex` не менялся).
- Тесты: `tests/test_parallel_media.py` (только моки, без сети) — последовательный
  режим, реальная параллельность через `threading.Event`, лимит воркеров, порядок
  результатов при медленной первой сцене, проброс ошибки воркера (в том числе
  прекращение подачи новых сцен окна после ошибки для изображений и TTS), кэш-учёт и
  CTA-reuse, исчерпание бюджета, TTS-итоги и `record_tts_speed`/`MAX_TOTAL_SEC`,
  Silero под локом; плюс проверки атомарной записи и локов в `tests/test_gs_cache.py`,
  `tests/test_gs_hf_image.py`, `tests/test_gs_clips.py`, `tests/test_gs_tts.py`,
  `tests/test_config_check.py`.
- Не трогались: `HF_ANIM_PARALLEL` (по-прежнему 2) и логика оживления,
  `gs_hf_animate.py`, `run_summary`, новые площадки публикации.

### 10.7. Что не делалось

- Параллельные генерация изображений и TTS реализованы ограниченно (см. 10.6);
  поведение по умолчанию прежнее (последовательно).
- Пункт 2 из «Ближайших шагов» ROADMAP: тесты реальных веток
  `shorts_bot/hf/gs_hf_animate.py`, сводка батча оживления в `run_summary`, поднятие
  `HF_ANIM_PARALLEL` с 2 до 3 — не трогались.
- Новые площадки публикации не добавлялись.

### Результаты проверок (итог ветки)

| Команда (в `.worktrees/repo-structure`) | Результат |
|---|---|
| `python -X utf8 -m pytest` | `1350 passed, 23 skipped, 401 subtests passed in 29.95s` (pytest 9.2.0; 1350 = 1271 прежних + 79 новых в `tests/test_parallel_media.py`; 23 skip — PyNaCl/шифрование и Windows-only/сетевые ветки) |
| `python -m ruff check .` | `All checks passed!` |
| `python -m mypy` | `Success: no issues found in 38 source files` |
| `python -X utf8 scripts/check_lock.py` | `OK: requirements.lock актуален: 25 пинов … записей в lock 86` |
| `python -X utf8 scripts/test_requirements.py` | проверка 5 тестовых пинов пройдена |
| `python -X utf8 generate_short.py --help` | справка точки входа, код возврата 0 |

Живые генерации/оживление, сетевые вызовы и публикации не выполнялись; ничего не
публиковалось в GitHub.
