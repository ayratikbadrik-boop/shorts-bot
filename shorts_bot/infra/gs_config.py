# -*- coding: utf-8 -*-
# Часть проекта generate_short (разбивка из одного файла)

import re

from shorts_bot.infra.gs_settings import get_float as _get_float, get_flag, get_int as _get_int, get_str

_clean_env = get_str


def _safe_float(name, default):
    def _warn(raw):
        print(f"WARN: {name}={raw!r} не число — беру {default}")
    return _get_float(name, float(default), on_invalid=_warn)


def _safe_int(name, default):
    def _warn(raw):
        print(f"WARN: {name}={raw!r} не int — беру {default}")
    return _get_int(name, int(default), on_invalid=_warn)


def _flag(name, default="on"):
    """Флаг off/0/no/false с очисткой кавычек и пробелов.

    Разбор — через gs_settings.get_flag; неизвестное непустое значение
    («anything») по-прежнему считается включённым.
    """
    return get_flag(name, default)


YA_API_KEY = _clean_env("YANDEX_API_KEY")
FOLDER = _clean_env("YANDEX_FOLDER_ID")
GPT_URL = _clean_env("YANDEX_GPT_URL") or "https://ai.api.cloud.yandex.net/v1/chat/completions"
ART_URL = _clean_env("YANDEX_ART_URL") or "https://ai.api.cloud.yandex.net/v1/images/generations"
HEADERS = {"Authorization": f"Api-Key {YA_API_KEY}"}

# ---------- TTS backend ----------
TTS_BACKEND = (_clean_env("TTS_BACKEND") or "yandex").strip().lower()

# Автоматический переход на второй TTS-бэкенд, если основной упал
# (нет квоты/ключа, 5xx, сеть). Без него один сбой SpeechKit превращает
# все сцены в 2.5-секундные плейсхолдеры тишины, и ролик всё равно публикуется.
TTS_FALLBACK = _flag("TTS_FALLBACK", "on")

YANDEX_VOICE_RU = _clean_env("YANDEX_VOICE_RU") or "filipp"
YANDEX_VOICE_RU2 = _clean_env("YANDEX_VOICE_RU2") or "alena"
YANDEX_VOICE_EN = _clean_env("YANDEX_VOICE_EN") or "john"
YANDEX_VOICE_EN2 = _clean_env("YANDEX_VOICE_EN2") or "john"

# Silero и THUMB_FONT раньше читались сырой переменной окружения — trailing whitespace
# или кавычки уходили как есть в TTS и в URL Google Fonts.
SILERO_SPEAKER = _clean_env("SILERO_SPEAKER") or "eugene"
SILERO_SPEAKER2 = _clean_env("SILERO_SPEAKER2") or "xenia"

# EN_YOUTUBE используется только в shorts_bot.pipeline (гейт EN-версии).
# Дефолт "off" — YouTube получает русскую версию (short_ru.mp4).
# "on" — делать отдельную EN-версию для YouTube (если все токены на месте).
EN_YOUTUBE = _flag("EN_YOUTUBE", "off")

SILERO_SPEAKER_EN = _clean_env("SILERO_SPEAKER_EN") or "en_0"
SILERO_SPEAKER2_EN = _clean_env("SILERO_SPEAKER2_EN") or "en_1"
SLOWDOWN = max(0.5, min(2.0, _safe_float("SLOWDOWN", "0.97")))
DIALOGUE_PAUSE = max(0.0, min(3.0, _safe_float("DIALOGUE_PAUSE", "0.35")))
ANSWER_TEASE = _flag("ANSWER_TEASE", "on")
HOLIDAY_WINDOW = max(0, _safe_int("HOLIDAY_WINDOW", "21"))
TEASE_PAUSE = 0.4
TEASE_RU_LABEL = "…А ВОТ ТУТ ИНТЕРЕСНО"
TEASE_EN_LABEL = "…AND HERE'S THE FUN PART"
LOOP_TAIL = 0.8

# FIX: было сырым чтением env — кавычки/пробелы уезжали в описание ролика
DONATE = _clean_env("LINK_DONATE")
PARTNERS = _clean_env("PARTNER_LINKS")

CHANNELS = "\n".join([
    "🎬 Наш YouTube: https://youtube.com/@kinomultyashka",
    "📺 Наш RuTube: https://rutube.ru/channel/39556618",
    "🟦 Мы в VK: https://vk.ru/club244018401",
    "✈️ Наш Telegram: https://t.me/kinomultyashka",
])
CHANNELS_EN = " | ".join([
    "YouTube: https://youtube.com/@kinomultyashka",
    "RuTube: https://rutube.ru/channel/39556618",
    "VK: https://vk.ru/club244018401",
    "Telegram: https://t.me/kinomultyashka",
])
GROUP = re.sub(r"\D", "", _clean_env("VK_GROUP_ID"))
COMMUNITY_TOKEN = _clean_env("VK_COMMUNITY_TOKEN")
USER_TOKEN = _clean_env("VK_USER_TOKEN")
V = "5.199"
TG, TG_CHAT = _clean_env("TG_BOT_TOKEN"), _clean_env("TG_CHAT_ID")

# Аудитория YouTube: по умолчанию "No, it's not for kids"
# (off → selfDeclaredMadeForKids=false). "on" включает "Yes, it's made for kids".
YT_MADE_FOR_KIDS = _flag("YT_MADE_FOR_KIDS", "off")

# Раньше был голый .strip() — HF_I2V_SPACE="off" в кавычках уходил в
# legacy-оживление как URL "'off'", три фейла по 0.5 с и статика.
#
# Сейчас gs_hf_animate.hf_animate_scenes_batch читает HF_I2V_SPACE
# напрямую из env и трактует off/no/0/false/"" как штатное отключение HF
# (HFAnimSkipped → _animate_batch переключится на Kaggle или соберёт
# статику). Пустое значение = дефолтный Space _DEFAULT_SPACE в
# gs_hf_animate.py.
HF_I2V_SPACE = _clean_env("HF_I2V_SPACE")

# USE_KAGGLE: трёхзначный переключатель Kaggle-fallback (оживление через
# Kaggle GPU). Фактическое решение принимает shorts_bot.pipeline._animate_batch,
# читая сырое значение USE_KAGGLE в момент вызова:
#   off/0/false/no     — Kaggle запрещён полностью (даже при наличии секретов);
#   on/1/true/yes      — Kaggle разрешён, если заданы KAGGLE_USERNAME и KAGGLE_KEY;
#   не задано (None)   — авто-режим: Kaggle только как fallback, если включён
#                        HF (USE_HF_ANIM=on) и есть Kaggle-секреты.
# Константа ниже оставлена для обратной совместимости (импорт/баннер) и
# трактует "on" по умолчанию как прежний _flag; для решения использовать
# сырой env. Workflow передаёт 'off' — Kaggle полностью выключен.
USE_KAGGLE = _flag("USE_KAGGLE", "off")

KEEP_TMP = _flag("KEEP_TMP", "off")
KEEP_VIDEO = _flag("KEEP_VIDEO", "off")

MUSIC_VOLUME = 0.10
XF = 0.25
ZOOM_AMOUNT = 0.08
POP_VOLUME = 0.35
# WHOOSH_VOLUME задаётся в GitHub Variables (0.20); раньше константа
# игнорировала env. Clamp 0..1, чтобы битое значение не ломало ffmpeg.
WHOOSH_VOLUME = max(0.0, min(1.0, _safe_float("WHOOSH_VOLUME", "0.20")))
CAPTION_WORDS = 4
MAX_SCENE_DUR = 14.0
VIEW_W, VIEW_H = 1080, 1920
PRE_CROP_W, PRE_CROP_H = 1290, 2295
RENDER_FPS = max(15, min(60, _safe_int("RENDER_FPS", "30")))

# RENDER_CRF — целое для libx264, поэтому _safe_int, а не строка.
# RENDER_PRESET здесь больше не читается: gs_render.py делает это сам
# с whitelist'ом допустимых значений — один источник правды.
RENDER_CRF = _safe_int("RENDER_CRF", "18")
# _clean_env уже стрипает — повторный .strip() был избыточен.
RENDER_MAXRATE = _clean_env("RENDER_MAXRATE") or "14M"
RENDER_BUFSIZE = _clean_env("RENDER_BUFSIZE") or "28M"

# FIX: жёсткий потолок длительности ролика (Shorts ≤ 60 с, лучше ≤ 58 с).
# Раньше MAX_TOTAL_SEC задавался в workflow, но нигде не читался —
# при 6 сценах по 14 с ролик мог уйти за 60 с и перестать быть Short'ом.
# gs_render.py должен импортировать MAX_TOTAL_SEC отсюда и делать ffmpeg -t.
MAX_TOTAL_SEC = max(10, min(60, _safe_int("MAX_TOTAL_SEC", "58")))

AUDIO_HIGHPASS_HZ = _safe_int("AUDIO_HIGHPASS_HZ", "80")
AUDIO_LOWPASS_HZ = _safe_int("AUDIO_LOWPASS_HZ", "12000")
AUDIO_COMP_THRESHOLD_DB = _safe_float("AUDIO_COMP_THRESHOLD_DB", "-18.0")
AUDIO_COMP_RATIO = _safe_float("AUDIO_COMP_RATIO", "2.5")

# _clean_env для дефолта: env=" off " (с пробелами) раньше не распознавался
# как «отключить кеш», и файлы писались в путь с именем " off ".
_raw_img_cache = _clean_env("IMAGE_CACHE_DIR") or ".cache/images"
IMAGE_CACHE_DIR = "" if _raw_img_cache.lower() in ("off", "no", "0", "false") else _raw_img_cache
HOOK_DUR = 1.8
HOOK_SIZE = 72
HOOK_Y = 260
CTA_DUR = 2.4
CTA_SIZE = 63
CTA_Y = 1515
TEASE_Y = 225
TEASE_SIZE = 60
MUSIC_DUCK = 0.55
CAPTION_SIZE = 84
CAPTION_ACTIVE = (255, 210, 0, 255)
CAPTION_KEY = (255, 140, 40, 255)
CAPTION_IDLE = (255, 255, 255, 255)
CAPTION_BG = (12, 12, 18, 150)
CAPTION_POP = 0.12
CAPTION_Y = 0.62
CAPTION_MAX_W = int(VIEW_W * 0.86)
CTA_MAX_W = int(VIEW_W * 0.72)
TEASE_MAX_W = int(VIEW_W * 0.78)
LOGO_PATH = "logo.png"
WATERMARK_OPACITY = 0.7
WATERMARK_SIZE = 165
USED_TOPICS_FILE = "used_topics.txt"
USED_MEMORY = 50
PROMPT_LIMIT = _safe_int("PROMPT_LIMIT", "500")
PROGRESS_HEIGHT = 9
PROGRESS_MARGIN = 27
THUMB_W, THUMB_H = 1280, 720
THUMB_MAX_BYTES = 2 * 1024 * 1024
THUMB_ON = _flag("THUMBNAIL", "on")
THUMB_TEXT = _flag("THUMB_TEXT", "on")
THUMB_FONT = _clean_env("THUMB_FONT") or "Lilita+One"

WIKI_API = "https://ru.wikipedia.org/api/rest_v1"
WIKI_HEADERS = {"User-Agent": "MultYashkaShorts/1.0 (https://github.com/ayratikbadrik-boop)"}

STYLES = [
    "современная 3D-анимация в стиле Pixar, мягкий объёмный свет, приятные лица",
    "качественная 2D-иллюстрация с мягкими градиентами и чистыми линиями",
    "модный флэт-дизайн с яркими контрастными цветами и мягкими тенями",
    "кинематографичная 3D-сцена с мягким боке-размытием фона, тёплая палитра",
    "стильная детская 2D-анимация как в современных мультфильмах Netflix",
    "реалистичный 3D-рендер с детализированными текстурами, мягкое освещение",
    "аккуратная цифровая иллюстрация с пастельными цветами и мягким светом",
    "неоновый киберпанк: ночной мегаполис в фиолетово-голубых огнях, отражения в лужах, футуристичные детали",
    "лёгкая акварельная иллюстрация с полупрозрачными заливками, бумажной фактурой и мягкими цветовыми переходами",
    "винтажный рекламный плакат 1950-х: ограниченная палитра, крупная типографика, офсетная зернистость, геометрические фигуры",
    "пластилиновая stop-motion анимация: персонажи и декорации из цветного пластилина, тёплый студийный свет, следы пальцев",
    "динамичный комикс: жирный контур, штриховка, яркие заливки, энергетические лучи и линии скорости",
    "изометрическая 3D-инфографика: аккуратные миниатюрные объекты, чистый фон, диаграммы и иконки, мягкие тени",
    "реалистичная макросъёмка: очень крупный план, размытый фон, детализированные текстуры",
]
