# -*- coding: utf-8 -*-
# Часть проекта generate_short (разбивка из одного файла)

import os, re


def _clean_env(name):
    return (os.environ.get(name) or "").strip().strip('"').strip("'").strip()


def _safe_float(name, default):
    raw = _clean_env(name) or str(default)
    try:
        return float(raw)
    except (TypeError, ValueError):
        print(f"WARN: {name}={raw!r} не число — беру {default}")
        return float(default)


def _safe_int(name, default):
    raw = _clean_env(name) or str(default)
    try:
        return int(raw)
    except (TypeError, ValueError):
        print(f"WARN: {name}={raw!r} не int — беру {default}")
        return int(default)


def _flag(name, default="on"):
    return (os.getenv(name, default) or default).strip().lower() not in ("off", "0", "no", "false")


YA_API_KEY = _clean_env("YANDEX_API_KEY")
FOLDER = _clean_env("YANDEX_FOLDER_ID")
# URL можно переопределить через env — пригодится при смене эндпоинта Yandex Cloud.
GPT_URL = _clean_env("YANDEX_GPT_URL") or "https://ai.api.cloud.yandex.net/v1/chat/completions"
ART_URL = _clean_env("YANDEX_ART_URL") or "https://ai.api.cloud.yandex.net/v1/images/generations"
HEADERS = {"Authorization": f"Api-Key {YA_API_KEY}"}

# ---------- TTS backend ----------
# "yandex" — Yandex SpeechKit (рекомендуется для РФ: живо, без VPN, ~0.8 ₽/ролик).
# "silero" — локально, бесплатно, fallback.
TTS_BACKEND = (_clean_env("TTS_BACKEND") or "yandex").strip().lower()

# Голоса SpeechKit (список: https://yandex.cloud/ru/docs/speechkit/tts/voices)
# RU: filipp (M) / alena (Ж) — хорошо ставят ударения и числа.
# EN: john (M) — единственный en-US голос в API v1.
YANDEX_VOICE_RU = _clean_env("YANDEX_VOICE_RU") or "filipp"
YANDEX_VOICE_RU2 = _clean_env("YANDEX_VOICE_RU2") or "alena"
YANDEX_VOICE_EN = _clean_env("YANDEX_VOICE_EN") or "john"
YANDEX_VOICE_EN2 = _clean_env("YANDEX_VOICE_EN2") or "john"

SILERO_SPEAKER = os.getenv("SILERO_SPEAKER") or "eugene"
SILERO_SPEAKER2 = os.getenv("SILERO_SPEAKER2") or "xenia"
EN_YOUTUBE = _flag("EN_YOUTUBE", "on")
SILERO_SPEAKER_EN = os.getenv("SILERO_SPEAKER_EN") or "en_0"
SILERO_SPEAKER2_EN = os.getenv("SILERO_SPEAKER2_EN") or "en_1"
SLOWDOWN = max(0.5, min(2.0, _safe_float("SLOWDOWN", "0.97")))
DIALOGUE_PAUSE = max(0.0, min(3.0, _safe_float("DIALOGUE_PAUSE", "0.35")))
ANSWER_TEASE = _flag("ANSWER_TEASE", "on")
try:
    HOLIDAY_WINDOW = int(str(os.getenv("HOLIDAY_WINDOW") or "21").strip())
except (TypeError, ValueError):
    HOLIDAY_WINDOW = 21
HOLIDAY_WINDOW = max(0, HOLIDAY_WINDOW)
TEASE_PAUSE = 0.4
TEASE_RU_LABEL = "…А ВОТ ТУТ ИНТЕРЕСНО"
TEASE_EN_LABEL = "…AND HERE'S THE FUN PART"
LOOP_TAIL = 0.8
DONATE = os.getenv("LINK_DONATE") or ""
PARTNERS = os.getenv("PARTNER_LINKS") or ""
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
YT_MADE_FOR_KIDS = (os.getenv("YT_MADE_FOR_KIDS", "on") or "on").lower() in ("on", "1", "true", "yes")
HF_I2V_SPACE = (os.getenv("HF_I2V_SPACE") or "").strip()

KEEP_TMP = _flag("KEEP_TMP", "off")
KEEP_VIDEO = _flag("KEEP_VIDEO", "off")

MUSIC_VOLUME = 0.10
XF = 0.25
ZOOM_AMOUNT = 0.08
POP_VOLUME = 0.35
WHOOSH_VOLUME = 0.28
CAPTION_WORDS = 4
MAX_SCENE_DUR = 14.0
# 1080x1920 (Shorts full HD). Прежние 720x1280 → 1080x1920 дают заметный
# прирост детализации на телефонах. Все пиксельные размеры ниже
# масштабированы ×1.5 от прежних 720p, чтобы композиция выглядела так же.
VIEW_W, VIEW_H = 1080, 1920
PRE_CROP_W, PRE_CROP_H = 1290, 2295
RENDER_FPS = max(15, min(60, _safe_int("RENDER_FPS", "30")))

# ---------- Video render quality ----------
# CRF 19 → 18: чуть больше деталей на градиентах неба/фонов.
# preset medium → slow: заметно лучше сжатие, но рендер дольше ~40%.
# Если CI не успевает — задайте секрет RENDER_PRESET=medium.
# MAXRATE 8M → 14M: YouTube для 1080p рекомендует 12-15 Mbps;
# на 8M будут артефакты на плавных градиентах.
RENDER_CRF = (_clean_env("RENDER_CRF") or "18").strip()
RENDER_PRESET = (_clean_env("RENDER_PRESET") or "slow").strip().lower()
RENDER_MAXRATE = (_clean_env("RENDER_MAXRATE") or "14M").strip()
RENDER_BUFSIZE = (_clean_env("RENDER_BUFSIZE") or "28M").strip()

# ---------- Audio cleanup (в gs_render.normalize_audio, до loudnorm) ----------
# Highpass убирает низкочастотный гул от TTS,
# lowpass — «шип» выше 12 кГц,
# компрессор выравнивает громкость между репликами диалога.
AUDIO_HIGHPASS_HZ = _safe_int("AUDIO_HIGHPASS_HZ", "80")
AUDIO_LOWPASS_HZ = _safe_int("AUDIO_LOWPASS_HZ", "12000")
AUDIO_COMP_THRESHOLD_DB = _safe_float("AUDIO_COMP_THRESHOLD_DB", "-18.0")
AUDIO_COMP_RATIO = _safe_float("AUDIO_COMP_RATIO", "2.5")

_raw_img_cache = os.getenv("IMAGE_CACHE_DIR", ".cache/images")
IMAGE_CACHE_DIR = "" if _raw_img_cache.lower() in ("", "off", "no", "0", "false") else _raw_img_cache
HOOK_DUR = 1.8
HOOK_SIZE = 72               # было 48
HOOK_Y = 260                 # было 173
CTA_DUR = 2.4
CTA_SIZE = 63                # было 42
CTA_Y = 1515                 # было 1010
TEASE_Y = 225                # было 150
TEASE_SIZE = 60              # было hardcoded 40 в gs_captions
MUSIC_DUCK = 0.55
CAPTION_SIZE = 84            # было 56
CAPTION_ACTIVE = (255, 210, 0, 255)
CAPTION_KEY = (255, 140, 40, 255)
CAPTION_IDLE = (255, 255, 255, 255)
CAPTION_BG = (12, 12, 18, 150)
CAPTION_POP = 0.12
CAPTION_Y = 0.62
# Ширина переноса строки субтитров: 86% ширины кадра — пропорционально
# масштабируется с VIEW_W, поэтому одинаково выглядит и на 720p, и на 1080p.
CAPTION_MAX_W = int(VIEW_W * 0.86)
CTA_MAX_W = int(VIEW_W * 0.72)
TEASE_MAX_W = int(VIEW_W * 0.78)
LOGO_PATH = "logo.png"
WATERMARK_OPACITY = 0.7
WATERMARK_SIZE = 165         # было 110
USED_TOPICS_FILE = "used_topics.txt"
USED_MEMORY = 200
PROMPT_LIMIT = _safe_int("PROMPT_LIMIT", "500")
PROGRESS_HEIGHT = 9          # было 6
PROGRESS_MARGIN = 27         # было 18
THUMB_W, THUMB_H = 1280, 720     # обложка YouTube — отдельный размер, не трогаем
THUMB_MAX_BYTES = 2 * 1024 * 1024
THUMB_ON = _flag("THUMBNAIL", "on")
THUMB_TEXT = _flag("THUMB_TEXT", "on")
THUMB_FONT = os.getenv("THUMB_FONT") or "Lilita+One"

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
]
