# -*- coding: utf-8 -*-
# Часть проекта generate_short (разбивка из одного файла)
#
# gs_kaggle.py — оживление кадров через Kaggle GPU (батч-режим).
#
# Что делает: за ОДИН запуск ядра оживляет все переданные кадры
# (LTX-Video img2img-video) и, если включено, интерполирует 30→60 fps
# через RIFE. Модель грузится в ядре один раз, поэтому батч из 6 кадров
# занимает ~30–35 мин против ~17 мин на каждую сцену отдельными запусками.
#
# Механика пуша: кадры сжимаются в JPEG и вшиваются в код ядра как base64.
# Каскад качества подбирается по фактическому размеру кода ядра, а не по
# эмпирическому бюджету base64 (см. _build_payload).
#
# Переменные окружения (читает РАННЕР, значения вшиваются в payload):
#   KAGGLE_I2V_STEPS   — шаги диффузии (дефолт 40)
#   KAGGLE_RIFE        — 1/0: интерполяция до 60 fps (дефолт 1)
#   KAGGLE_GUIDANCE    — guidance_scale LTX (дефолт 3.0)
#   KAGGLE_MAX_WAIT_MIN— окно ожидания ядра (дефолт 45)
#   KAGGLE_KERNEL_SLUG — слаг ядра (дефолт shorts-i2v-runner)
#   KAGGLE_MODEL_DATASET — (опц.) user/slug датасета с весами LTX
#                          (экономит ~5–10 мин на загрузке модели)
#   KAGGLE_USERNAME / KAGGLE_KEY — доступ (KaggleSkipped, если пусто)

import base64, io, json, os, re, shutil, sys, tempfile, time
from PIL import Image

# ---------- Конфиг ядра ----------

KERNEL_MODEL = "Lightricks/LTX-Video-0.9.7-distilled"
KERNEL_W, KERNEL_H = 480, 832
KERNEL_NUM_FRAMES = 97
KERNEL_FPS_OUT = 30
KERNEL_FPS_RIFE = 60
KERNEL_SEED = 42

# Лимит исходника ядра у Kaggle ~1 МБ; держим запас до ~950 КБ.
CODE_HARD_LIMIT = 950_000

# Каскад сжатия кадров: (качество JPEG, большая сторона).
_FRAME_QUALITY_TIERS = [(85, 896), (75, 768), (65, 640), (60, 560)]

# FIX: аварийный tier на случай, если даже минимальный штатный не влез.
# Раньше _force_payload использовал те же (60, 560), что и последний
# штатный tier, и генерировал идентичный по размеру код — то есть
# никогда не помогал, а RuntimeError срабатывал всегда.
_FORCE_QUALITY, _FORCE_SIDE = 50, 480

_MOTION_SUFFIX = (", the scene stays consistent, the character remains in "
                  "the frame, subtle natural movement, smooth slow camera "
                  "motion, no new objects appear")

_DEFAULT_ANIM_PROMPT = ("gentle cartoon animation, subtle character movement, "
                        "smooth motion, cinematic, high quality")

_CYRILLIC_RE = re.compile(r"[А-Яа-яЁё]")


class KaggleSkipped(Exception):
    """Kaggle-секреты не заданы или пакет не установлен — оживление пропускается."""


def _env_int(name, default):
    # FIX: срезаем кавычки/пробелы как в gs_publish._env_int. Раньше
    # KAGGLE_I2V_STEPS='"40"' уезжал в дефолт с ложным WARN.
    raw = (os.getenv(name) or "").strip().strip('"').strip("'").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        print(f"{name}={raw!r} не число — использую {default}")
        return default


def _env_float(name, default):
    raw = (os.getenv(name) or "").strip().strip('"').strip("'").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        print(f"{name}={raw!r} не число — использую {default}")
        return default


# ---------- Перевод промта RU→EN ----------

def _translate_en(text):
    if not text or all(ord(c) < 128 for c in text):
        return text
    api_key = (os.getenv("YANDEX_API_KEY") or "").strip()
    folder = (os.getenv("YANDEX_FOLDER_ID") or "").strip()
    if not api_key or not folder:
        return _DEFAULT_ANIM_PROMPT
    try:
        import urllib.request
        body = {
            "modelUri": f"gpt://{folder}/yandexgpt-lite",
            "completionOptions": {"temperature": 0.1, "maxTokens": "800"},
            "messages": [{"role": "user", "text":
                          "Переведи на английский язык описание сцены для генератора видео. "
                          "Ответь ТОЛЬКО переводом, без пояснений:\n" + text[:900]}],
        }
        req = urllib.request.Request(
            "https://llm.api.cloud.yandex.net/foundationModels/v1/completion",
            data=json.dumps(body).encode("utf-8"),
            headers={"Authorization": f"Api-Key {api_key}",
                     "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as r:
            data = json.load(r)
        out = (data["result"]["alternatives"][0]["message"]["text"] or "").strip()
        if out and not _CYRILLIC_RE.search(out):
            return out
        if out:
            print(f"  перевод вернул кириллицу ({len(out)} симв.) — беру англоязычный дефолт")
    except Exception as e:
        print(f"  перевод промта не удался ({type(e).__name__}) — беру англоязычный дефолт")
    return _DEFAULT_ANIM_PROMPT


# ---------- Сжатие кадров для payload ----------

def _frame_b64(path, max_side, quality):
    with Image.open(path) as im:
        img = im.convert("RGB")
        w, h = img.size
        scale = max_side / float(max(w, h))
        if scale < 1.0:
            img = img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=quality)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _model_local_dir():
    """OPT: путь к весам модели, если они залиты как Kaggle Dataset.
    Позволяет не качать ~5 ГБ с HF при каждом запуске ядра.

    Конвенция: датасет <user>/<slug>, файлы модели лежат в корне
    датасета → /kaggle/input/<slug>/. Если у вас другая раскладка —
    задайте KAGGLE_MODEL_DIR с точным путём внутри /kaggle/input/.
    """
    override = (os.getenv("KAGGLE_MODEL_DIR") or "").strip()
    if override:
        return override
    ds = (os.getenv("KAGGLE_MODEL_DATASET") or "").strip()
    if not ds:
        return None
    return f"/kaggle/input/{ds.split('/')[-1]}"


def _payload_base():
    rife = (os.getenv("KAGGLE_RIFE") or "1").lower() not in ("0", "off", "no", "false")
    payload = {
        "model": KERNEL_MODEL, "width": KERNEL_W, "height": KERNEL_H,
        "num_frames": KERNEL_NUM_FRAMES,
        "steps": _env_int("KAGGLE_I2V_STEPS", 40),
        "guidance": _env_float("KAGGLE_GUIDANCE", 3.0),
        "seed": KERNEL_SEED,
        "fps_out": KERNEL_FPS_OUT, "fps_rife": KERNEL_FPS_RIFE, "rife": rife,
    }
    local_dir = _model_local_dir()
    if local_dir:
        payload["local_model_dir"] = local_dir
    return payload


def _translate_all(items):
    cache = {}
    translated = []
    for _, prompt in items:
        p = (prompt or "").strip()[:500]
        if p not in cache:
            cache[p] = _translate_en(p)[:460] + _MOTION_SUFFIX
        translated.append(cache[p])
    return translated


def _build_payload(items):
    """Каскад качества по фактическому размеру кода ядра.

    FIX: раньше сравнивали PAYLOAD_BUDGET=700 КБ с суммой base64-строк
    кадров. После json.dumps + base64.encode всего payload (ещё +33%
    к base64) реальный размер кода ядра ~953 КБ — уже выше CODE_HARD_LIMIT
    (950 КБ). То есть каскад никогда не выигрывал, всегда срабатывал
    _force_payload с минимальным качеством. Теперь кодируем код ядра
    целиком на каждом tier и сравниваем с лимитом напрямую.

    Возвращает (payload, code) — code уже собран, чтобы не кодировать
    base64 дважды.
    """
    translated = _translate_all(items)
    base = _payload_base()
    payload = None
    code = None
    for q, side in _FRAME_QUALITY_TIERS:
        frames = [{"img_b64": _frame_b64(p, side, q), "prompt": tp}
                  for (p, _), tp in zip(items, translated)]
        payload = dict(base, frames=frames)
        code = _kernel_code(payload)
        size = len(code)
        if size <= CODE_HARD_LIMIT:
            print(f"Kaggle: код ядра {size // 1024} КБ (JPEG q{q}, сторона {side})")
            return payload, code
        print(f"Kaggle: код ядра {size // 1024} КБ > {CODE_HARD_LIMIT // 1024} КБ — жму сильнее")
    print("Kaggle: минимальный tier не влез — беру последний как есть")
    return payload, code


def _force_payload(items):
    translated = _translate_all(items)
    # FIX: (50, 480) сильнее последнего штатного tier (60, 560).
    # Раньше здесь стояли те же (560, 60) и _force_payload давал
    # побайтово тот же код — аварийный сценарий не срабатывал.
    frames = [{"img_b64": _frame_b64(p, _FORCE_SIDE, _FORCE_QUALITY),
               "prompt": tp}
              for (p, _), tp in zip(items, translated)]
    return dict(_payload_base(), frames=frames)


# ---------- Код ядра ----------

_KERNEL_TEMPLATE = """# -*- coding: utf-8 -*-
# Автогенерируемый runner: батч-оживление кадров LTX-Video (+ RIFE 30→60 fps).
import base64, io, json, os, subprocess, sys, time
import numpy as np
import torch
from PIL import Image

PAYLOAD = json.loads(base64.b64decode(r'''__PAYLOAD__''').decode("utf-8"))

def log(*a):
    print(*a, flush=True)

log("GPU:", torch.cuda.get_device_name(0) if torch.cuda.is_available() else "НЕТ")
log(f"конфиг: steps={PAYLOAD['steps']} frames={PAYLOAD['num_frames']} "
    f"{PAYLOAD['width']}x{PAYLOAD['height']} RIFE={'вкл' if PAYLOAD['rife'] else 'выкл'}")

# FIX: ставим только отсутствующие пакеты. Раньше pip install без пина
# мог перетереть предустановленные в образе Kaggle версии diffusers,
# и сигнатура decode_timestep или имя LTXImageToVideoPipeline расходились
# с кодом. Теперь — минимум изменений.
def _has(name):
    try:
        __import__(name)
        return True
    except ImportError:
        return False

_need = [pkg for pkg, mod in [
    ("diffusers", "diffusers"),
    ("transformers", "transformers"),
    ("accelerate", "accelerate"),
    ("imageio", "imageio"),
    ("imageio-ffmpeg", "imageio_ffmpeg"),
    ("sentencepiece", "sentencepiece"),
] if not _has(mod)]
if _need:
    log("устанавливаю:", _need)
    subprocess.run([sys.executable, "-m", "pip", "install", "-q", *_need], check=False)
else:
    log("все пакеты уже в образе Kaggle")

try:
    from diffusers import LTXImageToVideoPipeline as PipeCls
    PIPE_NAME = "LTXImageToVideoPipeline"
except ImportError:
    from diffusers import LTXConditionPipeline as PipeCls
    PIPE_NAME = "LTXConditionPipeline"
log("pipeline:", PIPE_NAME)

NEG = ("blurry, low quality, watermark, text, jpeg artifacts, ugly, "
       "deformed, distorted, worst quality, "
       "character disappears, empty scene, fade to black, "
       "morphing, changing identity, new objects appearing")

def encode(frames, fps, path):
    import imageio.v2 as imageio
    with imageio.get_writer(path, fps=fps, codec="libx264", quality=8,
                            macro_block_size=1,
                            output_params=["-pix_fmt", "yuv420p"]) as w:
        for f in frames:
            w.append_data(f)
    return path

def cover_crop(img, tw, th):
    scale = max(tw / img.width, th / img.height)
    nw = max(tw, int(round(img.width * scale)))
    nh = max(th, int(round(img.height * scale)))
    if (nw, nh) != img.size:
        img = img.resize((nw, nh), Image.LANCZOS)
    left = (nw - tw) // 2
    top = (nh - th) // 2
    return img.crop((left, top, left + tw, top + th))

# ---------------- RIFE 30->60 fps ----------------

_RIFE_MODEL = None

def _get_rife():
    global _RIFE_MODEL
    if _RIFE_MODEL is not None:
        return _RIFE_MODEL
    if not os.path.isdir("Practical-RIFE"):
        subprocess.run(["git", "clone", "--depth", "1",
                        "https://github.com/hzwer/Practical-RIFE",
                        "Practical-RIFE"], check=True, capture_output=True)
    sys.path.insert(0, "Practical-RIFE")
    from model.RIFE_HDv3 import Model
    from huggingface_hub import snapshot_download
    root = snapshot_download("hzwer/Practical-RIFE")
    wdir = None
    for dirpath, _dirnames, filenames in os.walk(root):
        if "train_log" in dirpath and any(f.endswith(".pth") for f in filenames):
            wdir = dirpath
            break
    if wdir is None:
        for dirpath, _dirnames, filenames in os.walk(root):
            if any(f.endswith(".pth") for f in filenames):
                wdir = dirpath
                break
    if wdir is None:
        raise RuntimeError("веса RIFE не найдены в репозитории")
    m = Model()
    m.load_model(wdir, -1)
    m.eval()
    m.device()
    _RIFE_MODEL = m
    return m

def _to_t(img):
    arr = np.asarray(img, dtype=np.float32) / 255.0
    return torch.from_numpy(arr).permute(2, 0, 1)[None].cuda()

def rife_2x(frames):
    m = _get_rife()
    out = [frames[0]]
    for a, b in zip(frames[:-1], frames[1:]):
        with torch.no_grad():
            mid = m.inference(_to_t(a), _to_t(b), torch.tensor(0.5).cuda())
        out.append(Image.fromarray(
            (mid[0].clamp(0, 1).permute(1, 2, 0).cpu().numpy() * 255.0).astype(np.uint8)))
        out.append(b)
    return out

# ---------------- Основной цикл ----------------

t0 = time.time()

# OPT: если веса LTX залиты как Kaggle Dataset, грузим локально —
# экономит ~5–10 минут на загрузке с HF при каждом запуске.
model_path = PAYLOAD.get("local_model_dir") or PAYLOAD["model"]
if PAYLOAD.get("local_model_dir") and not os.path.isdir(PAYLOAD["local_model_dir"]):
    log(f"local_model_dir {PAYLOAD['local_model_dir']} не найден — "
        f"fallback на {PAYLOAD['model']}")
    model_path = PAYLOAD["model"]
log("загружаю модель", model_path, "...")

# FIX: low_cpu_mem_usage=True — стриминг шардов через accelerate,
# пик RAM падает с ~13 ГБ до ~4–5 ГБ. Без этого на T4 OOM-killer
# убивает процесс на ~4/6 checkpoint shards (у Kaggle ~13 ГБ RAM).
pipe = PipeCls.from_pretrained(
    model_path,
    torch_dtype=torch.float16,
    low_cpu_mem_usage=True,
)

try:
    pipe.to("cuda")
    log(f"модель полностью на GPU за {time.time() - t0:.0f} c")
except Exception as e:
    if "out of memory" in str(e).lower() or "cuda" in str(e).lower():
        log(f"CUDA OOM при переносе на GPU ({type(e).__name__}) — "
            f"перезагружаю с model_cpu_offload")
        del pipe
        torch.cuda.empty_cache()
        pipe = PipeCls.from_pretrained(
            model_path,
            torch_dtype=torch.float16,
            low_cpu_mem_usage=True,
        )
        pipe.enable_model_cpu_offload()
        log(f"модель с CPU-offload за {time.time() - t0:.0f} c")
    else:
        raise

try:
    pipe.enable_vae_tiling()
except Exception:
    pass

def _step_cb(pipe, i, t, kw):
    log(f"step {i + 1}/{PAYLOAD['steps']}")
    return kw

results = []
for idx, item in enumerate(PAYLOAD["frames"]):
    t_s = time.time()
    try:
        img = Image.open(io.BytesIO(base64.b64decode(item["img_b64"]))).convert("RGB")
        img = cover_crop(img, PAYLOAD["width"], PAYLOAD["height"])
        gen = torch.Generator(device="cuda").manual_seed(PAYLOAD["seed"] + idx)
        call = dict(image=img, prompt=item["prompt"], negative_prompt=NEG,
                    width=PAYLOAD["width"], height=PAYLOAD["height"],
                    num_frames=PAYLOAD["num_frames"],
                    num_inference_steps=PAYLOAD["steps"],
                    guidance_scale=PAYLOAD["guidance"],
                    generator=gen,
                    callback_on_step_end=_step_cb)
        try:
            video = pipe(decode_timestep=0.05, decode_noise_scale=0.025,
                         **call).frames[0]
        except TypeError:
            video = pipe(**call).frames[0]
        fps = PAYLOAD["fps_out"]
        if PAYLOAD["rife"]:
            try:
                t_r = time.time()
                video = rife_2x(video)
                fps = PAYLOAD["fps_rife"]
                log(f"RIFE: {len(video)} кадров @ {fps} fps за {time.time() - t_r:.0f} c")
            except Exception as e:
                log(f"RIFE не удался ({type(e).__name__}: {str(e)[:120]}) — "
                    f"остаётся {PAYLOAD['fps_out']} fps")
        outp = f"clip{idx}.mp4"
        encode(video, fps, outp)
        size = os.path.getsize(outp)
        results.append({"i": idx, "ok": True, "fps": fps, "size": size,
                        "sec": round(time.time() - t_s)})
        log(f"клип {idx + 1}/{len(PAYLOAD['frames'])} готов "
            f"({time.time() - t_s:.0f} c, {size // 1024} КБ, {fps} fps)")
    except Exception as e:
        results.append({"i": idx, "ok": False,
                        "err": f"{type(e).__name__}: {str(e)[:200]}"})
        log(f"клип {idx + 1} не удался: {type(e).__name__}: {str(e)[:200]}")

with open("batch_result.json", "w") as f:
    json.dump({"results": results, "fps_out": PAYLOAD["fps_out"]}, f,
              ensure_ascii=False, indent=1)
log("Готово:", sum(1 for r in results if r["ok"]), "из", len(results))
"""


def _kernel_code(payload):
    data = json.dumps(payload, ensure_ascii=False)
    token = base64.b64encode(data.encode("utf-8")).decode("ascii")
    return _KERNEL_TEMPLATE.replace("__PAYLOAD__", token)


# ---------- Push / poll / pull ----------

def _api():
    user = (os.getenv("KAGGLE_USERNAME") or "").strip()
    key = (os.getenv("KAGGLE_KEY") or "").strip()
    if not user or not key:
        raise KaggleSkipped("нет KAGGLE_USERNAME/KAGGLE_KEY")
    try:
        from kaggle.api.kaggle_api_extended import KaggleApi
    except ImportError:
        raise KaggleSkipped("пакет kaggle не установлен")
    # FIX: setdefault не перезаписывает уже существующие в окружении
    # переменные. Если у пользователя в ~/.bashrc или в env контейнера
    # лежали старые/чужие KAGGLE_USERNAME/KAGGLE_KEY — api.authenticate()
    # падал на 401/403, и это выглядело как «Kaggle не подключается».
    # Присваиваем жёстко те значения, которые видит раннер.
    os.environ["KAGGLE_USERNAME"] = user
    os.environ["KAGGLE_KEY"] = key
    api = KaggleApi()
    api.authenticate()
    return api, user


def _push_kernel(api, user, slug, code):
    with tempfile.TemporaryDirectory() as kd:
        # OPT: если задан KAGGLE_MODEL_DATASET — подключаем его как источник.
        # Ядро увидит веса в /kaggle/input/<slug>/ без загрузки с HF.
        dataset_sources = []
        ds = (os.getenv("KAGGLE_MODEL_DATASET") or "").strip()
        if ds:
            dataset_sources.append(ds)
        meta = {
            "id": f"{user}/{slug}",
            # FIX: Kaggle генерирует URL-слаг из поля "title", а не из "id".
            # Если title не задан — Kaggle берёт его из дефолта и слаг
            # получается другим, чем в id. При повторном пуше Kaggle
            # воспринимает это как создание нового ядра с занятым именем
            # и возвращает 409 Conflict. Явно дублируем slug в title.
            "title": slug,
            "licenses": [{"name": "apache-2.0"}],
            "language": "python",
            "enable_gpu": True,
            "enable_internet": True,
            "is_private": True,
            "code_file": "runner.py",
            "kernel_type": "script",
            "competition_sources": [],
            "dataset_sources": dataset_sources,
            "model_sources": [],
            "kernel_sources": [],
        }
        with open(os.path.join(kd, "kernel-metadata.json"), "w") as f:
            json.dump(meta, f)
        with open(os.path.join(kd, "runner.py"), "w") as f:
            f.write(code)
        print(f"Kaggle: ядро {user}/{slug} пушится ({len(code) // 1024} КБ)...")
        for attempt in range(3):
            try:
                api.kernels_push(kd)
                return
            except Exception as e:
                msg = str(e)
                # FIX: 409 — конфликт слага или параллельный пуш.
                if "409" in msg or "conflict" in msg.lower():
                    print(f"Kaggle: 409 (предыдущая версия ещё работает), "
                          f"жду 60 с ({attempt + 1}/3)")
                    time.sleep(60)
                    continue
                # FIX: 400 по размеру кода — раньше просто пробрасывалось,
                # и пользователь видел «непонятную» ошибку Kaggle API.
                # Теперь явно сообщаем причину.
                low = msg.lower()
                if "400" in msg and ("megabyte" in low or "size" in low
                                     or "too large" in low or "payload" in low):
                    raise RuntimeError(
                        f"Kaggle отклонил ядро по размеру кода "
                        f"({len(code) // 1024} КБ > лимита 1 МБ). "
                        f"Уменьшите батч кадров или агрессивнее сжимайте их."
                    ) from e
                # FIX: 401/403 — проблема с ключами. Даём понятный текст
                # вместо голого стектрейса от Kaggle API.
                if "401" in msg or "403" in msg or "unauthor" in low or "forbidden" in low:
                    raise RuntimeError(
                        f"Kaggle отклонил ключи (401/403). Проверьте "
                        f"KAGGLE_USERNAME/KAGGLE_KEY, срок жизни API-токена "
                        f"и что он не отозван в настройках аккаунта."
                    ) from e
                raise
        raise RuntimeError("не удалось запушить ядро: предыдущие версии не освободились")


def _extract_status(st):
    """Достаёт строковое имя статуса ядра.

    FIX: в текущей версии kaggle API `status` — это IntEnum, где
    .value = 0/1/2/3 (queued/running/complete/error). Старый код
    возвращал str(.value) → "0", "1", и _wait_kernel не узнавал
    ни complete, ни error, уходя в timeout. Теперь приоритет:
    .name (строка, "QUEUED"/"RUNNING"/"COMPLETE"/"ERROR") → .value
    (если это StrEnum или старая версия kaggle) → str(st).
    """
    if st is None:
        return ""
    if isinstance(st, dict):
        st = st.get("status")
    else:
        st = getattr(st, "status", st)
    if st is None:
        return ""
    # Сначала .name — у IntEnum это "QUEUED"/"RUNNING"/"COMPLETE"/"ERROR".
    name = getattr(st, "name", None)
    if name:
        return str(name).strip().lower()
    # Потом .value — на случай, если это StrEnum или старая версия kaggle.
    val = getattr(st, "value", None)
    if val is not None:
        return str(val).strip().lower()
    return str(st).strip().lower()


def _dump_kernel_log(api, user, slug, tail_chars=3000):
    """FIX: при error/таймауте тянем хвост лога + batch_result.json.
    batch_result содержит per-clip ошибки — раньше они были видны
    только если ядро дошло до записи файла, а на error-статусе мы
    сюда попадали без этого контекста.
    """
    try:
        with tempfile.TemporaryDirectory() as td:
            # FIX: в kaggle>=1.8 сигнатура kernels_output(kernel, path=...),
            # где kernel — строка "user/slug". Старый вызов
            # api.kernels_output(user, slug, path=td) давал
            # TypeError: got multiple values for argument 'path'.
            api.kernels_output(f"{user}/{slug}", path=td)
            # хвост лога
            log_found = False
            for name in ("runner.log", "log.txt", "output.log"):
                p = os.path.join(td, name)
                if os.path.exists(p):
                    with open(p, encoding="utf-8", errors="ignore") as f:
                        tail = f.read()[-tail_chars:]
                    print(f"Kaggle: хвост лога ядра ({name}, последние "
                          f"{tail_chars} симв.):\n{tail}")
                    log_found = True
                    break
            if not log_found:
                print(f"Kaggle: лог ядра не найден среди output (файлы: "
                      f"{os.listdir(td)[:20]})")
            # per-clip ошибки
            br = os.path.join(td, "batch_result.json")
            if os.path.exists(br):
                try:
                    with open(br, encoding="utf-8") as f:
                        data = json.load(f)
                    fails = [r for r in data.get("results", []) if not r.get("ok")]
                    if fails:
                        print("Kaggle: ошибки клипов из batch_result.json:")
                        for r in fails:
                            print(f"  clip{r.get('i')}: {r.get('err')}")
                except Exception as e:
                    print(f"Kaggle: batch_result.json не прочитался ({e})")
    except Exception as e:
        print(f"Kaggle: лог ядра вытянуть не удалось "
              f"({type(e).__name__}: {str(e)[:120]})")


def _wait_kernel(api, user, slug, deadline_min):
    """Пулинг статуса ядра. Возвращает 'complete' / 'error' / 'timeout'.

    FIX: порядок проверок — сначала error/cancel, потом complete.
    Иначе гипотетический статус 'complete_with_errors' уйдёт в success.
    """
    t0 = time.time()
    budget = max(60, deadline_min * 60)
    last_status = ""
    while time.time() - t0 < budget:
        try:
            try:
                st = api.kernels_status(f"{user}/{slug}")
            except TypeError:
                st = api.kernels_status(user, slug)
            status = _extract_status(st)
        except Exception as e:
            msg = str(e)
            if "409" in msg:
                time.sleep(30)
                continue
            print(f"Kaggle: статус недоступен ({type(e).__name__}: {msg[:80]})")
            time.sleep(30)
            continue
        if status and status != last_status:
            print(f"Kaggle: статус ядра — {status}")
            last_status = status
        # FIX: сначала ошибки/отмены — иначе 'complete_*' с ошибкой
        # может пройти как успех.
        if "error" in status or "cancel" in status:
            _dump_kernel_log(api, user, slug)
            return "error"
        if "complete" in status:
            return "complete"
        time.sleep(20)
    return "timeout"


def _pull_output(api, user, slug, dst):
    os.makedirs(dst, exist_ok=True)
    # FIX: в kaggle>=1.8 сигнатура kernels_output(kernel, path=...).
    api.kernels_output(f"{user}/{slug}", path=dst)


# ---------- Публичный API ----------

def animate_scenes_batch(items, out_dir):
    if not items:
        return []
    api, user = _api()
    slug = (os.getenv("KAGGLE_KERNEL_SLUG") or "shorts-i2v-runner").strip()

    payload, code = _build_payload(items)
    if len(code) > CODE_HARD_LIMIT:
        print(f"Kaggle: исходник ядра {len(code) // 1024} КБ > "
              f"{CODE_HARD_LIMIT // 1024} КБ — сжимаю кадры до минимума "
              f"(q{_FORCE_QUALITY}/{_FORCE_SIDE})")
        payload = _force_payload(items)
        code = _kernel_code(payload)
        if len(code) > CODE_HARD_LIMIT:
            raise RuntimeError(
                f"исходник ядра {len(code) // 1024} КБ всё ещё больше лимита "
                f"{CODE_HARD_LIMIT // 1024} КБ — слишком много или больших кадров в батче")
    _push_kernel(api, user, slug, code)

    # FIX: max(1, ...) — при KAGGLE_MAX_WAIT_MIN=0 раньше был мгновенный
    # timeout (бюджет 0, цикл не выполняется ни разу).
    deadline_min = max(1, _env_int("KAGGLE_MAX_WAIT_MIN", 45))
    status = _wait_kernel(api, user, slug, deadline_min)
    if status != "complete":
        raise RuntimeError(f"ядро завершилось со статусом {status} "
                           f"(окно {deadline_min} мин)")

    with tempfile.TemporaryDirectory() as od:
        _pull_output(api, user, slug, od)
        res = {}
        res_path = os.path.join(od, "batch_result.json")
        if os.path.exists(res_path):
            try:
                res = json.load(open(res_path, encoding="utf-8"))
            except Exception as e:
                print(f"Kaggle: batch_result.json не прочитался ({e})")
        for r in res.get("results", []):
            if not r.get("ok"):
                print(f"Kaggle: клип {r.get('i')} не удался в ядре: {r.get('err')}")

        os.makedirs(out_dir, exist_ok=True)
        out_paths = []
        for i in range(len(items)):
            src = os.path.join(od, f"clip{i}.mp4")
            if os.path.exists(src):
                dst = os.path.join(out_dir, f"scene{i}_anim.mp4")
                shutil.copy(src, dst)
                out_paths.append(dst)
            else:
                out_paths.append(None)
        ok = sum(1 for p in out_paths if p)
        if ok == 0:
            raise RuntimeError("Kaggle: ни одного клипа в output — ядро отработало пусто")
        print(f"Kaggle: получено клипов {ok} из {len(items)}")
        return out_paths


def animate_kaggle(image_path, prompt, out):
    out_dir = os.path.dirname(out) or "."
    res = animate_scenes_batch([(image_path, prompt)], out_dir)
    if res and res[0]:
        if os.path.abspath(res[0]) != os.path.abspath(out):
            shutil.copy(res[0], out)
        return out
    return None
