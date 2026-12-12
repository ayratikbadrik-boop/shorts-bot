# -*- coding: utf-8 -*-
# gs_kaggle.py — оживление сцены через Kaggle GPU (LTX-Video i2v).
# Фолбэк для HF Space: у ZeroGPU ~5 минут GPU в день, у Kaggle ~30 часов
# в неделю. Механика: приватный kernel-скрипт со встроенным кадром (base64)
# пушится через Kaggle API, исполняется на T4, готовый mp4 скачивается
# из /kaggle/working. Секреты: KAGGLE_USERNAME, KAGGLE_KEY.

import base64, io, json, os, shutil, subprocess, tempfile, time
from PIL import Image

KAGGLE_USERNAME = (os.environ.get("KAGGLE_USERNAME") or "").strip()
KAGGLE_KEY = (os.environ.get("KAGGLE_KEY") or "").strip()
KERNEL_SLUG = (os.environ.get("KAGGLE_KERNEL_SLUG") or "shorts-i2v-runner").strip()
POLL_INTERVAL = 20
MAX_WAIT_MIN = float(os.environ.get("KAGGLE_MAX_WAIT_MIN") or "45")

OUT_NAME = "animated.mp4"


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
# занимала бы ~30 ГиБ.
try:
    pipe = LTXImageToVideoPipeline.from_pretrained(
        "Lightricks/LTX-Video", dtype=torch.float16)
except TypeError:
    pipe = LTXImageToVideoPipeline.from_pretrained(
        "Lightricks/LTX-Video", torch_dtype=torch.float16)

# НЕ pipe.to("cuda"): у T4 всего 14.5 ГиБ, а полный пайплайн LTX-Video
# даже в fp16 (~15 ГиБ: T5-XXL + трансформер + VAE) целиком не помещается —
# отсюда CUDA OOM при переносе всех компонентов разом. CPU offload держит
# компоненты в RAM и переносит на GPU только активный на время шага.
# Медленнее (перегонка весов), зато гарантированно влезает.
pipe.enable_model_cpu_offload()
try:
    # VAE-tiling: декод видео по плиткам — иначе декод 736x1280x121 кадров
    # тоже может упереться в память на этапе выхода из VAE.
    pipe.enable_vae_tiling()
except Exception:
    pass

video = pipe(image=img, prompt=PROMPT,
             negative_prompt="worst quality, blurry, jittery, distorted",
             width=W, height=H, num_frames=FRAMES,
             num_inference_steps=40, guidance_scale=3.0).frames[0]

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

    # Кадр -> JPEG (компактно) -> base64 прямо в скрипт раннера.
    buf = io.BytesIO()
    with Image.open(image_path) as im:
        im.convert("RGB").save(buf, "JPEG", quality=82)
    img_b64 = base64.b64encode(buf.getvalue()).decode("ascii")

    kdir = tempfile.mkdtemp(prefix="kgl_")
    runner_path = os.path.join(kdir, "runner.py")
    with open(runner_path, "w", encoding="utf-8") as f:
        f.write(_RUNNER_TMPL % {"prompt": (prompt or "")[:500], "img_b64": img_b64})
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
    for attempt in range(4):
        try:
            _cli(["kernels", "push", "-p", kdir], timeout=300)
            break
        except RuntimeError as e:
            if "409" in str(e) or "conflict" in str(e).lower():
                print(f"Kaggle: прошлый запуск ещё активен, жду (попытка {attempt + 1})")
                time.sleep(60)
            else:
                shutil.rmtree(kdir, ignore_errors=True)
                raise
    else:
        raise RuntimeError("Kaggle: kernel не удалось запустить (409 повторно)")

    print(f"Kaggle: kernel {kernel_id} запущен, жду завершения (до {MAX_WAIT_MIN} мин)")
    deadline = time.time() + (timeout_min or MAX_WAIT_MIN) * 60
    while time.time() < deadline:
        time.sleep(POLL_INTERVAL)
        st = _cli(["kernels", "status", kernel_id]).lower()
        if "complete" in st:
            outdir = tempfile.mkdtemp(prefix="kgl_out_")
            _cli(["kernels", "output", kernel_id, "-p", outdir], timeout=300)
            got = os.path.join(outdir, OUT_NAME)
            if not os.path.exists(got):
                raise RuntimeError("Kaggle: запуск завершился, но animated.mp4 нет")
            shutil.move(got, out_path)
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
