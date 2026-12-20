# shorts-bot

Автоматическая генерация и публикация коротких вертикальных видео
(YouTube Shorts / VK / Telegram) по расписанию через GitHub Actions.

Полный пайплайн «от темы до публикации»:
1. выбирает тему (праздники / fallback / журнал использованных тем);
2. генерирует сценарий и промпты кадров (YandexGPT или HuggingFace);
3. генерирует картинки (HF Inference → Alice AI ART; при `USE_HF_IMAGE=on` сначала HF ZeroGPU Space) и оживляет сцены батчем (HuggingFace Space → Kaggle);
4. озвучивает сценарий (Yandex SpeechKit или Silero);
5. собирает клип (Ken Burns, субтитры, CTA, тизер);
6. публикует на YouTube, VK (пост на стену + клип) и в Telegram.

## Требования

- **Python 3.12** (imageio 2.38.x и собранные wheels требуют >=3.11).
- **ffmpeg** — используется `imageio-ffmpeg`, при его отсутствии — системный `ffmpeg` из `PATH`.
- Аккаунты: **Yandex Cloud** (YandexGPT + SpeechKit + Alice AI ART), **YouTube Data API**, **VK API**, **Telegram Bot**.
- Опционально: **HuggingFace PRO** (оживление и, отдельным флагом, картинки через ZeroGPU Space), **Kaggle** (fallback-оживление на GPU).
- Репозиторий с включёнными **GitHub Actions**.

## Локальный запуск

```bash
git clone https://github.com/ayratikbadrik-boop/shorts-bot
cd shorts-bot
python -m venv .venv
# Linux / macOS:
source .venv/bin/activate
# Windows:
# .venv\Scripts\activate
# CPU-сборка PyTorch не лежит на PyPI (version +cpu):
pip install --index-url https://download.pytorch.org/whl/cpu "torch==2.13.0+cpu"
pip install -r requirements.txt
cp .env.example .env   # заполнить секретами
python generate_short.py --dry-run   # полный пайплайн без публикации
```

Для воспроизводимой установки с хешами есть `requirements.lock` (подключён в CI — джоба `generate` в `shorts.yml` ставит зависимости из него):

```bash
pip install --require-hashes -r requirements.lock \
  --extra-index-url https://download.pytorch.org/whl/cpu
```

### Локальный `.env` и безопасная проверка

- `.env` читается при старте `generate_short.py` через `gs_dotenv.load_env_file()` (пакет `python-dotenv` есть в `requirements.txt`). Уже заданные в окружении переменные **не перетираются** (`override=False`); если файла нет или пакет не установлен — тихий no-op.
- `--dry-run` — проходит весь пайплайн (тема → сценарий → картинки → оживление → рендер), но **пропускает публикацию** на площадки.
- `--stage script` — останавливается после сценария (рендер и публикация пропущены).
- `--check-config` — проверить конфигурацию (окружение/`.env`) и выйти: отчёт «Ошибки / Предупреждения / Настройки / Секреты» (секреты — только «задан/не задан»), код 0 — ошибок нет, 1 — есть. `--help` — описание и примеры (работает и без установленного moviepy). При ошибках конфигурации обычный запуск пишет «Конфигурация: …» и выходит кодом 2 до создания прогона.
- `--stage publish` — **только публикация из манифеста** `runs/<run_id>/manifest.json` (без генерации, оживления и рендера): `--run-id <id>` выбирает прогон, `--run-dir <path>` — папку прогона (приоритет над `--run-id`), без них берётся самый свежий `runs/*` с манифестом. Нет папки/манифеста — понятная ошибка `Ошибка: ...` в stderr и код возврата 1; прогоны без манифеста (сделанные до волны 3a) publish-only не поддерживают. `--stage publish --dry-run` печатает план («опубликую …» / «пропущу — уже опубликован») без сети. Полный прогон — `--stage all` (значение по умолчанию).
- Манифест `runs/<run_id>/manifest.json` (schema_version 1) пишется в начале стадии публикации обычного прогона (при `--dry-run` не пишется): тема, заголовки/описания/теги RU/EN, пути к видео и обложкам (обложки копируются в `runs/<run_id>/thumb_ru.<ext>`, `thumb_en.<ext>`), блок `youtube` и целевые площадки. Ошибка записи манифеста только логируется и публикацию не ломает.
- Публикация идемпотентна по площадкам: после успешной площадки факт фиксируется в `state.json` (`record_publication`, отдельный ключ `youtube_en`); при частичном сбое повторный запуск не дублирует уже опубликованное и дозапускает упавшее. Запись `state.json` защищена lock-файлом (межпроцессная блокировка; `STATE_LOCK_TIMEOUT=30` с, `STATE_LOCK_STALE=120` с, ретраи `os.replace`).
- В конце прогона пишется `run_summary.json` (env `RUN_SUMMARY_PATH`, по умолчанию в cwd): `run_id`, `topic`, `status` (`ok`/`partial`/`failed`), `stage`, `duration_sec`, `stage_durations_sec`, `video_duration_sec`, `platforms`, `publication_results`, `manual`, `ambiguous`, `failures`, `retries`, `error`.
- Ретраи/таймауты стадий (`gs_stage_policy.py`, настраиваются через `.env`/окружение; в CI workflow передаёт только дефолты кода): `STAGE_RETRIES=1` (число повторных попыток), `STAGE_RETRY_BACKOFF_SEC=5` (×2 на повтор, потолок 60 с), `STAGE_TIMEOUT_SEC=0` (выключен) и переопределения `STAGE_TIMEOUT_<STAGE>` (`SCRIPT`, `IMAGES`, `ANIMATE`, `TTS`, `RENDER_RU`, `RENDER_EN`, `PUBLISH`); таймаут идёт на попытку и проверяется кооперативно. `publish` не повторяется, `script` ретраится только на сетевых ошибках; ошибки программирования, квоты/пропуски и таймаут не ретраятся.
- Без `--dry-run` локальный запуск публикует на реальные площадки (`PLATFORMS` по умолчанию `vk,telegram,youtube`) и тратит платные API.

## Как работает CI

- **Расписание:** 4 запуска в день — cron `1 6`, `1 9`, `1 12`, `1 15` UTC (09:01, 12:01, 15:01, 18:01 МСК); плюс ручной `workflow_dispatch`.
- **Jobs** (`.github/workflows/shorts.yml`): `generate` (self-tests + unit-тесты + `ruff check .` + пайплайн), `rotate-token` (ротация VK refresh-токена через `GH_PAT`), `save-state` (коммитит `state.json` и `used_topics.txt` в `main`), `dependency-audit` (`pip-audit==2.10.1`: новые High/Critical уязвимости блокируют job, известные риски — в ignore-list). Параллельные прогоны ограничены `concurrency: shorts`.
- Для `save-state` нужно право записи у GitHub Actions: **Settings → Actions → General → Workflow permissions → Read and write permissions** (после прогона появляется коммит `topic log + state`).
- **Артефакты:** при `workflow_dispatch`, падении или `SAVE_ARTIFACTS=on` сохраняется `debug-short-*` (видео, логи, кадры). Сводка прогона `run_summary.json` всегда (шаг «Upload run summary», `if: always()`) уходит отдельным артефактом `run-summary`, retention 7 дней.
- **Контент-QA:** перед публикацией стадия `qa` проверяет готовый ролик (`gs_qa.py`) и только пишет отчёт: найденные проблемы печатаются в лог и попадают в `runs/<run_id>/qa_ru.json` и `run_summary.json` (`qa`), но **публикация не останавливается**; `QA_ENABLED=off` отключает проверку.
- Отдельный workflow `.github/workflows/tests.yml` на push/PR запускает unit-тесты и шаг `Lint with Ruff` (`python -m ruff check .`, ruff==0.17.8).

## Настройка в GitHub Actions

Секреты и переменные задаются в репозитории:
**Settings → Secrets and variables → Actions**.

**Секреты (Secrets):** `YANDEX_API_KEY`, `YANDEX_FOLDER_ID`, `YT_CLIENT_ID`,
`YT_CLIENT_SECRET`, `YT_REFRESH_TOKEN`, `VK_GROUP_ID`, `VK_COMMUNITY_TOKEN`,
`VK_USER_TOKEN`, `VK_USER_REFRESH`, `TG_BOT_TOKEN`, `TG_CHAT_ID`,
`TG_STATUS_CHAT_ID`, `HF_TOKEN`, `KAGGLE_USERNAME`, `KAGGLE_KEY`, `GH_PAT`
(только для автоматической ротации VK-токена — job `rotate-token`).

**Переменные (Variables):** `PLATFORMS` (например `vk,telegram,youtube`),
`VK_MODE` (`wall` | `clip` | `manual`: `manual` — бот загружает видео в Видео группы, пост на стене публикует человек),
`GEN_BACKEND` (`hf` / `yandex` — текст и штатный путь картинок; при `USE_HF_IMAGE=on` картинки сначала идут в HF Space независимо от `GEN_BACKEND`), `USE_HF_ANIM`, `HF_ANIM_PARALLEL` (сколько сцен оживлять одновременно, дефолт 2; 1 — последовательно), `USE_HF_IMAGE`, `USE_KAGGLE`,
`MAX_TOTAL_SEC`, `TTS_VOICE` / `TTS_VOICE2` / `TTS_VOICE_EN` / `TTS_VOICE2_EN` (в CI это имена Variables для голосов Silero; в `.env` им соответствуют `SILERO_SPEAKER*`), `SILERO_REPO`, `TG_NOTIFY_STATUSES` (по умолчанию `off` — статусы выключены; `on` шлёт их только в отдельный админ-чат `TG_STATUS_CHAT_ID`, в канал публикаций `TG_CHAT_ID` статусы не идут никогда; в workflow `vars.TG_NOTIFY_STATUSES || 'off'`), `HF_TEXT_MODEL`, `EN_YOUTUBE`, `YT_MADE_FOR_KIDS` и другие. Полный список с дефолтами — в `.env.example` и в блоке `env:` шага `Run generator`.

Дефолты кода/workflow: `GEN_BACKEND=hf`, `USE_HF_IMAGE=off`, `HF_ANIM_PARALLEL=2`, `USE_KAGGLE=off`, `EN_YOUTUBE=off`, `YT_MADE_FOR_KIDS=off`, `TG_NOTIFY_STATUSES=off`, `STAGE_RETRIES=1`, `STAGE_RETRY_BACKOFF_SEC=5`, `STAGE_TIMEOUT_SEC=0` (ретраи/таймауты стадий — `gs_stage_policy.py`, см. `.env.example`). Текущие значения GitHub Variables прода (по данным ревью 20.12.2026): `GEN_BACKEND=yandex`, `USE_HF_IMAGE=on`.

Визуальный стиль кадров задаёт `PROMPT_STYLE` (по умолчанию `auto` — стиль подбирается по ключевым словам темы из `prompts/styles.json` без повтора предыдущего; `random` — случайный, как раньше; `<id>` — закрепить один стиль, например `pixar-3d`; неизвестный id → предупреждение и откат в `auto`). Выбранный стиль попадает в лог, в `run_summary.json` (поле `style`: `{"id", "title", "mode"}`; `{}` — если стадия `script` не дошла) и запоминается в `state.json` (ключ `last_prompt_style`, чтобы стиль не повторялся между запусками); модуль — `gs_styles.py`, список стилей — `prompts/styles.json`. Переменную можно задать и в `.env`, и в GitHub Variables.

### Картинки через HF ZeroGPU Space

Отдельный блок `gs_hf_image.py` умеет генерировать кадры сцен и обложку
через Gradio API Space `black-forest-labs/FLUX.1-schnell` (можно указать
свой список Space через запятую в `HF_IMAGE_SPACE`, первый — основной).
В коде блок **выключен по умолчанию** (`USE_HF_IMAGE=off`), штатный путь —
HF Inference (`GEN_BACKEND=hf`) → Alice AI ART.

Чтобы попробовать: в GitHub → Settings → Secrets and variables → Actions →
Variables создайте `USE_HF_IMAGE=on` (при желании `HF_IMAGE_SPACE`).
Текст при этом остаётся на текущем `GEN_BACKEND`. При `USE_HF_IMAGE=on`
русский промт переводится на английский через `gpt()` текущего `GEN_BACKEND`
(при `GEN_BACKEND=yandex` — YandexGPT, при `GEN_BACKEND=hf` — HF-модель);
если перевод не удался, Space пропускается и картинка идёт штатным путём.
При сбое или исчерпании квоты ZeroGPU картинки автоматически откатываются на
штатный путь: HF Inference (при `GEN_BACKEND=hf`) → Alice AI ART.
Помните: квота ZeroGPU (≈40 мин/сутки у PRO) общая для картинок и
оживления `gs_hf_animate.py`; после квоты оживление уйдёт в статику (или Kaggle),
а картинки — на штатный путь. Переменные настройки — в `.env.example`.

## Платформы

- **YouTube** — Shorts; по умолчанию русская версия (`EN_YOUTUBE=off`), отдельная EN-версия включается `EN_YOUTUBE=on`. `YT_MADE_FOR_KIDS=off` — «No, it's not for kids», `on` — «Yes, it's made for kids».
- **VK** — пост на стене (`VK_MODE=wall`), клип (`VK_MODE=clip`, при отказе — полуручной режим) или полуручной режим сразу (`VK_MODE=manual`).
- **Telegram** — отправка готового ролика в канал (`TG_CHAT_ID`).

## Опциональные файлы

- `logo.png` в корне — водяной знак; если файла нет, водяной знак не рисуется (ошибки нет).

## Структура проекта

- `generate_short.py` — точка входа и оркестратор пайплайна (`--stage all` / `script` / `publish`, `--dry-run`, `--run-id`, `--run-dir`); остаётся крупным модулем (~2400 строк).
- `gs_settings.py` / `gs_env.py` — единый слой чтения настроек из окружения (`get_str`/`get_secret`/`get_int`/`get_float`/`get_bool`/`get_flag`, читает переменную в момент вызова, ошибки с именем переменной); `gs_env.py` — фасад для остальных модулей. `gs_dotenv.py` — загрузка `.env` (`override=False`).
- `gs_config.py`, `gs_cache.py`, `gs_progress.py`, `gs_utils.py`, `gs_http.py`, `gs_pil_compat.py`, `gs_redact.py` — общие конфиг/кэш/логирование/HTTP/утилиты.
- `gs_state.py`, `gs_topics.py`, `gs_token_seal.py` — `state.json` (блокировка lock-файлом, атомарная запись с ретраями, бэкап битого файла), журнал использованных тем (миграция из `used_topics.txt`), шифрование VK refresh-токена.
- `gs_manifest.py` — манифест прогона `runs/<run_id>/manifest.json`: запись, валидация, выбор прогона для publish-only.
- `gs_stage_policy.py` — политика ретраев и таймаутов на стадию (`STAGE_RETRIES`, `STAGE_RETRY_BACKOFF_SEC`, `STAGE_TIMEOUT_SEC`, `STAGE_TIMEOUT_<STAGE>`).
- `gs_script.py`, `gs_llm.py`, `gs_api.py` — сценарий и текстовые модели (YandexGPT / HF); `gs_hf_common.py`, `gs_gradio_client.py`, `gs_hf_image.py`, `gs_hf_animate.py`, `gs_kaggle.py` и `kaggle_kernel_template.txt` — картинки и оживление (HF Inference, ZeroGPU Space, Kaggle).
- `gs_styles.py` и `prompts/styles.json` — библиотека визуальных стилей кадров (7 стилей: `pixar-3d`, `soft-2d`, `flat-2d`, `cinematic-3d`, `netflix-kids`, `realistic-3d`, `pastel-digital`; поля `id`, `title`, `visual`, `niches`). Режим выбора — `PROMPT_STYLE` (`auto` | `random` | `<id>`, по умолчанию `auto`): `auto` подбирает стиль по ключевым словам темы без повтора предыдущего, `random` — случайный, `<id>` закрепляет один стиль; неизвестный id → предупреждение и откат в `auto`. При отсутствии или поломке файла используется встроенный `FALLBACK_STYLES` с предупреждением в лог. Выбранный стиль пишется в лог строкой «Стиль: <title> (<id>), режим <mode>».
- `gs_tts.py`, `gs_sound.py`, `gs_imaging.py`, `gs_clips.py`, `gs_render.py`, `gs_captions.py`, `gs_thumbnail.py` — озвучка, звук, кадры, клипы, рендер, субтитры, обложка.
- `gs_qa.py` — контент-QA готового ролика (стадия `qa` после миниатюр и до публикации: тишина, чёрные кадры, LUFS −14, субтитры, обложка; `QA_ENABLED`; только отчёт, публикацию не блокирует; отчёт `runs/<run_id>/qa_{ru,en}.json`).
- `gs_publish.py`, `gs_publish_youtube.py`, `gs_publish_tg.py`, `gs_notify.py` — публикация (YouTube, Telegram, VK в `gs_publish.py`; YouTube и Telegram вынесены и реэкспортируются из `gs_publish.py`) и уведомления в Telegram.
- `generate_short.py` (1597 строк) и вынесенные из него модули волны 4b: `gs_logging.py` (логирование и редактирование секретов), `gs_animate_batch.py` (батч-анимация и политика Kaggle), `gs_topic_choice.py` (выбор темы), `gs_run_summary.py` (`run_summary.json` и сводка площадок), `gs_publish_stage.py` (манифест, план и publish-only), `gs_duration_fit.py` (подгонка длительности клипов); все прежние имена реэкспортируются из `generate_short.py`.
- `docs/` — [metrics.md](docs/metrics.md) (baseline-метрики), [verification.md](docs/verification.md) (отчёт о проверке волн 1–6), [adr/](docs/adr/) (ADR-0001, ADR-0002).

## Тесты

Self-tests (без сети):

```bash
python gs_topics.py --self-test      # фильтр тем, 74 проверки
python gs_tts.py --self-test         # валидация SILERO_REPO/SILERO_SHA (16 кейсов)
python gs_hf_animate.py --self-test  # auth / allowlist
python gs_hf_image.py --self-test    # auth / allowlist / схема Space
```

Unit-тесты (unittest; pytest в зависимости не входит — при желании `pip install pytest` и можно запускать и через него):

```bash
python -m unittest discover -s tests -v
```

Сейчас в наборе 1031 тест (`OK (skipped=23)`, около 7 с). Новые модули волн 1–4b покрыты в `tests/test_publish_stage.py`, `tests/test_stage_policy.py`, `tests/test_gs_settings.py`, `tests/test_state_lock.py`, `tests/test_publish_idempotency.py`, `tests/test_manifest*`, `tests/test_gs_notify.py`, `tests/test_hf_common_refactor.py`, `tests/test_gs_publish.py`, `tests/test_requirements_and_audit.py`, `tests/test_gs_styles.py`, `tests/test_gs_styles_integration.py` и др.; что проверено вручную, а что тестами — в [docs/verification.md](docs/verification.md).

### Линтер (ruff)

В CI (`tests.yml` и `shorts.yml`, шаг «Lint with Ruff») и локально используется `ruff==0.17.8`; конфиг — в `pyproject.toml` (`target-version = "py312"`, `line-length = 130`, правила `select = ["E4", "E7", "E9", "F", "B"]`, для `generate_short.py` отключён `E402`).

```bash
python -m ruff check .
```

## Зависимости и обновления

- `requirements.txt` — точные пины (`==`) для всех пакетов; неиспользуемый `google-auth-oauthlib` удалён. Осознанные риски (`decorator==4.4.2`, `still-motion==0.1.2`) описаны в заголовке файла.
- `requirements.lock` — полный транзитивный лок с sha256-хешами (87 пакетов, Python 3.12); подключён в CI: джоба `generate` (`shorts.yml`) ставит зависимости одной командой `python -m pip install --require-hashes --extra-index-url https://download.pytorch.org/whl/cpu -r requirements.lock`, а джоба `dependency-audit` (`shorts.yml`) и workflow `tests.yml` проверяют его актуальность скриптом `scripts/check_lock.py` (каждый пин `requirements.txt` есть в локе с той же версией, у всех записей lock есть sha256-хеши, дублей нет). Перегенерация (uv 0.13.x):

```bash
uv pip compile requirements.txt --generate-hashes --python-version 3.12 \
  --extra-index-url https://download.pytorch.org/whl/cpu \
  --index-strategy unsafe-best-match -o requirements.lock
```

  Установка строго по локу — командой `pip install --require-hashes -r requirements.lock ...` (см. раздел «Локальный запуск»). После изменения `requirements.txt` лок нужно перегенерировать, иначе CI упадёт на шаге «Check requirements.lock is up to date».
- `.github/dependabot.yml` — еженедельные PR на обновления (`pip` и `github-actions`); `torch`, `decorator`, `kaggle`, `still-motion` в ignore-list и обновляются вручную.
- Аудит уязвимостей — job `dependency-audit` в `shorts.yml` (`pip-audit==2.10.1`, аудит по `requirements.txt` + отдельная проверка `torch` через OSV); новые High/Critical блокируют job. Там же шаг «Check requirements.lock is up to date» (`scripts/check_lock.py`).

## Дорожная карта

План улучшений — в [ROADMAP.md](ROADMAP.md) (ревизия от 20.12.2026).

- Baseline-метрики прогона 50620076082 (20.12.2026) — в [docs/metrics.md](docs/metrics.md).
- Отчёт о проверке волн 1–3b (ручные CLI-проверки без сети и покрытие юнит-тестами) — в [docs/verification.md](docs/verification.md).
- Архитектурные решения (ADR) — в [docs/adr/](docs/adr/): [ADR-0001](docs/adr/0001-state-and-topic-journal-in-git.md) (state и журнал тем в `main`), [ADR-0002](docs/adr/0002-vk-refresh-token-sealing.md) (шифрование VK refresh-токена).
