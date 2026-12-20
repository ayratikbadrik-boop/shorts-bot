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
pip install --index-url https://download.pytorch.org/whl/cpu "torch==2.2.2+cpu"
pip install -r requirements.txt
cp .env.example .env   # заполнить секретами
python generate_short.py --dry-run   # полный пайплайн без публикации
```

### Локальный `.env` и безопасная проверка

- `.env` читается при старте `generate_short.py` через `gs_dotenv.load_env_file()` (пакет `python-dotenv` есть в `requirements.txt`). Уже заданные в окружении переменные **не перетираются** (`override=False`); если файла нет или пакет не установлен — тихий no-op.
- `--dry-run` — проходит весь пайплайн (тема → сценарий → картинки → оживление → рендер), но **пропускает публикацию** на площадки.
- `--stage script` — останавливается после сценария (рендер и публикация пропущены).
- `--stage publish` — **не** «только публикация»: фактически то же, что `--stage all`, — выполняет весь пайплайн до рендера и затем публикует. `--stage all` — значение по умолчанию.
- Без `--dry-run` локальный запуск публикует на реальные площадки (`PLATFORMS` по умолчанию `vk,telegram,youtube`) и тратит платные API.

## Как работает CI

- **Расписание:** 4 запуска в день — cron `1 6`, `1 9`, `1 12`, `1 15` UTC (09:01, 12:01, 15:01, 18:01 МСК); плюс ручной `workflow_dispatch`.
- **Jobs** (`.github/workflows/shorts.yml`): `generate` (self-tests + unit-тесты + пайплайн), `rotate-token` (ротация VK refresh-токена через `GH_PAT`), `save-state` (коммитит `state.json` и `used_topics.txt` в `main`), `dependency-audit` (`pip-audit`, advisory — не блокирует workflow). Параллельные прогоны ограничены `concurrency: shorts`.
- Для `save-state` нужно право записи у GitHub Actions: **Settings → Actions → General → Workflow permissions → Read and write permissions** (после прогона появляется коммит `topic log + state`).
- **Артефакты:** при `workflow_dispatch`, падении или `SAVE_ARTIFACTS=on` сохраняется `debug-short-*` (видео, логи, кадры).
- Отдельный workflow `.github/workflows/tests.yml` запускает unit-тесты на push/PR.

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
`GEN_BACKEND` (`hf` / `yandex` — текст и штатный путь картинок; при `USE_HF_IMAGE=on` картинки сначала идут в HF Space независимо от `GEN_BACKEND`), `USE_HF_ANIM`, `USE_HF_IMAGE`, `USE_KAGGLE`,
`MAX_TOTAL_SEC`, `TTS_VOICE` / `TTS_VOICE2` / `TTS_VOICE_EN` / `TTS_VOICE2_EN` (в CI это имена Variables для голосов Silero; в `.env` им соответствуют `SILERO_SPEAKER*`), `SILERO_REPO`, `TG_NOTIFY_STATUSES`, `HF_TEXT_MODEL`, `EN_YOUTUBE`, `YT_MADE_FOR_KIDS` и другие. Полный список с дефолтами — в `.env.example` и в блоке `env:` шага `Run generator`.

Дефолты кода/workflow: `GEN_BACKEND=hf`, `USE_HF_IMAGE=off`, `EN_YOUTUBE=off`, `YT_MADE_FOR_KIDS=off`. Текущие значения GitHub Variables прода (по данным ревью 20.12.2026): `GEN_BACKEND=yandex`, `USE_HF_IMAGE=on`.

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

## Дорожная карта

План улучшений — в [ROADMAP.md](ROADMAP.md) (ревизия от 20.12.2026).
