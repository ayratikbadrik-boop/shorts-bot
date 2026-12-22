# -*- coding: utf-8 -*-
"""Вынесено из generate_short.py: поведение и имена сохранены."""
from __future__ import annotations


ANIM_INTERP_MIN_FPS = 24
ANIM_INTERP_MAX_FPS = 120


def _interp_target_fps(gs):
    """Целевой fps интерполяции кадров из ANIM_INTERP_FPS (0 — выключено).

    Пусто/не задано/off/0/мусор/вне диапазона 24..120 — интерполяция выключена
    (прежнее поведение). По умолчанию 0: старые ролики не меняются.
    """
    raw = (gs.gs_settings.get_raw("ANIM_INTERP_FPS") or "").strip().lower()
    if not raw or raw in ("off", "no", "false"):
        return 0
    try:
        fps = int(raw)
    except (TypeError, ValueError):
        return 0
    if ANIM_INTERP_MIN_FPS <= fps <= ANIM_INTERP_MAX_FPS:
        return fps
    return 0


def _interp_filter(target_fps):
    """Фильтр ffmpeg: motion-compensated интерполяция кадров до target_fps."""
    return (f"minterpolate=fps={target_fps}:mi_mode=mci:mc_mode=aobmc:"
            "me_mode=bidir:vsbmc=1")


def _upscale_anim(paths):
    """Перегоняет HF-клипы (480p) до 1080p: lanczos + unsharp.

    Space отдаёт клипы в 480p (480x848), а финал рендерится в 1080x1920 —
    растяжение в 2,25 раза даёт «мыло». Управление через env:
    ANIM_UPSCALE=on/off, ANIM_UPSCALE_STRENGTH (0.2..1.5, дефолт 0.7).
    Интерполяция кадров (опционально): ANIM_INTERP_FPS=0 — выключена
    (по умолчанию, прежнее поведение); 24..120 (например, 60) — добавить в
    тот же проход ffmpeg фильтр minterpolate (mci/aobmc/bidir) до апскейла;
    клипы, у которых fps уже >= целевого, не трогаются. Работает и при
    ANIM_UPSCALE=off (тогда только интерполяция, без scale/unsharp).
    Замена на месте (os.replace), любые ошибки возвращают исходный путь —
    апскейл/интерполяция не могут уронить прогон.
    """
    import shorts_bot.pipeline as gs
    upscale = gs.env_bool("ANIM_UPSCALE", True)
    target_fps = _interp_target_fps(gs)
    if not upscale and not target_fps:
        return paths
    try:
        strength = max(0.2, min(1.5, gs.gs_settings.get_float("ANIM_UPSCALE_STRENGTH", 0.7)))
    except (TypeError, ValueError):
        strength = 0.7
    try:
        import imageio_ffmpeg
        ff = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        ff = "ffmpeg"
    out = []
    for p in paths or []:
        if not p or not gs.os.path.exists(p):
            out.append(p)
            continue
        kind = "апскейл" if upscale else "интерполяция"
        try:
            r = gs.subprocess.run(
                [ff, "-i", p], capture_output=True, text=True, timeout=30)
            m = gs.re.search(r"(\d{2,5})x(\d{2,5})", r.stderr or "")
            if not m:
                out.append(p)
                continue
            w, h = int(m.group(1)), int(m.group(2))
            if upscale:
                short = min(w, h)
                f = max(1080 / short, 1.0)
                tw = max(2, int(w * f) // 2 * 2)
                th = max(2, int(h * f) // 2 * 2)
            else:
                tw, th = w, h
            need_scale = upscale and (tw, th) != (w, h)
            cur_fps = 0.0
            interp = False
            if target_fps:
                mf = gs.re.search(r"(\d+(?:\.\d+)?)\s*fps\b", r.stderr or "")
                if mf:
                    try:
                        cur_fps = float(mf.group(1))
                    except ValueError:
                        cur_fps = 0.0
                interp = not cur_fps or cur_fps < target_fps - 0.01
            if not need_scale and not interp:
                out.append(p)
                continue
            if not need_scale:
                kind = "интерполяция"
            vf = []
            if interp:
                vf.append(_interp_filter(target_fps))
            if need_scale:
                vf.append(f"scale={tw}:{th}:flags=lanczos,unsharp=5:5:{strength}:5:5:0.0")
            tmp = p + ".up.mp4"
            r2 = gs.subprocess.run(
                [ff, "-y", "-i", p, "-vf", ",".join(vf),
                 "-c:v", "libx264", "-crf", "17", "-preset", "veryfast",
                 "-pix_fmt", "yuv420p", "-c:a", "copy", "-movflags", "+faststart",
                 tmp],
                capture_output=True, text=True, timeout=300)
            if r2.returncode == 0 and gs.os.path.exists(tmp) and gs.os.path.getsize(tmp) > 1000:
                gs.os.replace(tmp, p)
                if need_scale:
                    label = f"апскейл: {w}x{h} → {tw}x{th}"
                else:
                    label = "интерполяция"
                if interp:
                    label += (f", {cur_fps:g}→{target_fps} fps" if cur_fps
                              else f", →{target_fps} fps")
                print(f"  {label} ({gs.os.path.basename(p)})")
                out.append(p)
            else:
                print(f"  {kind}: ffmpeg код {r2.returncode} — оставляю как есть")
                try:
                    if gs.os.path.exists(tmp):
                        gs.os.remove(tmp)
                except OSError:
                    pass
                out.append(p)
        except Exception as e:
            print(f"  {kind}: пропущен ({str(e)[:60]})")
            out.append(p)
    return out


_MIN_PIPELINE_LEFT = 5.0


def _kaggle_policy(use_hf):
    """Трёхзначная логика USE_KAGGLE по сырому env на момент вызова.

    Возвращает (kaggle_enabled, kaggle_fallback):
      * off/0/false/no  — Kaggle запрещён полностью (даже с секретами);
      * on/1/true/yes   — разрешён, только если есть KAGGLE_USERNAME+KEY;
      * не задано/пусто — авто: fallback допустим лишь если use_hf и секреты.
    """
    import shorts_bot.pipeline as gs
    raw = (gs.gs_settings.get_raw("USE_KAGGLE") or "").strip().lower()
    creds = bool(
        (gs.gs_settings.get_secret("KAGGLE_USERNAME") or "").strip()
        and (gs.gs_settings.get_secret("KAGGLE_KEY") or "").strip()
    )
    if raw in ("off", "0", "false", "no"):
        return False, False
    if raw in ("on", "1", "true", "yes"):
        return bool(creds), bool(creds)
    return False, bool(use_hf and creds)


def _kaggle_mode_label():
    """Подпись для баннера: on / off / auto (сырой USE_KAGGLE)."""
    import shorts_bot.pipeline as gs
    raw = (gs.gs_settings.get_raw("USE_KAGGLE") or "").strip().lower()
    if raw in ("off", "0", "false", "no"):
        return "off"
    if raw in ("on", "1", "true", "yes"):
        return "on"
    return "auto"


def _accepts_deadline(fn) -> bool:
    """Принимает ли функция keyword deadline_ts (или **kwargs)."""
    import shorts_bot.pipeline as gs
    try:
        params = gs.inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return "deadline_ts" in params or any(
        p.kind == gs.inspect.Parameter.VAR_KEYWORD for p in params.values()
    )


def _animate_batch(items, tmp, t_pipeline, *, deadline_ts=None):
    """Оживление: HF Space → (fallback) Kaggle.

    deadline_ts (абсолютный epoch-дедлайн пайплайна) опционален: без него
    поведение прежнее (elapsed HF/Kaggle прибавляется к t_pipeline, перед
    Kaggle бюджет сбрасывается). С ним HF/Kaggle не запускаются, если до
    дедлайна меньше _MIN_PIPELINE_LEFT секунд, а t_pipeline НЕ изменяется
    вовсе: дедлайн остаётся привязан к старту пайплайна, и потраченное на
    анимацию время не сдвигает лимит для следующих стадий.
    """
    import shorts_bot.pipeline as gs
    if not items:
        return None, t_pipeline

    use_hf = gs.env_bool("USE_HF_ANIM", True)
    use_kaggle_var, kaggle_fallback = gs._kaggle_policy(use_hf)

    if not use_hf and not use_kaggle_var:
        print(
            "Оживление отключено (USE_HF_ANIM=off, USE_KAGGLE=off) — "
            "все сцены останутся статичными"
        )
        return None, t_pipeline

    def _anim_left():
        if deadline_ts is None:
            return None
        return deadline_ts - gs.time.time()

    def _anim_expired(margin=gs._MIN_PIPELINE_LEFT):
        left = _anim_left()
        return left is not None and left < margin

    def _call_anim(fn, sub):
        # deadline_ts передаём только тем реализациям, что его принимают:
        # обёртки/моки с сигнатурой (items, out_dir) не ломаем.
        if deadline_ts is not None and gs._accepts_deadline(fn):
            return fn(sub, tmp, deadline_ts=deadline_ts)
        return fn(sub, tmp)

    if _anim_expired():
        print(
            "Оживление: дедлайн пайплайна истёк — HF/Kaggle не запускаю"
        )
        return None, t_pipeline

    result = [None] * len(items)

    def _run_kaggle(indices):
        nonlocal t_pipeline
        sub = [items[i] for i in indices]
        t_k = gs.time.time()
        paths = _call_anim(gs.kaggle_animate_scenes_batch, sub) or []
        paths = gs._upscale_anim(paths)
        for idx, p in zip(indices, paths, strict=False):
            if p:
                result[idx] = p
        elapsed = gs.time.time() - t_k
        # С абсолютным дедлайном t_pipeline не трогаем: elapsed не должен
        # сдвигать старт/дедлайн для последующих стадий.
        if deadline_ts is None:
            t_pipeline += elapsed
        print(
            f"Kaggle-батч занял {elapsed / 60:.1f} мин — "
            f"бюджет пайплайна компенсирован"
        )

    def _kaggle_attempt(indices):
        if not kaggle_fallback or not indices:
            return
        if _anim_expired():
            print("Kaggle: дедлайн пайплайна истёк — fallback не запускаю")
            return
        try:
            _run_kaggle(indices)
        except gs.KaggleSkipped as e:
            print(f"Kaggle: пропущен ({e})")
        except Exception as e:
            print(
                f"Kaggle-батч не удался ({type(e).__name__}: {str(e)[:120]})"
            )

    # ── Основной путь: Hugging Face ──────────────────────────
    if use_hf:
        if _anim_expired():
            print("HF: дедлайн пайплайна истёк — HF-оживление не запускаю")
        else:
            print(f"Оживление: HF Space на {len(items)} кадров")
            t_k = gs.time.time()
            try:
                anim_paths = _call_anim(gs.hf_animate_scenes_batch, items) or []
                if any(anim_paths):
                    anim_paths = gs._upscale_anim(anim_paths)
                    for i, p in enumerate(anim_paths[:len(items)]):
                        if p:
                            result[i] = p
                    elapsed = gs.time.time() - t_k
                    # С абсолютным дедлайном t_pipeline не увеличиваем:
                    # HF-время не продлевает лимит пайплайна.
                    if deadline_ts is None:
                        t_pipeline += elapsed
                    print(
                        f"HF-оживление заняло {elapsed / 60:.1f} мин — "
                        f"бюджет пайплайна компенсирован"
                    )
                    missing = [i for i in range(len(items)) if not result[i]]
                    if not missing:
                        return result, t_pipeline
                    print(
                        f"HF: оживлено {len(items) - len(missing)}/{len(items)} "
                        f"сцен — остальные пробую Kaggle (fallback)"
                    )
                    # Без абсолютного дедлайна — прежний сброс окна Kaggle.
                    # С дедлайном t_pipeline не трогаем: дедлайн остаётся
                    # привязан к старту пайплайна.
                    if deadline_ts is None:
                        t_pipeline = gs.time.time()
                    _kaggle_attempt(missing)
                    return (result if any(result) else None), t_pipeline
                print("HF не дал анимаций — пробую Kaggle (fallback)")
            except gs.HFAnimSkipped as e:
                print(f"HF: пропущен ({e}) — пробую Kaggle (fallback)")
            except Exception as e:
                print(
                    f"HF-оживление не удалось ({type(e).__name__}: {str(e)[:120]}) — "
                    f"пробую Kaggle (fallback)"
                )
            if deadline_ts is None:
                # HF не помог — прежний сброс бюджета, чтобы время
                # ожидания HF не съело окно Kaggle.
                t_pipeline = gs.time.time()
            # С абсолютным дедлайном t_pipeline не меняем: потраченное
            # HF-время не сдвигает абсолютный лимит.

    # ── Fallback: Kaggle ─────────────────────────────────────
    if kaggle_fallback:
        if _anim_expired():
            print("Kaggle: дедлайн пайплайна истёк — fallback не запускаю")
        else:
            print(
                f"Оживление: Kaggle-батч (fallback) на {len(items)} кадров — "
                f"один запуск ядра"
            )
            _kaggle_attempt(list(range(len(items))))
            if deadline_ts is None:
                return (result if any(result) else None), gs.time.time()
            return (result if any(result) else None), t_pipeline

    print(
        "Оживление: ни HF, ни Kaggle не дали анимаций — "
        "все сцены останутся статичными"
    )
    return None, t_pipeline
