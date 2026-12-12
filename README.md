# shorts-bot

Автоматическая генерация и публикация коротких видео (YouTube Shorts / VK Клипы / Telegram).

## Что делает
- генерирует сценарий и промпты для кадров
- рендерит кадры → анимация → клипы → субтитры
- публикует на YouTube, VK и в Telegram по расписанию через GitHub Actions

## Требования
- Python 3.10–3.11 (на 3.12 нет wheels для pillow==9.5.0)
- аккаунты: Yandex Cloud, Kaggle, YouTube API, VK API
- репозиторий с включёнными Actions

## Установка
```bash
git clone https://github.com/ayratikbadrik-boop/shorts-bot
cd shorts-bot
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # заполнить секретами
