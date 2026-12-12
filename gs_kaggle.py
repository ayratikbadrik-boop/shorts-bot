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
# Механика пуша: кадры сжимаются в JPEG и вшиваются в код ядра как base64
# (Kaggle ограничивает размер исходника ядра — есть каскад качества:
# 85/896 → 75/768 → 65/640, пока payload не уложится в бюджет).
# Ядро кладёт clip{i}.mp4 + batch_result.json в /kaggle/working,
# раннер скачивает output и раскладывает файлы по out_dir.
#
# Против дрифта персонажа (LTX уходит от исходного кадра):
#   - кадры 97 вместо 121 — дрифт копится во времени, клип лупится в сборке;
#   - к промту добавляется якорь согласованности (_MOTION_SUFFIX);
#   - в negative-prompt добавлены исчезновение/метаморфозы;
#   - decode_timestep=0.05 / decode_noise_scale=0.025 (рекомендация LTX).
#
# Переменные окружения (читает РАННЕР, значения вшиваются в payload):
#   KAGGLE_I2V_STEPS   — шаги диффузии (дефолт 40)
#   KAGGLE_RIFE        — 1/0: интерполяция до 60 fps (дефолт 1)
#   KAGGLE_GUIDANCE    — guidance_scale LTX (дефолт 3.0)
#   KAGGLE_MAX_WAIT_MIN— окно ожидания ядра (дефолт 45)
#   KAGGLE_KERNEL_SLUG — слаг ядра (дефолт shorts-i2v-runner)
#   KAGGLE_USERNAME / KAGGLE_KEY — доступ (KaggleSkipped, если пусто)
#
# Промты переводятся на английский (YandexGPT) ДО вшивания: кириллица в
# LTX даёт <unk>-артефакты в видео. Перевод кэшируется по хэшу промта.
# Если перевод вернул кириллицу (LLM иногда эхоит вход), откатываемся на
# англоязычный дефолт — иначе весь смысл перевода теряется.

import base64, io, json, os, re, shutil, sys, tempfile, time
from PIL import Image

# ---------- Конфиг ядра ----------

KERNEL_MODEL = "Lightricks/LTX-Video-0.9.7-distilled"   # distilled: быстрее на равных шагах
KERNEL_W, KERNEL_H = 480, 832          # портрет 9:16-ish, кратно 32
# 97 = 8k+1 (~3.2 с на 30 fps). Дрифт LTX копится во времени: последние
# полторы секунды 121-кадрового клипа самые «плывущие». Клип всё равно
# лупится в build_anim_clip до длительности сцены — визуально не теряем.
KERNEL_NUM_FRAMES = 97
KERNEL_FPS_OUT = 30
KERNEL_FPS_RIFE = 60
KERNEL_SEED = 42
PAYLOAD_BUDGET = 700_000               # бюджет payload в байтах до вшивания

# Лимит исходника ядра у Kaggle ~1 МБ; держим запас до ~950 КБ.
CODE_HARD_LIMIT = 950_000

# Каскад сжатия кадров: (качество JPEG, большая сторона)
_FRAME_QUALITY_TIERS = [(85, 896), (75, 768), (65, 640), (60, 560)]

# Якорь согласованности: LTX слушает промт сильнее, чем исходный кадр.
# Художественный промт сцены («из тарелки звучат ноты») провоцирует модель
# додумывать объекты — персонаж при этом расплывается и исчезает. Якорь
# удерживает сцену целостной и не мешает естественному движению.
_MOTION_SUFFIX = (", the scene stays consistent, the character remains in "
                  "the frame, subtle natural movement, smooth slow camera "
                  "motion, no new objects appear")

# Дефолтный англоязычный промт: используется, если перевод не удался или
# вернулся на русском. Движение без семантики лучше, чем <unk>-шум в T5.
_DEFAULT_ANIM_PROMPT = ("gentle cartoon animation, subtle character movement, "
                        "smooth motion, cinematic, high quality")

# Детектор кириллицы в ответе перевода. Старый баг: LLM отвечал эхом на
# входе, проверка длины пропускала, в T5-энкодер уезжали <unk>-токены.
_CYRILLIC_RE = re.compile(r"[А-Яа-яЁё]")


class KaggleSkipped(Exception):
    """Kaggle-секреты не заданы или пакет не установлен — оживление пропускается."""


def _env_int(name, default):
    raw = (os.getenv(name) or "").strip()
    try:
        return int(raw) if raw else default
    except ValueError:
        print(f"{name}={raw!r} не число — использую {default}")
        return default


def _env_float(name, default):
    raw = (os.getenv(name) or "").strip()
    try:
        return float(raw) if raw else default
    except ValueError:
        print(f"{name}={raw!r} не число — использую {default}")
        return default


# ---------- Перевод промта RU→EN ----------

def _translate_en(text):
    """RU-промт → EN через YandexGPT. Латиница/пустышка проходит как есть.

    Перевод нужен, потому что кириллица в текстовом энкодере LTX даёт
    <unk> в видеоряду. Если перевод не удался ИЛИ вернул кириллицу
    (LLM иногда эхоит вход), подставляем англоязычный дефолт — иначе
    весь смысл перевода теряется.
    """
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
    """Кадр → JPEG → base64. Ресайз только вниз, пропорции сохраняются."""
    with Image.open(path) as im:
        img = im.convert("RGB")
        w, h = img.size
        scale = max_side / float(max(w, h))
        if scale < 1.0:
            img = img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=quality)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _payload_base():
    """Общие поля payload. Один источник для _build_payload и _force_payload,
    чтобы guidance/rife/steps не разъезжались между каскадом и аварийным путём.
    """
    rife = (os.getenv("KAGGLE_RIFE") or "1").lower() not in ("0", "off", "no", "false")
    return {
        "model": KERNEL_MODEL, "width": KERNEL_W, "height": KERNEL_H,
        "num_frames": KERNEL_NUM_FRAMES,
        "steps": _env_int("KAGGLE_I2V_STEPS", 40),
        "guidance": _env_float("KAGGLE_GUIDANCE", 3.0),
        "seed": KERNEL_SEED,
        "fps_out": KERNEL_FPS_OUT, "fps_rife": KERNEL_FPS_RIFE, "rife": rife,
    }


def _translate_all(items):
    """Переводит промты с кэшем по усечённой строке. Возвращает список EN-промтов.

    Кэш по `prompt.strip()[:500]` безопасен: ровно эта строка уходит в LTX.
    К каждому переводу добавляется якорь согласованности (_MOTION_SUFFIX) —
    против дрифта/исчезновения персонажа.

    FIX: суффикс добавляется ПОСЛЕ обрезки перевода, а не вместе с ним.
    Раньше `(_translate_en(p) + _MOTION_SUFFIX)[:600]` на длинном переводе
    (450+ символов) отрезал хвост якоря, и anti-drift ослаблялся. Теперь
    перевод режется до 460, суффикс (~140 симв.) идёт целиком.
    """
    cache = {}
    translated = []
    for _, prompt in items:
        p = (prompt or "").strip()[:500]
        if p not in cache:
            cache[p] = _translate_en(p)[:460] + _MOTION_SUFFIX
        translated.append(cache[p])
    return translated


def _build_payload(items):
    """Каскад качества до бюджета. Возвращает payload с переводами промтов."""
    translated = _translate_all(items)
    base = _payload_base()
    payload = None
    for q, side in _FRAME_QUALITY_TIERS:
        frames = [{"img_b64": _frame_b64(p, side, q), "prompt": tp}
                  for (p, _), tp in zip(items, translated)]
        total = sum(len(f["img_b64"]) for f in frames)
        payload = dict(base, frames=frames)
        if total <= PAYLOAD_BUDGET:
            print(f"Kaggle: payload {total // 1024} КБ (JPEG q{q}, сторона {side})")
            return payload
        print(f"Kaggle: payload {total // 1024} КБ не влез в бюджет — жму сильнее")
    print("Kaggle: даже минимальное качество не уложилось — беру последний tier как есть")
    return payload


def _force_payload(items):
    """Аварийный payload: минимальный уровень качества, без каскада."""
    translated = _translate_all(items)
    frames = [{"img_b64": _frame_b64(p, 560, 60), "prompt": tp}
              for (p, _), tp in zip(items, translated)]
    return dict(_payload_base(), frames=frames)


# ---------- Код ядра ----------

_KERNEL_TEMPLATE = """# -*- coding: utf-8 -*-
# Автогенерируемый runner: батч-оживление кадров LTX-Video (+ RIFE 30→60 fps).
# Пушится из CI, кадры вшиты в PAYLOAD как base64-JPEG.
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

subprocess.run([sys.executable, "-m", "pip", "install", "-q",
                "diffusers", "transformers", "accelerate",
                "imageio", "imageio-ffmpeg", "sentencepiece"],
               check=False)

try:
    from diffusers import LTXImageToVideoPipeline as PipeCls
    PIPE_NAME = "LTXImageToVideoPipeline"
except ImportError:
    from diffusers import LTXConditionPipeline as PipeCls
    PIPE_NAME = "LTXConditionPipeline"
log("pipeline:", PIPE_NAME)

# Усилен против исчезновения персонажа: LTX без таких запретов склонен
# «растворять» героя и придумывать новые объекты посреди клипа.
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
    \"\"\"Ресайз с сохранением пропорций + центральный кроп до (tw, th).

    Без этого img.resize((tw, th)) растягивает картинку: 9:16 (0.5625)
    и 480:832 (0.5769) не совпадают — горизонтальная растяжка на ~2.5%.
    \"\"\"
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
    \"\"\"Между каждой парой соседних кадров генерируем средний: 30 -> 60 fps.\"\"\"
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
log("загружаю модель", PAYLOAD["model"], "...")
pipe = PipeCls.from_pretrained(PAYLOAD["model"], torch_dtype=torch.float16)

# Пытаемся держать модель целиком на GPU (быстрее). Если не помещается
# (T4 = 14.5 ГиБ, полный пайплайн в fp16 бывает ~15 ГиБ) — падаем обратно
# на enable_model_cpu_offload: компоненты держатся в RAM и переезжают на
# GPU только на время шага. Медленнее, но гарантированно работает.
try:
    pipe.to("cuda")
    log(f"модель полностью на GPU за {time.time() - t0:.0f} c")
except Exception as e:
    if "out of memory" in str(e).lower() or "cuda" in str(e).lower():
        log(f"CUDA OOM при переносе на GPU ({type(e).__name__}) — "
            f"перезагружаю с model_cpu_offload")
        del pipe
        torch.cuda.empty_cache()
        pipe = PipeCls.from_pretrained(PAYLOAD["model"], torch_dtype=torch.float16)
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
        # decode_timestep/noise — штатная рекомендация LTX против «шумных»
        # переходов и деградации ближе к концу клипа. В старых diffusers
        # аргумента нет — падаем на вызов без него.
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
    os.environ.setdefault("KAGGLE_USERNAME", user)
    os.environ.setdefault("KAGGLE_KEY", key)
    api = KaggleApi()
    api.authenticate()
    return api, user


def _push_kernel(api, user, slug, code):
    with tempfile.TemporaryDirectory() as kd:
        meta = {
            "id": f"{user}/{slug}",
            "licenses": [{"name": "apache-2.0"}],
            "language": "python",
            "enable_gpu": True,
            "enable_internet": True,
            "is_private": True,
            "code_file": "runner.py",
            "kernel_type": "script",
            "competition_sources": [],
            "dataset_sources": [],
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
                if "409" in msg or "conflict" in msg.lower():
                    print(f"Kaggle: 409 (предыдущая версия ещё работает), "
                          f"жду 60 с ({attempt + 1}/3)")
                    time.sleep(60)
                    continue
                raise
        raise RuntimeError("не удалось запушить ядро: предыдущие версии не освободились")


def _extract_status(st):
    """Достаёт строку статуса из любого формата ответа kernels_status().

    Разные версии пакета kaggle возвращают: dict с полем 'status',
    объект с атрибутом .status, или enum. Все варианты сводим к строке
    в нижнем регистре — раньше код вызывал .lower() прямо на объекте
    KernelWorkerStatus и падал с AttributeError, вылетая из цикла
    ожидания (ядро при этом продолжало работать впустую).
    """
    if st is None:
        return ""
    if isinstance(st, dict):
        st = st.get("status")
    else:
        st = getattr(st, "status", st)
    if st is None:
        return ""
    if hasattr(st, "value"):          # enum → его строковое значение
        st = st.value
    return str(st).strip().lower()


def _dump_kernel_log(api, user, slug, tail_chars=3000):
    """FIX: при статусе error вытягиваем хвост лога ядра для диагностики.

    kernels_output кладёт в dst все файлы из /kaggle/working, включая
    runner.log (Kaggle обычно отдаёт stdout как runner.log). Если файла
    нет или API упал — просто печатаем, что не удалось. Это диагностика,
    не влияет на основной поток (мы всё равно уходим в RuntimeError).
    """
    try:
        with tempfile.TemporaryDirectory() as td:
            api.kernels_output(user, slug, path=td)
            for name in ("runner.log", "log.txt", "output.log"):
                p = os.path.join(td, name)
                if os.path.exists(p):
                    with open(p, encoding="utf-8", errors="ignore") as f:
                        tail = f.read()[-tail_chars:]
                    print(f"Kaggle: хвост лога ядра ({name}, последние "
                          f"{tail_chars} симв.):\n{tail}")
                    return
            print(f"Kaggle: лог ядра не найден среди output (файлы: "
                  f"{os.listdir(td)[:20]})")
    except Exception as e:
        print(f"Kaggle: лог ядра вытянуть не удалось "
              f"({type(e).__name__}: {str(e)[:120]})")


def _wait_kernel(api, user, slug, deadline_min):
    """Пулинг статуса ядра. Возвращает 'complete' / 'error' / 'timeout'.

    Разные версии kaggle: kernels_status('user/slug') или
    kernels_status(user, slug) — пробуем оба формата.
    409 при статус-запросе — сервер занят предыдущей версией ядра,
    ждём дальше. Любая ошибка статуса не прерывает ожидание: ядро
    может нормально дойти до complete, даже если API флапает.

    Статусы 'cancel_acknowledged'/'cancel_requested' ловим подстрокой
    'cancel' — после .lower() там подчёркивания, которых нет в точном
    сравнении.
    """
    t0 = time.time()
    budget = deadline_min * 60
    last_status = ""
    while time.time() - t0 < budget:
        try:
            try:
                st = api.kernels_status(f"{user}/{slug}")   # новые версии kaggle
            except TypeError:
                st = api.kernels_status(user, slug)          # старые версии kaggle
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
        if "complete" in status:
            return "complete"
        if "error" in status or "cancel" in status:
            # FIX: на ошибке вытягиваем лог ядра — иначе в run.log
            # остаётся только «ядро завершилось со статусом error».
            _dump_kernel_log(api, user, slug)
            return "error"
        time.sleep(20)
    return "timeout"


def _pull_output(api, user, slug, dst):
    os.makedirs(dst, exist_ok=True)
    api.kernels_output(user, slug, path=dst)


# ---------- Публичный API ----------

def animate_scenes_batch(items, out_dir):
    """Батч-оживление: ОДИН запуск ядра обрабатывает все кадры.

    items — список кортежей (image_path, prompt).
    Возвращает список путей к mp4 (или None для неоживлённых сцен).

    Тайминги при 6 кадрах и steps=24: модель ~4 мин + генерация ~3 мин/кадр
    + RIFE ~1 мин/кадр ≈ 25–30 мин на всё. Против ~17 мин на каждый
    отдельный запуск ядра (6 × 17 = 102 мин) — выигрыш ~3–4x.
    """
    if not items:
        return []
    api, user = _api()
    slug = (os.getenv("KAGGLE_KERNEL_SLUG") or "shorts-i2v-runner").strip()

    payload = _build_payload(items)
    code = _kernel_code(payload)
    if len(code) > CODE_HARD_LIMIT:
        print(f"Kaggle: исходник ядра {len(code) // 1024} КБ > "
              f"{CODE_HARD_LIMIT // 1024} КБ — сжимаю кадры до минимума (q60/560)")
        payload = _force_payload(items)
        code = _kernel_code(payload)
        if len(code) > CODE_HARD_LIMIT:
            raise RuntimeError(
                f"исходник ядра {len(code) // 1024} КБ всё ещё больше лимита "
                f"{CODE_HARD_LIMIT // 1024} КБ — слишком много или больших кадров в батче")
    _push_kernel(api, user, slug, code)

    deadline_min = _env_int("KAGGLE_MAX_WAIT_MIN", 45)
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
    """Оживление одной сцены — обёртка над батчем (совместимость со старым кодом).

    Вызывающий код в gs_clips.py продолжает вызывать animate_kaggle без правок.
    Для оживления ВСЕХ сцен одним ядром используйте animate_scenes_batch.
    """
    out_dir = os.path.dirname(out) or "."
    res = animate_scenes_batch([(image_path, prompt)], out_dir)
    if res and res[0]:
        if os.path.abspath(res[0]) != os.path.abspath(out):
            shutil.copy(res[0], out)
        return out
    return None
