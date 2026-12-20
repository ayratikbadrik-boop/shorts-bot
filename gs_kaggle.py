# -*- coding: utf-8 -*-
# Часть проекта generate_short (разбивка из одного файла)
#
# gs_kaggle.py — оживление кадров через Kaggle GPU.
#
# ДВИЖОК: Wan2GP v21.21 (deepbeepmeep/WanGP) + LTX 2.3 22B distilled INT8.
# Через headless Python API (init + run_manifest) — ОДНА загрузка модели
# на все сцены. Проверено на Kaggle T4 x2: 6 сцен ≈ 30 мин + загрузка.
#
# FIX (2026-12-14, v8):
#   * Новый pre-flight _wait_slug_cleared: перед push ждём, пока слот
#     slug освободится от ЛЮБОГО не-финального статуса. Раньше
#     cancel_acknowledged в проверке не участвовал — push летел в
#     залипший слот, Kaggle видел «дубль» и отменял новое ядро.
#   * _wait_kernel: cancel_acknowledged / cancel_requested — транзиентные
#     состояния (отмена в процессе), НЕ терминальные. Ждём до 10 мин,
#     дольше — считаем слот poisoned и выходим как "cancelled" (retry).
#   * animate_scenes_batch: retry-цикл после отмены (по умолчанию 2
#     попытки, пауза 300 с), env: KAGGLE_RETRY_ATTEMPTS,
#     KAGGLE_RETRY_DELAY_SEC, KAGGLE_PREFLIGHT_WAIT_SEC.
#   * Статус ядра вынесен в _get_status — общий для pre-flight и пулинга.
#   * timeout-minutes в workflow поднять до 140 (worst case:
#     2×(preflight 5 мин + ядро 40-50 мин) + пауза 5 мин + остальные этапы).
#
# FIX (2026-12-14, v6):
#   * steps читаются из KAGGLE_I2V_STEPS (имя, которое реально задаёт
#     workflow), затем из WAN2GP_STEPS (legacy/override), иначе дефолт 8
#     для distilled. Если steps > 2×дефолта — warning в лог: для
#     ltx2_22B_distilled длинный трек обычно не нужен и стоит ~пропорцио-
#     нально больше времени на инференс.
#   * Сообщения об ошибке push больше не хардкодят «1 МБ» — печатают
#     реальный лимит из CODE_HARD_LIMIT.
#
# FIX (2026-12-14, v5):
#   * Кернел: маппинг клипов по seed из имени файла, а не по позиции в
#     generated_files. Раньше при упавшей сцене все следующие клипы
#     сдвигались (сцена N+1 попадала в clipN.mp4). Позиционный fallback
#     остаётся, но только если ни одно имя не содержит seed — с явным
#     warning в лог кернела.
#   * Родитель: fallback-поиск по seed берёт seed из payload, а не 42.
#   * Кернел: init() и run_manifest() в общем try, batch_result.json
#     пишется в finally — при падении init причина видна родителю.
#   * _dump_kernel_log: рекурсивный поиск *.log (**/*.log).
#   * Slug санитизируется (иначе kernels_push падает с 400).
#   * _force_payload использует уже переведённые промты (без повторного
#     вызова Yandex API).
#   * Пустой prompt явно → _DEFAULT_ANIM_PROMPT до проверки кэша.
#
# FIX (2026-12-13, v4): свежие сборки WanGP вызывают sys.stdout.reconfigure(),
# а в скриптовых ядрах Kaggle stdout — OutStream из jupyter_client, у которого
# такого метода нет. В runner добавлен no-op-патч стримов ДО импорта WanGP.
#
# FIX (2026-12-13, v3): в kaggle 1.8.4 file_pattern трактуется как REGEX,
# а не glob — '*.mp4' падает с ValueError «nothing to repeat». Паттерны
# теперь валидные regex ('.*\.mp4$'), а при ЛЮБОЙ ошибке шаблонного pull
# делаем полный pull без file_pattern — он скачивает всё, что есть в
# output (включая .mp4 и batch_result.json).
#
# FIX (2026-12-13, v2): _pull_output качает с file_pattern и force=True.
# kaggle 1.8.4 без явного file_pattern молча пропускает бинарники.
#
# FIX (2026-12-13, v1): kernels_output кладёт клипы в подпапку (output/
# или <slug>/), а не в корень od. Ищем рекурсивно через glob **/*.mp4
# с индексацией по имени clip{i}.mp4 + fallback по seed{42+i}.

import base64, glob, io, json, os, re, shutil, sys, tempfile, time
from PIL import Image

from gs_redact import redact

# ---------- Конфиг ядра ----------

WAN_MODEL_TYPE = "ltx2_22B_distilled"
WAN_NUM_FRAMES = 241                # 10 сек @ 24 fps
WAN_STEPS = 8                       # distilled, 8 шагов достаточно
WAN_RESOLUTION = "480x832"
WAN_FPS = 24
WAN_SEED = 42

CODE_HARD_LIMIT = 950_000

_FRAME_QUALITY_TIERS = [(85, 480, 832), (75, 448, 768),
                        (65, 416, 720), (55, 384, 672)]

_FORCE_QUALITY, _FORCE_W, _FORCE_H = 50, 352, 608

_MOTION_SUFFIX = (", the scene stays consistent, the character remains in "
                  "the frame, subtle natural movement, smooth slow camera "
                  "motion, no new objects appear")

_DEFAULT_ANIM_PROMPT = ("gentle cartoon animation, subtle character movement, "
                        "smooth motion, cinematic, high quality")

_CYRILLIC_RE = re.compile(r"[А-Яа-яЁё]")

_SLUG_OK_RE = re.compile(r"[^a-z0-9-]+")


class KaggleSkipped(Exception):
    """Kaggle-секреты не заданы или пакет не установлен — оживление пропускается."""


def _env_int(name, default):
    from gs_env import env_int
    return env_int(
        name, default,
        on_invalid=lambda raw: print(f"{name}={raw!r} не число — использую {default}"),
    )


def _sanitize_slug(raw):
    s = _SLUG_OK_RE.sub("-", (raw or "").lower()).strip("-")
    return s or "shorts-i2v-runner"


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

def _frame_b64(path, target_w, target_h, quality):
    """cover_crop до (target_w, target_h) + JPEG + base64."""
    with Image.open(path) as im:
        img = im.convert("RGB")
        scale = max(target_w / img.width, target_h / img.height)
        nw = max(target_w, int(round(img.width * scale)))
        nh = max(target_h, int(round(img.height * scale)))
        if (nw, nh) != img.size:
            img = img.resize((nw, nh), Image.LANCZOS)
        left = (nw - target_w) // 2
        top = (nh - target_h) // 2
        img = img.crop((left, top, left + target_w, top + target_h))
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=quality)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _payload_base():
    # steps: приоритет у KAGGLE_I2V_STEPS (его задаёт workflow), затем
    # WAN2GP_STEPS (legacy/override из окружения), иначе дефолт 8 для
    # distilled. Если KAGGLE_I2V_STEPS задан и заметно больше дефолта —
    # шумим в лог: для ltx2_22B_distilled длинный трек обычно не нужен
    # и стоит ~пропорционально больше времени на инференс.
    _DISTILLED_STEPS_DEFAULT = WAN_STEPS  # 8
    steps = _env_int("KAGGLE_I2V_STEPS",
                     _env_int("WAN2GP_STEPS", _DISTILLED_STEPS_DEFAULT))
    if steps > _DISTILLED_STEPS_DEFAULT * 2:
        print(f"Kaggle: steps={steps} для distilled-модели — это "
              f"~{steps / _DISTILLED_STEPS_DEFAULT:.1f}x времени на инференс; "
              f"если это не осознанный эксперимент, верните 8 "
              f"(WAN_STEPS) или снимите KAGGLE_I2V_STEPS из workflow")
    return {
        "model_type": WAN_MODEL_TYPE,
        "num_frames": _env_int("WAN2GP_NUM_FRAMES", WAN_NUM_FRAMES),
        "steps": steps,
        "resolution": WAN_RESOLUTION,
        "fps_out": WAN_FPS,
        "seed": _env_int("WAN2GP_SEED", WAN_SEED),
    }


def _translate_all(items):
    cache = {}
    translated = []
    for _, prompt in items:
        p = (prompt or "").strip()[:500] or _DEFAULT_ANIM_PROMPT
        if p not in cache:
            cache[p] = _translate_en(p)[:460] + _MOTION_SUFFIX
        translated.append(cache[p])
    return translated


def _build_payload(items):
    """Каскад: кодируем code целиком на каждом tier, сравниваем с лимитом.

    Возвращает (payload, code, translated) — переведённые промты нужны
    вызывающему, чтобы _force_payload не гонял их через API ещё раз.
    """
    translated = _translate_all(items)
    base = _payload_base()
    payload = None
    code = None
    for q, w, h in _FRAME_QUALITY_TIERS:
        frames = [{"img_b64": _frame_b64(p, w, h, q), "prompt": tp}
                  for (p, _), tp in zip(items, translated)]
        payload = dict(base, images=[f["img_b64"] for f in frames],
                       prompts=[f["prompt"] for f in frames])
        code = _kernel_code(payload)
        size = len(code)
        if size <= CODE_HARD_LIMIT:
            print(f"Kaggle: код ядра {size // 1024} КБ (JPEG q{q}, {w}x{h})")
            return payload, code, translated
        print(f"Kaggle: код ядра {size // 1024} КБ > {CODE_HARD_LIMIT // 1024} КБ — жму сильнее")
    print("Kaggle: минимальный tier не влез — беру последний как есть")
    return payload, code, translated


def _force_payload(items, translated):
    images = [_frame_b64(p, _FORCE_W, _FORCE_H, _FORCE_QUALITY)
              for (p, _) in items]
    return dict(_payload_base(), images=images, prompts=translated)


# ---------- Код ядра (runner.py для Wan2GP) ----------

_KERNEL_TEMPLATE = """# -*- coding: utf-8 -*-
# Автогенерируемый runner: батч-оживление через Wan2GP Python API.
import base64, glob, io, json, os, re, shutil, subprocess, sys, time

PAYLOAD = json.loads(base64.b64decode(r'''__PAYLOAD__''').decode("utf-8"))

def log(*a):
    print(*a, flush=True)

# FIX (2026-12-13, v4): свежие сборки WanGP вызывают sys.stdout.reconfigure(),
# а в скриптовых ядрах Kaggle stdout — OutStream из jupyter_client,
# у которого метода reconfigure нет. Подкладываем заглушку ДО импорта WanGP.
def _patch_stream(stream):
    if not hasattr(stream, "reconfigure"):
        def _noop(**kwargs):
            return None
        try:
            stream.reconfigure = _noop
        except AttributeError:
            pass  # read-only объект — редкость, но на всякий случай
    return stream

sys.stdout = _patch_stream(sys.stdout)
sys.stderr = _patch_stream(sys.stderr)

WAN_DIR = "/kaggle/working/WanGP"
OUT_DIR = "/kaggle/working/outputs"
TMP_DIR = "/kaggle/temp"
# Зафиксированный commit WanGP (main на 2026-12-15). Обновлять осознанно:
# сначала проверить прогон на этом SHA, потом менять константу.
_WAN_GP_REPO = "https://github.com/deepbeepmeep/WanGP.git"
_WAN_GP_COMMIT = "8be5af0560d7b72d4fb7e4677f5629ef0ed5666d"

if not os.path.isdir(WAN_DIR):
    log(f"Клонирую WanGP @ {_WAN_GP_COMMIT[:12]}...")
    for cmd, timeout in (
        (["git", "init", WAN_DIR], 60),
        (["git", "-C", WAN_DIR, "remote", "add", "origin", _WAN_GP_REPO], 60),
        (["git", "-C", WAN_DIR, "fetch", "--depth", "1", "origin",
          _WAN_GP_COMMIT], 600),
        (["git", "-C", WAN_DIR, "checkout", "--detach", "--quiet",
          _WAN_GP_COMMIT], 120),
    ):
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if r.returncode != 0:
            log(f"WanGP setup failed: {' '.join(cmd[:4])}: {r.stderr[-500:]}")
            sys.exit(1)
    log("WanGP склонирован на закреплённый commit")
else:
    log("WanGP уже склонирован")

log("Устанавливаю зависимости...")
r = subprocess.run(
    [sys.executable, "-m", "pip", "install", "-q", "-r",
     os.path.join(WAN_DIR, "requirements.txt")],
    capture_output=True, text=True, timeout=1800,
)
if r.returncode != 0:
    log(f"pip install failed: {r.stderr[-1000:]}")
    sys.exit(1)
log("Зависимости установлены")

wan_ckpts = os.path.join(WAN_DIR, "ckpts")
tmp_ckpts = os.path.join(TMP_DIR, "wan_ckpts")
os.makedirs(tmp_ckpts, exist_ok=True)
if os.path.islink(wan_ckpts):
    os.unlink(wan_ckpts)
elif os.path.isdir(wan_ckpts):
    shutil.rmtree(wan_ckpts, ignore_errors=True)
os.symlink(tmp_ckpts, wan_ckpts)
log(f"ckpts -> {tmp_ckpts}")

for i, b64 in enumerate(PAYLOAD["images"]):
    img_path = f"{TMP_DIR}/wan_img{i}.jpg"
    with open(img_path, "wb") as f:
        f.write(base64.b64decode(b64))
    log(f"img{i}: {os.path.getsize(img_path)} байт")

num_frames = PAYLOAD.get("num_frames", 241)
model_type = PAYLOAD.get("model_type", "ltx2_22B_distilled")
steps = PAYLOAD.get("steps", 8)
resolution = PAYLOAD.get("resolution", "480x832")
seed_base = PAYLOAD.get("seed", 42)
fps_out = PAYLOAD.get("fps_out", 24)

settings_list = []
for i, prompt in enumerate(PAYLOAD["prompts"]):
    settings_list.append({
        "model_type": model_type,
        "prompt": prompt,
        "resolution": resolution,
        "num_inference_steps": steps,
        "video_length": num_frames,
        "image_mode": 0,
        "image_start": f"{TMP_DIR}/wan_img{i}.jpg",
        "video_prompt_type": "S",
        "seed": seed_base + i,
    })
n_tasks = len(settings_list)
log(f"Задач: {n_tasks}, steps={steps}")

os.chdir(WAN_DIR)
sys.path.insert(0, WAN_DIR)
os.makedirs(OUT_DIR, exist_ok=True)

from shared.api import init

results_arr = []
try:
    t0 = time.time()
    session = init(
        root=WAN_DIR,
        output_dir=OUT_DIR,
        cli_args=["--attention", "sdpa", "--profile", "4"],
        console_output=True,
    )
    log(f"Сессия инициализирована за {time.time()-t0:.0f} c")

    t1 = time.time()
    result = session.run_manifest(settings_list)
    log(f"Батч завершён за {time.time()-t1:.0f} c")
    gen_files = list(result.generated_files or [])
    errs = list(result.errors or [])
    log(f"success={result.success} files={len(gen_files)} errors={len(errs)}")

    # FIX (v5): маппинг клипов по seed из имени файла, а не по позиции.
    # Если WanGP положил файлы без seed в имени — падаем на позиционный
    # маппинг и шумим в лог.
    seed_map = {}
    for src in gen_files:
        if not src:
            continue
        m = re.search(r"seed(\\d+)", os.path.basename(src))
        if m:
            seed_map[int(m.group(1))] = src
    n_nonempty = sum(1 for s in gen_files if s)
    expected_seeds = set(range(seed_base, seed_base + n_tasks))
    seed_ok = (
        n_nonempty > 0
        and len(seed_map) == n_nonempty
        and all(s in expected_seeds for s in seed_map)
    )
    if not seed_ok:
        log(f"[warn] seed-mapping недоступен (files={n_nonempty}, "
            f"seeds={len(seed_map)}, tasks={n_tasks}) — беру позиционный "
            f"маппинг; при частичных ошибках возможен сдвиг клипов")

    for i in range(n_tasks):
        if seed_ok:
            src = seed_map.get(seed_base + i)
        else:
            src = gen_files[i] if i < len(gen_files) else None
        if not src or not os.path.exists(src):
            results_arr.append({"i": i, "ok": False,
                                "err": f"file missing: {src}"})
            continue
        dst = f"/kaggle/working/clip{i}.mp4"
        shutil.copy(src, dst)
        results_arr.append({
            "i": i, "ok": True,
            "fps": fps_out, "size": os.path.getsize(dst),
            "src": os.path.basename(src),
        })
        log(f"clip{i}.mp4: {os.path.getsize(dst)//1024} КБ "
            f"(src={os.path.basename(src)})")

    for j, err in enumerate(errs):
        results_arr.append({"i": -1, "ok": False,
                            "err": f"error[{j}]: {str(err)[:300]}"})
except Exception as e:
    log(f"Ошибка batch: {type(e).__name__}: {e}")
    results_arr.append({"i": -1, "ok": False,
                        "err": f"{type(e).__name__}: {str(e)[:300]}"})
finally:
    try:
        with open("/kaggle/working/batch_result.json", "w") as f:
            json.dump({
                "results": results_arr,
                "fps_out": fps_out,
                "num_frames": num_frames,
                "model_type": model_type,
            }, f, ensure_ascii=False, indent=1)
    except Exception as e:
        log(f"batch_result.json не записался: {type(e).__name__}: {e}")
    ok_n = sum(1 for r in results_arr if r.get("ok"))
    log(f"Готово: {ok_n} из {n_tasks}")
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
    os.environ["KAGGLE_USERNAME"] = user
    os.environ["KAGGLE_KEY"] = key
    api = KaggleApi()
    api.authenticate()
    return api, user


def _push_kernel(api, user, slug, code):
    with tempfile.TemporaryDirectory() as kd:
        meta = {
            "id": f"{user}/{slug}",
            "title": slug,
            "licenses": [{"name": "apache-2.0"}],
            "language": "python",
            "enable_gpu": True,
            "accelerator": "nvidiaTeslaT4",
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
                low = msg.lower()
                if "400" in msg and ("megabyte" in low or "size" in low
                                     or "too large" in low or "payload" in low):
                    raise RuntimeError(
                        f"Kaggle отклонил ядро по размеру кода "
                        f"({len(code) // 1024} КБ > лимита "
                        f"{CODE_HARD_LIMIT // 1024} КБ). "
                        f"Уменьшите батч кадров или агрессивнее сжимайте их."
                    ) from e
                if "401" in msg or "403" in msg or "unauthor" in low or "forbidden" in low:
                    raise RuntimeError(
                        f"Kaggle отклонил ключи (401/403). Проверьте "
                        f"KAGGLE_USERNAME/KAGGLE_KEY, срок жизни API-токена "
                        f"и что он не отозван в настройках аккаунта."
                    ) from e
                raise
        raise RuntimeError("не удалось запушить ядро: предыдущие версии не освободились")


def _extract_status(st):
    """Достаёт строковое имя статуса ядра (IntEnum → .name)."""
    if st is None:
        return ""
    if isinstance(st, dict):
        st = st.get("status")
    else:
        st = getattr(st, "status", st)
    if st is None:
        return ""
    name = getattr(st, "name", None)
    if name:
        return str(name).strip().lower()
    val = getattr(st, "value", None)
    if val is not None:
        return str(val).strip().lower()
    return str(st).strip().lower()


def _get_status(api, user, slug):
    """Нормализованный статус ядра: строка или 'unknown' при ошибке.

    FIX (v8): вынесен из _wait_kernel — нужен и pre-flight-проверке
    слота, и пулингу. Ошибки API (включая 409) дают 'unknown'.
    """
    try:
        try:
            st = api.kernels_status(f"{user}/{slug}")
        except TypeError:
            st = api.kernels_status(user, slug)
        return _extract_status(st)
    except Exception:
        return "unknown"


def _wait_slug_cleared(api, user, slug, max_wait_sec=300):
    """FIX (v8): ждёт, пока предыдущее ядро с тем же slug выйдет из
    любого НЕ-финального состояния.

    Раньше pre-flight не существовал: push летел в слот с зависшим
    cancel_acknowledged, Kaggle видел «дубль» и отменял новое ядро.

    FIX (v8): таймаут 300 с — Kaggle обрабатывает отмену running-ядра
    3-10 мин, 180 с мало.
    """
    if max_wait_sec <= 0:
        return True
    busy_states = {
        "queued", "running", "cancelling", "queued_auto",
        "cancel_acknowledged", "cancel_requested",
    }
    t0 = time.time()
    last_logged = ""
    while time.time() - t0 < max_wait_sec:
        status = _get_status(api, user, slug)
        if not status or status == "unknown":
            return True
        if status not in busy_states:
            return True
        if status != last_logged:
            print(f"Kaggle: pre-flight — ядро {user}/{slug} "
                  f"в статусе {status!r}, жду освобождения слота "
                  f"(до {max_wait_sec} с)")
            last_logged = status
        time.sleep(15)
    print(f"Kaggle: pre-flight — слот {user}/{slug} не освободился "
          f"за {max_wait_sec} с, пробую push всё равно")
    return False


def _dump_kernel_log(api, user, slug, tail_chars=3000):
    """Тянет ЛЮБОЙ *.log + batch_result.json из output ядра."""
    try:
        with tempfile.TemporaryDirectory() as td:
            api.kernels_output(f"{user}/{slug}", path=td)
            all_files = glob.glob(os.path.join(td, "**", "*"), recursive=True)
            all_files = [p for p in all_files if os.path.isfile(p)]
            rel_files = [os.path.relpath(p, td) for p in all_files]
            print(f"Kaggle: файлы в output ядра ({len(all_files)}): {rel_files[:30]}")

            # FIX (v5): ищем лог рекурсивно — kernels_output может положить
            # его в подпапку (output/ или <slug>/).
            log_candidates = [p for p in all_files if p.endswith(".log")]
            if log_candidates:
                log_path = max(log_candidates, key=lambda p: os.path.getsize(p))
                with open(log_path, encoding="utf-8", errors="ignore") as f:
                    content = f.read()
                tail = content[-tail_chars:]
                print(f"Kaggle: хвост лога ядра ({os.path.basename(log_path)}, "
                      f"последние {tail_chars} симв.):\n{tail}")
            else:
                print(f"Kaggle: лог ядра не найден среди output "
                      f"(файлы: {rel_files[:20]})")

            br_candidates = [p for p in all_files
                             if os.path.basename(p) == "batch_result.json"]
            if br_candidates:
                try:
                    with open(br_candidates[0], encoding="utf-8") as f:
                        data = json.load(f)
                    fails = [r for r in data.get("results", []) if not r.get("ok")]
                    if fails:
                        print("Kaggle: ошибки клипов из batch_result.json:")
                        for r in fails:
                            print(f"  i={r.get('i')}: {redact(r.get('err'))}")
                except Exception as e:
                    print(f"Kaggle: batch_result.json не прочитался ({redact(e)})")
    except Exception as e:
        print(f"Kaggle: лог ядра вытянуть не удалось "
              f"({type(e).__name__}: {str(e)[:120]})")


def _wait_kernel(api, user, slug, deadline_min):
    """Пулинг статуса ядра.

    FIX (v8): cancel_acknowledged / cancel_requested — транзиентные
    (отмена ещё в процессе), НЕ терминальные. Раньше «cancel» в подстроке
    трактовался как финальный error, из-за чего retry впустую крутился:
    первый push → мгновенный «cancelled» → пауза → второй push → снова
    «cancelled», потому что серверная отмена не протухла.

    Возвращает:
      "complete"  — отработало;
      "error"     — упало во время выполнения (есть лог);
      "cancelled" — финально отменено или слот poisoned > 10 мин;
      "timeout"   — окно deadline_min исчерпано.
    """
    t0 = time.time()
    budget = max(60, deadline_min * 60)
    last_status = ""
    cancel_started_at = None
    while time.time() - t0 < budget:
        status = _get_status(api, user, slug)
        if status == "unknown":
            time.sleep(30)
            continue
        if status and status != last_status:
            print(f"Kaggle: статус ядра — {status}")
            last_status = status
        if status == "cancelled":
            return "cancelled"
        if "cancel_acknowledged" in status or "cancel_requested" in status:
            if cancel_started_at is None:
                cancel_started_at = time.time()
            elif time.time() - cancel_started_at > 600:
                print(f"Kaggle: висим в {status!r} > 10 мин — считаем слот poisoned")
                return "cancelled"
            time.sleep(20)
            continue
        if "error" in status:
            _dump_kernel_log(api, user, slug)
            return "error"
        if "complete" in status:
            return "complete"
        time.sleep(20)
    return "timeout"


def _pull_output(api, user, slug, dst):
    """Скачивает output ядра.

    FIX (2026-12-13, v3): в kaggle 1.8.4 file_pattern трактуется как
    REGEX, а не glob — '*.mp4' падает с ValueError «nothing to repeat».
    Паттерны теперь валидные regex ('.*\\.mp4$'), а при ЛЮБОЙ ошибке
    шаблонного pull делаем полный pull без file_pattern — он скачивает
    всё, что есть в output (включая .mp4 и batch_result.json).

    История: в kaggle 1.8.4 без file_pattern молча пропускаются
    бинарники (v2), а kernels_output кладёт файлы в подпапку, а не в
    корень (v1) — поэтому дальше по коду поиск mp4 рекурсивный.
    """
    os.makedirs(dst, exist_ok=True)

    def _full_pull():
        try:
            api.kernels_output(f"{user}/{slug}", path=dst, force=True)
            return True
        except TypeError:
            try:
                api.kernels_output(f"{user}/{slug}", path=dst)
                return True
            except Exception as e:
                print(f"Kaggle: pull (fallback) не удался "
                      f"({type(e).__name__}: {str(e)[:120]})")
                return False
        except Exception as e:
            print(f"Kaggle: полный pull не удался "
                  f"({type(e).__name__}: {str(e)[:120]})")
            return False

    for pattern in (r".*\.mp4$", r"batch_result\.json", r".*\.log$"):
        try:
            api.kernels_output(f"{user}/{slug}", path=dst,
                               file_pattern=pattern, force=True)
        except TypeError:
            _full_pull()
            return
        except Exception as e:
            print(f"Kaggle: pull {pattern!r} не удался "
                  f"({type(e).__name__}: {str(e)[:120]}) — полный pull")
            _full_pull()
            return
    _full_pull()  # страховка: докачиваем всё, что шаблоны могли пропустить


# ---------- Публичный API ----------

# Минимальный остаток до абсолютного дедлайна пайплайна (с), с которым
# ещё имеет смысл запускать Kaggle-ядро (оно стартует и считается минутами).
_KAGGLE_PIPELINE_MIN_LEFT = 60.0


def animate_scenes_batch(items, out_dir, *, deadline_ts=None):
    """Оживление через Kaggle-ядро.

    deadline_ts (опционально, epoch-секунды) — абсолютный дедлайн пайплайна:
    при истёкшем/малом остатке ядро не запускается (KaggleSkipped), окно
    ожидания и preflight-пауза ограничиваются остатком, повтор после отмены
    не планируется, если пауза + запуск не укладываются в дедлайн.
    """
    if not items:
        return []

    def _kaggle_left():
        if deadline_ts is None:
            return None
        return deadline_ts - time.time()

    def _kaggle_deadline_hit():
        left = _kaggle_left()
        return left is not None and left <= _KAGGLE_PIPELINE_MIN_LEFT

    if _kaggle_deadline_hit():
        raise KaggleSkipped(
            "дедлайн пайплайна истёк — Kaggle-оживление не запускаю")

    api, user = _api()
    # FIX (v5): санитизируем slug — kernels_push падает с 400 на невалидных
    # символах в id ядра.
    slug = _sanitize_slug(os.getenv("KAGGLE_KERNEL_SLUG") or "shorts-i2v-runner")

    payload, code, translated = _build_payload(items)
    if len(code) > CODE_HARD_LIMIT:
        print(f"Kaggle: исходник ядра {len(code) // 1024} КБ > "
              f"{CODE_HARD_LIMIT // 1024} КБ — сжимаю картинки до минимума "
              f"(q{_FORCE_QUALITY}/{_FORCE_W}x{_FORCE_H})")
        payload = _force_payload(items, translated)
        code = _kernel_code(payload)
        if len(code) > CODE_HARD_LIMIT:
            raise RuntimeError(
                f"исходник ядра {len(code) // 1024} КБ всё ещё больше лимита "
                f"{CODE_HARD_LIMIT // 1024} КБ — слишком много картинок в батче")

    deadline_min = max(1, _env_int("KAGGLE_MAX_WAIT_MIN", 40))

    # FIX (v8): retry после отмены. Kaggle обрабатывает отмену
    # running-ядра 3-10 мин; пауза между попытками по умолчанию 300 с.
    max_attempts = max(1, _env_int("KAGGLE_RETRY_ATTEMPTS", 2))
    cancelled_delay_sec = max(120, _env_int("KAGGLE_RETRY_DELAY_SEC", 300))
    preflight_wait_sec = max(0, _env_int("KAGGLE_PREFLIGHT_WAIT_SEC", 300))
    preflight_configured = preflight_wait_sec
    deadline_stopped = False

    status = "cancelled"
    for attempt in range(1, max_attempts + 1):
        left = _kaggle_left()
        if left is not None:
            if left <= _KAGGLE_PIPELINE_MIN_LEFT:
                if attempt == 1:
                    raise KaggleSkipped(
                        "дедлайн пайплайна истёк — Kaggle-ядро не запускаю")
                deadline_stopped = True
                break
            preflight_wait_sec = min(preflight_configured, max(0, int(left)))
            deadline_min = max(1, min(deadline_min, int(left // 60) or 1))
        _wait_slug_cleared(api, user, slug, max_wait_sec=preflight_wait_sec)
        if _kaggle_deadline_hit():
            deadline_stopped = True
            break
        _push_kernel(api, user, slug, code)
        status = _wait_kernel(api, user, slug, deadline_min)

        if status != "cancelled":
            break
        if attempt < max_attempts:
            left = _kaggle_left()
            if left is not None and left <= cancelled_delay_sec + _KAGGLE_PIPELINE_MIN_LEFT:
                print("Kaggle: дедлайн пайплайна не позволяет ждать "
                      f"{cancelled_delay_sec} с — повтор не запускаю")
                deadline_stopped = True
                break
            print(f"Kaggle: ядро отменено (cancel_acknowledged/cancelled) — "
                  f"жду {cancelled_delay_sec} с и перезапускаю "
                  f"({attempt + 1}/{max_attempts}). Если и это не поможет — "
                  f"смените KAGGLE_KERNEL_SLUG в Settings → Variables")
            time.sleep(cancelled_delay_sec)

    if deadline_stopped:
        raise KaggleSkipped(
            "дедлайн пайплайна истёк во время Kaggle-батча — "
            "ожидание/повтор ядра остановлены")

    if status == "cancelled":
        raise RuntimeError(
            "Kaggle отменил ядро (cancel_acknowledged/cancelled). Слот "
            f"{user}/{slug} залип. Рекомендации по порядку:\n"
            "  1) Смените KAGGLE_KERNEL_SLUG в Settings → Variables "
            "(например, добавьте суффикс -v2) — самый быстрый фикс.\n"
            "  2) Проверьте kaggle.com/code — нет ли stuck-ядра "
            f"в {slug}.\n"
            "  3) Проверьте kaggle.com/settings → GPU hours "
            "(недельная квота).\n"
            "  4) Увеличьте KAGGLE_PREFLIGHT_WAIT_SEC / KAGGLE_RETRY_DELAY_SEC.")
    if status == "timeout":
        raise RuntimeError(
            f"Kaggle: окно {deadline_min} мин исчерпано — ядро не "
            f"завершилось. Увеличьте KAGGLE_MAX_WAIT_MIN или "
            f"уменьшите батч кадров")
    if status != "complete":
        raise RuntimeError(
            f"ядро завершилось со статусом {status} — см. лог ядра выше")

    if _kaggle_left() is not None and _kaggle_left() <= 0:
        raise RuntimeError(
            "Kaggle: дедлайн пайплайна истёк — результат готов, но "
            "скачивание output уже не начинаю")

    with tempfile.TemporaryDirectory() as od:
        _pull_output(api, user, slug, od)

        contents = os.listdir(od) if os.path.isdir(od) else []
        print(f"Kaggle: содержимое output (корень): {contents[:20]}")
        for sub in contents:
            subpath = os.path.join(od, sub)
            if os.path.isdir(subpath):
                print(f"Kaggle: содержимое {sub}/: "
                      f"{os.listdir(subpath)[:20]}")

        all_mp4 = glob.glob(os.path.join(od, "**", "*.mp4"), recursive=True)
        rel = [os.path.relpath(p, od) for p in all_mp4]
        print(f"Kaggle: найдено mp4 в output ({len(all_mp4)}): {rel[:20]}")

        by_name = {os.path.basename(p): p for p in all_mp4}

        # FIX (v5): fallback по seed берёт seed из payload, а не хардкод 42.
        seed_base = payload.get("seed", 42)

        os.makedirs(out_dir, exist_ok=True)
        out_paths = []
        for i in range(len(items)):
            src = by_name.get(f"clip{i}.mp4")
            if src is None:
                candidates = [p for p in all_mp4
                              if f"seed{seed_base + i}" in os.path.basename(p)]
                if candidates:
                    src = candidates[0]
            if src:
                dst = os.path.join(out_dir, f"scene{i}_anim.mp4")
                shutil.copy(src, dst)
                out_paths.append(dst)
                print(f"Kaggle: clip{i} → {os.path.relpath(src, od)}")
            else:
                out_paths.append(None)
                print(f"Kaggle: clip{i} НЕ найден в output")

        res = {}
        br_candidates = glob.glob(os.path.join(od, "**", "batch_result.json"),
                                  recursive=True)
        if br_candidates:
            try:
                with open(br_candidates[0], encoding="utf-8") as f:
                    res = json.load(f)
            except Exception as e:
                print(f"Kaggle: batch_result.json не прочитался ({redact(e)})")
        for r in res.get("results", []):
            if not r.get("ok"):
                print(
                    f"Kaggle: клип {r.get('i')} не удался в ядре: "
                    f"{redact(r.get('err'))}"
                )

        ok = sum(1 for p in out_paths if p)
        if ok == 0:
            print("Kaggle: ни одного клипа — тяну лог ядра для диагностики")
            _dump_kernel_log(api, user, slug)
            raise RuntimeError("Kaggle: ни одного клипа в output — ядро отработало пусто")
        print(f"Kaggle: получено клипов {ok} из {len(items)}")
        return out_paths
