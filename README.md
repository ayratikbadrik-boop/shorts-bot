# shorts-bot

Автоматическая генерация и публикация коротких вертикальных видео
(YouTube Shorts / VK / Telegram) по расписанию через GitHub Actions.

Полный пайплайн «от темы до публикации»:
1. выбирает тему (праздники / fallback / журнал использованных тем);
2. генерирует сценарий и промпты кадров (YandexGPT или HuggingFace);
3. генерирует картинки (Yandex ART) и оживляет первый кадр (HuggingFace Space или Kaggle);
4. озвучивает сценарий (Yandex SpeechKit или Silero);
5. собирает клип (Ken Burns, субтитры, CTA, тизер);
6. публикует на YouTube, VK (пост на стену + клип) и в Telegram.

## Требования

- **Python 3.12** (imageio 2.38.x и собранные wheels требуют >=3.11).
- Аккаунты: **Yandex Cloud** (YandexGPT + SpeechKit + ART), **YouTube Data API**, **VK API**, **Telegram Bot**.
- Опционально: **HuggingFace PRO** (оживление через ZeroGPU Space), **Kaggle** (fallback-оживление на GPU).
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
python generate_short.py
```

В CI запуск идёт по cron (см. `.github/workflows/shorts.yml`) — локально нужен
свой набор секретов в `.env`.

## Настройка в GitHub Actions

Секреты и переменные задаются в репозитории:
**Settings → Secrets and variables → Actions**.

**Секреты (Secrets):** `YANDEX_API_KEY`, `YANDEX_FOLDER_ID`, `YT_CLIENT_ID`,
`YT_CLIENT_SECRET`, `YT_REFRESH_TOKEN`, `VK_GROUP_ID`, `VK_COMMUNITY_TOKEN`,
`VK_USER_TOKEN`, `VK_USER_REFRESH`, `TG_BOT_TOKEN`, `TG_CHAT_ID`,
`TG_STATUS_CHAT_ID`, `HF_TOKEN`, `KAGGLE_USERNAME`, `KAGGLE_KEY`, `GH_PAT`
(только для автоматической ротации VK-токена — job `rotate-token`).

**Переменные (Variables):** `PLATFORMS` (например `vk,telegram,youtube`),
`VK_MODE`, `GEN_BACKEND` (`hf` / `yandex`), `USE_HF_ANIM`, `USE_KAGGLE`,
`MAX_TOTAL_SEC`, `SILERO_*`, `TG_NOTIFY_STATUSES` и другие. Полный список с
дефолтами — в `.env.example` и в блоке `env:` шага `Run generator`.

## Платформы

- **YouTube** — Shorts; есть отдельная EN-версия (`EN_YOUTUBE`).
- **VK** — пост на стене и/или клип (`VK_MODE`).
- **Telegram** — отправка готового ролика в канал (`TG_CHAT_ID`).

## Тесты

Self-tests (без сети):

```bash
python gs_topics.py --self-test      # фильтр тем, 74 проверки
python gs_tts.py --self-test         # silero
python gs_hf_animate.py --self-test  # auth / allowlist
```

Unit-тесты (unittest; можно запускать и через pytest):

```bash
python -m unittest discover -s tests -v
```

## Дорожная карта

План улучшений — в [ROADMAP.md](ROADMAP.md).
