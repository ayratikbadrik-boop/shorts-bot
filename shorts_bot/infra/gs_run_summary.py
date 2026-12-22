# -*- coding: utf-8 -*-
"""Вынесено из generate_short.py: поведение и имена сохранены."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from shorts_bot.pipeline import _RunState


def _utc_iso() -> str:
    import shorts_bot.pipeline as gs
    return gs.datetime.now(gs.timezone.utc).isoformat(timespec="seconds")


_PLATFORM_BY_NAME = {
    "YouTube": "youtube",
    "VK": "vk",
    "VK Clip": "vk_clip",
    "Telegram": "telegram",
}


def _report_result(st: _RunState) -> int:
    import shorts_bot.pipeline as gs
    if st.crashed or not st.published_any:
        gs.log.error("успешных публикаций нет: failures=%s", st.failures)
        title = "ПУБЛИКАЦИЙ НЕТ"
        if st.manual_publications and st.ambiguous_publications:
            title = "ПУБЛИКАЦИЙ НЕТ — НУЖНО ЗАВЕРШИТЬ И ПРОВЕРИТЬ ВРУЧНУЮ"
        elif st.manual_publications:
            title = "ПУБЛИКАЦИЙ НЕТ — НУЖНО ЗАВЕРШИТЬ ВРУЧНУЮ"
        elif st.ambiguous_publications:
            title = "ПУБЛИКАЦИЙ НЕТ — СТАТУС НЕ ПОДТВЕРЖДЁН"
        details = [
            title,
            f"Тема: {st.topic}",
            f"run_id: {st.run_id}",
            f"Ошибки: {st.failures or 'см. лог выше'}",
        ]
        if st.manual_publications:
            details.append(
                f"Завершить вручную: {', '.join(st.manual_publications)}"
            )
        if st.ambiguous_publications:
            details.append(
                f"Статус не подтверждён: {', '.join(st.ambiguous_publications)}"
            )
        gs.gs_progress.banner(details, emoji="❌")
        if not st.crashed:
            try:
                gs.notify_failure(
                    st.run_id,
                    st.current_stage,
                    f"нет успешных публикаций (failures={st.failures})",
                )
            except Exception as e:
                gs.log.exception("notify_failure упал: %s", e)
        if st.manual_publications or st.ambiguous_publications:
            try:
                gs.notify_manual(
                    st.run_id, st.topic,
                    manual=st.manual_publications or None,
                    ambiguous=st.ambiguous_publications or None,
                )
            except Exception as e:
                gs.log.exception("notify_manual упал: %s", e)
        return 1
    if st.failures:
        gs.log.warning("частичный успех: %s", st.failures)
        details = [
            "ГОТОВО, НО С ОШИБКАМИ",
            f"Тема: {st.topic}",
            f"run_id: {st.run_id}",
            f"Ошибки: {st.failures}",
        ]
        if st.manual_publications:
            details.append(
                f"Завершить вручную: {', '.join(st.manual_publications)}"
            )
        if st.ambiguous_publications:
            details.append(
                f"Статус не подтверждён: {', '.join(st.ambiguous_publications)}"
            )
        gs.gs_progress.banner(details, emoji="⚠️")
    elif st.manual_publications or st.ambiguous_publications:
        if st.ambiguous_publications:
            title = "ОПУБЛИКОВАНО, НО ЕСТЬ НЕЯСНЫЕ ПУБЛИКАЦИИ"
            emoji = "⚠️"
        else:
            title = "ОПУБЛИКОВАНО, НО НУЖНО ВРУЧНУЮ"
            emoji = "📝"
        gs.log.info(
            "опубликовано; требуется ручное завершение: manual=%s, ambiguous=%s",
            st.manual_publications, st.ambiguous_publications,
        )
        details = [
            title,
            f"Тема: {st.topic}",
            f"run_id: {st.run_id}",
        ]
        if st.manual_publications:
            details.append(
                f"Завершить вручную: {', '.join(st.manual_publications)}"
            )
        if st.ambiguous_publications:
            details.append(
                f"Статус не подтверждён: {', '.join(st.ambiguous_publications)}"
            )
        gs.gs_progress.banner(details, emoji=emoji)
    else:
        gs.log.info("всё опубликовано")
        gs.gs_progress.banner(
            ["ВСЁ ОПУБЛИКОВАНО",
             f"Тема: {st.topic}",
             f"run_id: {st.run_id}",
             "Ролик вышел во все платформы"],
            emoji="🎉",
        )
    return 0


def _video_duration_sec(clips) -> float | None:
    import shorts_bot.pipeline as gs
    try:
        durs = [float(getattr(c, "duration", 0.0) or 0.0)
                for c in (clips or [])]
        if not durs or not any(d > 0 for d in durs):
            return None
        return round(float(gs.base_timeline_seconds(durs)), 2)
    except Exception:
        return None


def _platform_summary(st: _RunState) -> list:
    import shorts_bot.pipeline as gs
    names_by_key = {v: k for k, v in gs._PLATFORM_BY_NAME.items()}
    manual = set(st.manual_publications or [])
    ambiguous = set(st.ambiguous_publications or [])
    failures = [str(f) for f in (st.failures or [])]
    entries = []
    for key, status in (st.publication_results or {}).items():
        name = names_by_key.get(key, key)
        entry = {"platform": key, "status": status, "url": None}
        err = next(
            (f[len(name) + 2:] for f in failures
             if f.startswith(name + ": ")),
            None,
        )
        if err is not None:
            entry["error"] = err
        if name in manual:
            entry["manual"] = True
        if name in ambiguous:
            entry["ambiguous"] = True
        entries.append(entry)
    seen = {e["platform"] for e in entries}
    for name in sorted(manual | ambiguous):
        key = gs._PLATFORM_BY_NAME.get(name, name.strip().lower())
        if key in seen:
            continue
        entries.append({
            "platform": key,
            "status": "manual" if name in manual else "ambiguous",
            "url": None,
            "manual": name in manual,
            "ambiguous": name in ambiguous,
        })
    return entries


def _summary_status(st: _RunState, exit_code: int) -> str:
    if st.crashed or exit_code != 0:
        return "failed"
    if st.failures or st.manual_publications or st.ambiguous_publications:
        return "partial"
    return "ok"


def _timings_summary(st: _RunState | None, raw: dict | None = None) -> dict:
    """Длительности стадий по монотонному perf_counter: {стадия: сек}."""
    timings: dict = {}
    try:
        src = raw if raw is not None else (getattr(st, "timings", None) or {})
        timings = {str(k): round(float(v), 3) for k, v in dict(src).items()}
    except Exception:
        timings = {}
    try:
        cur = getattr(st, "current_stage", "") or ""
        perf_started = getattr(st, "stage_perf_started", 0.0) or 0.0
        if raw is None and cur and perf_started:
            import time as _time
            timings[str(cur)] = round(
                max(0.0, _time.perf_counter() - perf_started), 3)
    except Exception:
        pass
    return timings


def _cache_summary() -> dict:
    """Хиты/промахи кэшей (TTS, картинки) за прогон; нули, если данных нет."""
    out: dict[str, Any] = {
        "tts": {"hits": 0, "misses": 0},
        "images": {"hits": 0, "misses": 0},
        "hits": 0,
        "misses": 0,
    }
    try:
        from shorts_bot.infra import gs_cache
        stats = gs_cache.get_cache_stats()
    except Exception:
        return out
    if not isinstance(stats, dict):
        return out
    for kind in ("tts", "images"):
        part = stats.get(kind)
        if isinstance(part, dict):
            out[kind] = {
                "hits": int(part.get("hits", 0) or 0),
                "misses": int(part.get("misses", 0) or 0),
            }
    out["hits"] = out["tts"]["hits"] + out["images"]["hits"]
    out["misses"] = out["tts"]["misses"] + out["images"]["misses"]
    return out


def _early_exit_summary(run_id: str, topic: str, *, status: str,
                        exit_code: int, stage: str, started_at: str,
                        started_mono: float,
                        error: str | None = None,
                        retries: dict | None = None,
                        timings: dict | None = None,
                        style: dict | None = None) -> dict:
    import shorts_bot.pipeline as gs
    return {
        "run_id": run_id,
        "topic": topic,
        "timestamp": gs._utc_iso(),
        "started_at": started_at or None,
        "status": status,
        "exit_code": exit_code,
        "stage": stage,
        "duration_sec": (
            round(max(0.0, gs.time.time() - started_mono), 3)
            if started_mono else None
        ),
        "stage_durations_sec": {},
        "video_duration_sec": None,
        "platforms": [],
        "publication_results": {},
        "manual": [],
        "ambiguous": [],
        "failures": [],
        "error": error,
        "retries": dict(retries or {}),
        "timings": _timings_summary(None, raw=timings or {}),
        "cache": _cache_summary(),
        "qa": {},
        "style": dict(style or {}),
    }


def _build_run_summary(st: _RunState, *, status: str, exit_code: int,
                       error: str | None = None) -> dict:
    import shorts_bot.pipeline as gs
    stage_durations = dict(st.stage_timings or {})
    if st.stage_started and st.current_stage:
        stage_durations[st.current_stage] = round(
            max(0.0, gs.time.time() - st.stage_started), 3)
    video_duration = st.video_duration_sec
    if video_duration is None:
        video_duration = gs._video_duration_sec(st.clips)
    return {
        "run_id": st.run_id,
        "topic": st.topic,
        "timestamp": gs._utc_iso(),
        "started_at": st.started_at or None,
        "status": status,
        "exit_code": exit_code,
        "stage": st.current_stage,
        "duration_sec": (
            round(max(0.0, gs.time.time() - st.started_mono), 3)
            if st.started_mono else None
        ),
        "stage_durations_sec": stage_durations,
        "video_duration_sec": video_duration,
        "platforms": gs._platform_summary(st),
        "publication_results": dict(st.publication_results or {}),
        "manual": list(st.manual_publications or []),
        "ambiguous": list(st.ambiguous_publications or []),
        "failures": [str(f) for f in (st.failures or [])],
        "error": error or (gs.redact(st.error) if st.error else None),
        "retries": dict(st.stage_retries or {}),
        "timings": _timings_summary(st),
        "cache": _cache_summary(),
        "qa": dict(getattr(st, "qa", {}) or {}),
        "style": dict(getattr(st, "style_info", {}) or {}),
    }


def _write_run_summary(summary: dict) -> None:
    """Атомарно записать сводку прогона (temp + os.replace).

    Ошибка записи сводки не должна ронять прогон: печатаем предупреждение.
    Путь: env RUN_SUMMARY_PATH или run_summary.json в cwd.
    """
    import shorts_bot.pipeline as gs
    path = gs.gs_settings.get_raw("RUN_SUMMARY_PATH")
    if path is None:
        path = "run_summary.json"
    try:
        target_dir = gs.os.path.dirname(gs.os.path.abspath(path)) or "."
        gs.os.makedirs(target_dir, exist_ok=True)
        fd, tmp_path = gs.tempfile.mkstemp(
            prefix=".run_summary.", suffix=".tmp", dir=target_dir)
        try:
            with gs.os.fdopen(fd, "w", encoding="utf-8") as fh:
                gs.json.dump(summary, fh, ensure_ascii=False, indent=2)
                fh.write("\n")
            gs.os.replace(tmp_path, path)
        except Exception:
            try:
                gs.os.unlink(tmp_path)
            except OSError:
                pass
            raise
    except Exception as e:
        print(f"[summary] не удалось записать {path}: "
              f"{type(e).__name__}: {e}")
