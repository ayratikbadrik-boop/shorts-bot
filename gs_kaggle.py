# -*- coding: utf-8 -*-
# gs_kaggle.py — оживление сцены через Kaggle GPU (LTX-Video i2v).
# Фолбэк для HF Space: у ZeroGPU ~5 минут GPU в день, у Kaggle ~30 часов
# в неделю. Механика: приватный kernel-скрипт со встроенным кадром (base64)
# пушится через Kaggle API, исполняется на T4, готовый mp4 скачивается
# из /kaggle/working. Секреты: KAGGLE_USERNAME, KAGGLE_KEY.

import base64, io, json, os, re, shutil, subprocess, tempfile, time
from PIL import Image


def _env_float(name, default):
    """Устойчивый парсинг float из env: битое значение — fallback, не краш импорта.

    Без этого битый env (KAGGLE_MAX_WAIT_MIN=abc) валил импорт модуля
    ValueError-ом. А animate_first_scene в gs_clips ловит только ImportError
    при ленивом импорте gs_kaggle — ValueError не ловится, и вся «оживлялка»
    сцены падала бы вместо того, чтобы оставить статику.
    """
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw)
    except ValueError:
        print(f"{name}={raw!r} не число — использую {default}")
        return default


def _env_int(name, default):
    """Устойчивый парсинг int из env: битое значение — fallback."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw)
    except ValueError:
        print(f"{name}={raw!r} не целое — использую {default}")
        return default


def _ffmpeg_exe():
    """Путь к ffmpeg: imageio-сборка, если системного нет.

    В CI системного ffmpeg может не быть — там только imageio-ffmpeg.
    Раньше перекодировка вызывала голый "ffmpeg" и падала по FileNotFoundError
    на ровном месте; молчаливый fallback ниже («беру как есть») скрывал это
    в логах, но видео после такого fallback могло быть с «чужим» timebase.
    """
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return "ffmpeg"


KAGGLE_USERNAME = (os.environ.get("KAGGLE_USERNAME") or "").strip()
KAGGLE_KEY = (os.environ.get("KAGGLE_KEY") or "").strip()
KERNEL_SLUG = (os.environ.get("KAGGLE_KERNEL_SLUG") or "shorts-i2v-runner").strip()
POLL_INTERVAL = 20
MAX_WAIT_MIN = _env_float("KAGGLE_MAX_WAIT_MIN", 45.0)
# Число шагов диффузии LTX-Video. 40 — качество; 24 — быстрее (~7 мин вместо
# ~11 мин генерации) с несущественной потерей. Перекрывается переменной
# окружения/workflow KAGGLE_I2V_STEPS.
NUM_STEPS = max(8, _env_int("KAGGLE_I2V_STEPS", 40))

# Токен HF для раннера: без него энкодер качает 219 шардов весов без
# аутентификации — в логе это «You are sending unauthenticated requests
# to the HF Hub» (строка 6 лога), медленно и с rate-limit. Шлём тот же
# HF_TOKEN, что и у Space. None означает «без токена» (анонимный режим).
_HF_TOKEN = (os.environ.get("HF_TOKEN") or "").strip() or None

OUT_NAME = "animated.mp4"

# «Перевод есть, но вернулся на русском» — частая история, когда LLM
# отвечает эхом на короткий system-prompt. В логе (строка 52) видно, как
# в T5-энкодер уехали 253 токена `<unk>`-шума и обрезались до 128. Детектор
# кириллицы в ответе перевода спасает от этого класса ошибок.
_CYRILLIC_RE = re.compile(r"[А-Яа-яЁё]")


class KaggleSkipped(RuntimeError):
    pass


def _cli(args, timeout=300):
    r = subprocess.run(["kaggle"] + args, capture_output=True, timeout=timeout)
    out = r.stdout.decode("utf-8", "ignore")
    err = r.stderr.decode("utf-8", "ignore")
    if r.returncode != 0:
        raise RuntimeError(f"kaggle {' '.join(args[:2])}: {err.strip()[-300:]}")
    return out


def _ensure_cli_and_creds():
    if not (KAGGLE_USERNAME and KAGGLE_KEY):
        raise KaggleSkipped("Kaggle: не заданы KAGGLE_USERNAME/KAGGLE_KEY")
    try:
        _cli(["--version"], timeout=30)
    except (FileNotFoundError, RuntimeError):
        subprocess.run(["pip", "install", "-q", "kaggle"], timeout=300)
        try:
            _cli(["--version"], timeout=30)
        except Exception as e:
            raise KaggleSkipped(f"Kaggle CLI не поднялся: {e}") from e
    kdir = os.path.expanduser("~/.kaggle")
    os.makedirs(kdir, exist_ok=True)
    path = os.path.join(kdir, "kaggle.json")
    if not os.path.exists(path):
        with open(path, "w") as f:
            json.dump({"username": KAGGLE_USERNAME, "key": KAGGLE_KEY}, f)
        os.chmod(path, 0o600)


_DEFAULT_ANIM_PROMPT = "gentle cartoon animation, subtle character movement, smooth motion, cinematic, high quality"


def _translate_prompt(prompt):
    """Перевод промта на английский и обрезка под лимит энкодера.

    T5-энкодер LTX-Video — английский (max_sequence_length=128 токенов):
    русский промт превращается в <unk>-токены и обрезается до половины —
    в логе ядра это было видно как «с <unk>астел<unk>н<unk>ми стенами…».

    ВАЖНО: LLM иногда возвращает ответ эхом на исходном языке (короткий
    system-prompt «Answer in English only» не всегда срабатывает). Проверка
    `20 <= len(out) <= 400` такую ситуацию пропускает — в реальном логе
    в энкодер уехал русский промт на 253 токена, обрезанный до 128.
    Поэтому после перевода явно проверяем отсутствие кириллицы; если она
    есть — считаем перевод неудавшимся и берём англоязычный дефолт.

    При любом сбое — англоязычный дефолт: движение без семантики лучше,
    чем шум вместо промта.
    """
    fallback = _DEFAULT_ANIM_PROMPT
    try:
        from gs_api import gpt
        out = gpt(
            "You are a translator for video generation prompts. "
            "Translate to English. Output ONLY the English translation, "
            "without quotes, prefixes or explanations.",
            f"Translate into simple English, keep it under 60 words:\n{prompt}",
            max_tokens=300, temperature=0.3)
        if isinstance(out, str):
            out = out.strip().strip("«»\"'")
            if _CYRILLIC_RE.search(out):
                print(f"Kaggle: перевод вернул кириллицу ({len(out)} симв.) — "
                      f"беру англоязычный дефолт")
                return fallback
            if 20 <= len(out) <= 400:
                print(f"Kaggle: промт переведён ({len(out)} симв.): {out[:80]}...")
                return out[:400]
            print(f"Kaggle: перевод не подошёл ({len(out)} симв.) — беру дефолт")
    except Exception as e:
        print(f"Kaggle: перевод промта не удался ({str(e)[:80]}) — беру дефолт")
    return fallback


_RUNNER_TMPL = r'''
# runner.py — исполняется на Kaggle GPU (T4). Кадр и промт вшиты при пуше.
import base64, io, os, subprocess
subprocess.run(["pip", "install", "-q", "-U",
                "diffusers>=0.32", "transformers", "accelerate"], check=False)

# Расширяемые сегменты аллокатора: меньше фрагментации при работе с
# большими компонентами. Должно быть выставлено ДО импорта torch.
os.environ.setdefault("PYTORCH_CUDA_ALLOC_CONF", "expandable_segments:True")

import numpy as np
import torch
from PIL import Image
from diffusers import LTXImageToVideoPipeline

PROMPT = %(prompt)r
IMG_B64 = %(img_b64)r
STEPS = %(steps)r
HF_TOKEN = %(hf_token)r  # None, если не задан в CI — тогда анонимный доступ
OUT = "/kaggle/working/animated.mp4"
W, H, FRAMES = 736, 1280, 121  # кратны 32 / 8; ~4 с при 30 fps

img = Image.open(io.BytesIO(base64.b64decode(IMG_B64))).convert("RGB")
scale = max(W / img.width, H / img.height)
img = img.resize((int(img.width * scale + 0.5), int(img.height * scale + 0.5)),
                 Image.LANCZOS)
left, top = (img.width - W) // 2, (img.height - H) // 2
img = img.crop((left, top, left + W, top + H))

# dtype вместо устаревшего torch_dtype (в свежих diffusers); для старых
# версий — фолбэк на torch_dtype. Загружаем в fp16: полная модель в fp32
# занимала бы ~30 ГиБ. token=HF_TOKEN убирает «unauthenticated requests»
# из лога и ускоряет скачивание 219 шардов весов.
_extra = {"token": HF_TOKEN} if HF_TOKEN else {}
try:
    pipe = LTXImageToVideoPipeline.from_pretrained(
        "Lightricks/LTX-Video", dtype=torch.float16, **_extra)
except TypeError:
    pipe = LTXImageToVideoPipeline.from_pretrained(
        "Lightricks/LTX-Video", torch_dtype=torch.float16, **_extra)

# НЕ pipe.to("cuda"): у T4 всего 14.5 ГиБ, а полный пайплайн LTX-Video
# даже в fp16 (~15 ГиБ: T5-XXL + трансформер + VAE) целиком не помещается —
# отсюда CUDA OOM при переносе всех компонентов разом. CPU offload держит
# компоненты в RAM и переносит на GPU только активный на время шага.
pipe.enable_model_cpu_offload()
try:
    # VAE-tiling: декод видео по плиткам — иначе декод 736x1280x121 кадров
    # тоже может упереться в память на этапе выхода из VAE.
    pipe.enable_vae_tiling()
except Exception:
    pass

# Живой лог: без него diffusers молчит всю генерацию, и лог ядра выглядит
# зависшим на 10-15 минут. Сигнатура callback: (pipe, step, timestep, kw),
# обязана вернуть callback_kwargs (иначе latents потеряются).
def _step_cb(_pipe, i, _t, kw):
    print(f"step {i + 1}/{STEPS}", flush=True)
    return kw

video = pipe(image=img, prompt=PROMPT,
             negative_prompt="worst quality, blurry, jittery, distorted",
             width=W, height=H, num_frames=FRAMES,
             num_inference_steps=STEPS, guidance_scale=3.0,
             callback_on_step_end=_step_cb).frames[0]

import imageio
arr = np.stack([np.asarray(f) for f in video]).astype("uint8")
imageio.mimwrite(OUT, arr, fps=30, quality=8)
print("done:", OUT, os.path.getsize(OUT))
'''


def animate_kaggle(image_path, prompt, out_path, timeout_min=None):
    """Оживляет кадр через Kaggle kernel. Возвращает out_path или кидает исключение."""
    _ensure_cli_and_creds()
    if not os.path.exists(image_path):
        raise KaggleSkipped(f"Kaggle: нет входного кадра {image_path}")

    kernel_id = f"{KAGGLE_USERNAME}/{KERNEL_SLUG}"

    # Промт: перевод на английский (энкодер LTX не понимает кириллицу).
    runner_prompt = _translate_prompt((prompt or "").strip())

    # Кадр -> JPEG (компактно) -> base64 прямо в скрипт раннера.
    buf = io.BytesIO()
    with Image.open(image_path) as im:
        im.convert("RGB").save(buf, "JPEG", quality=82)
    img_b64 = base64.b64encode(buf.getvalue()).decode("ascii")

    kdir = tempfile.mkdtemp(prefix="kgl_")
    runner_path = os.path.join(kdir, "runner.py")
    with open(runner_path, "w", encoding="utf-8") as f:
        f.write(_RUNNER_TMPL % {"prompt": runner_prompt,
                                "img_b64": img_b64, "steps": NUM_STEPS,
                                "hf_token": _HF_TOKEN})
    meta = {
        "id": kernel_id,
        "title": "Shorts I2V runner",
        "code_file": "runner.py",
        "language": "python",
        "kernel_type": "script",
        "is_private": True,
        "enable_gpu": True,
        "enable_internet": True,
        "dataset_sources": [],
        "kernel_sources": [],
        "competition_sources": [],
    }
    with open(os.path.join(kdir, "kernel-metadata.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)

    # Push: если прошлый запуск ещё активен, Kaggle отдаёт 409 — ждём и ретраим.
    pushed = False
    for attempt in range(4):
        try:
            _cli(["kernels", "push", "-p", kdir], timeout=300)
            pushed = True
            break
        except RuntimeError as e:
            if "409" in str(e) or "conflict" in str(e).lower():
                print(f"Kaggle: прошлый запуск ещё активен, жду (попытка {attempt + 1})")
                time.sleep(60)
            else:
                shutil.rmtree(kdir, ignore_errors=True)
                raise
    if not pushed:
        # После 4-х 409 kdir раньше утекал — чистим и здесь.
        shutil.rmtree(kdir, ignore_errors=True)
        raise RuntimeError("Kaggle: kernel не удалось запустить (409 повторно)")

    print(f"Kaggle: kernel {kernel_id} запущен, жду завершения (до {MAX_WAIT_MIN} мин)")
    # timeout_min=0 значит «выйти сразу», а не «взять дефолт»: `0 or MAX_WAIT_MIN`
    # подменял явный 0 на 45 минут. Проверяем на None.
    effective_timeout = MAX_WAIT_MIN if timeout_min is None else float(timeout_min)
    deadline = time.time() + effective_timeout * 60
    while time.time() < deadline:
        time.sleep(POLL_INTERVAL)
        st = _cli(["kernels", "status", kernel_id]).lower()
        if "complete" in st:
            outdir = tempfile.mkdtemp(prefix="kgl_out_")
            try:
                _cli(["kernels", "output", kernel_id, "-p", outdir], timeout=300)
                got = os.path.join(outdir, OUT_NAME)
                if not os.path.exists(got):
                    raise RuntimeError("Kaggle: запуск завершился, но animated.mp4 нет")
                # mp4 от imageio бывает с нестандартными метаданными (без faststart,
                # чужой timebase, без аудио-потока) — moviepy на нём спотыкается при
                # записи звука сцены. Перекодируем в канонический H.264/yuv420p/30fps.
                # audio=False в _render_scene убирает саму запись звука сцен (мёртвый
                # груз: финальная сборка берёт звук только из микса), а перекодировка
                # — вторая страховка от причуд контейнера imageio.
                try:
                    subprocess.run(
                        [_ffmpeg_exe(), "-y", "-loglevel", "error", "-i", got,
                         "-c:v", "libx264", "-preset", "medium", "-crf", "20",
                         "-pix_fmt", "yuv420p", "-r", "30", "-an",
                         "-movflags", "+faststart", out_path],
                        capture_output=True, timeout=300)
                    if not os.path.exists(out_path) or os.path.getsize(out_path) < 1000:
                        raise RuntimeError("файл не создан")
                    print(f"Kaggle: видео перекодировано -> {out_path}")
                except Exception as e:
                    print(f"Kaggle: перекодировка не удалась ({str(e)[:80]}) — беру как есть")
                    shutil.move(got, out_path)
            finally:
                # finally на внешнем try: если _cli output упадёт, outdir всё
                # равно удалится (раньше оставался). kdir чистим тут же —
                # успешная ветка больше не нужна.
                shutil.rmtree(outdir, ignore_errors=True)
                shutil.rmtree(kdir, ignore_errors=True)
            print(f"Kaggle: видео получено -> {out_path}")
            return out_path
        if "error" in st or "cancel" in st:
            try:
                _cli(["kernels", "output", kernel_id, "-p", kdir], timeout=120)
            except Exception:
                pass
            log_tail = ""
            logp = os.path.join(kdir, "log")
            if os.path.exists(logp):
                with open(logp, encoding="utf-8", errors="ignore") as f:
                    log_tail = f.read()[-400:]
            shutil.rmtree(kdir, ignore_errors=True)
            raise RuntimeError(f"Kaggle: kernel упал: {st.strip()} {log_tail}")
    raise RuntimeError("Kaggle: kernel не завершился за отведённое время")
