# -*- coding: utf-8 -*-
"""Вынесено из generate_short.py: поведение и имена сохранены."""
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from generate_short import _PlatformPlan, _RunState


MANIFEST_VIDEO_RU = "short_ru.mp4"


MANIFEST_VIDEO_EN = "short_en.mp4"


def _persist_thumb(run_dir_path: str, src, stem: str) -> str | None:
    """Скопировать обложку из tmp_* в runs/<run_id>/ навсегда.

    tmp_ru/tmp_en удаляются в конце прогона, поэтому манифест ссылается
    только на постоянную копию в папке прогона. Возвращает имя файла
    относительно run dir (или None, если обложки нет/не скопировалась).
    """
    import generate_short as gs
    if not src:
        return None
    src = str(src)
    _, ext = gs.os.path.splitext(src)
    if not ext:
        ext = ".jpg"
    rel = stem + ext
    dst = gs.os.path.join(str(run_dir_path), rel)
    try:
        if gs.os.path.abspath(src) != gs.os.path.abspath(dst):
            gs.shutil.copyfile(src, dst)
    except Exception as e:
        gs.log.warning("не удалось сохранить обложку %s → %s: %s", src, dst, e)
        return None
    return rel


def _build_manifest(st: _RunState, plan: _PlatformPlan, *,
                    thumb_ru: str | None = None,
                    thumb_en: str | None = None) -> dict:
    """Снимок данных прогона для --stage publish (schema_version=1).

    Всё, что нужно публикации (заголовки/описания/теги/файлы/флаги целей),
    берётся отсюда, а не из текущих env повторного запуска.
    """
    import generate_short as gs
    en_built = bool(st.youtube_ready and st.yt_lang == "en")
    yt_video = gs.os.path.basename(st.yt_video) if st.yt_video else None
    return {
        "schema_version": gs.gs_manifest.SCHEMA_VERSION,
        "run_id": st.run_id,
        "created_at": gs._utc_iso(),
        "topic": st.topic,
        "title_ru": st.title_ru,
        "title_en": st.yt_title if en_built else None,
        "description_ru": st.desc,
        "description_en": st.yt_desc if en_built else None,
        "tags_ru": st.tags_ru,
        "tags_en": st.yt_tags if en_built else None,
        "lang": st.yt_lang,
        "videos": {
            "ru": gs.MANIFEST_VIDEO_RU,
            "en": gs.MANIFEST_VIDEO_EN if en_built else None,
        },
        "thumbs": {"ru": thumb_ru, "en": thumb_en},
        "youtube": {
            "ready": bool(st.youtube_ready),
            "video": yt_video,
            "title": st.yt_title,
            "description": st.yt_desc,
            "tags": st.yt_tags,
            "lang": st.yt_lang,
            "thumb_ru": thumb_ru,
            "thumb_en": thumb_en,
        },
        "targets": {
            "platforms": sorted(plan.platforms),
            "effective": sorted(gs._effective_platforms(plan)),
            "en_youtube": bool(plan.en_wanted),
            "yt_upload": bool(plan.yt_env),
            "yt_ready": bool(plan.yt_ready),
            "vk_mode": gs.VK_MODE,
        },
        "yt_made_for_kids": bool(gs.YT_MADE_FOR_KIDS),
    }


def _write_run_manifest(st: _RunState, plan: _PlatformPlan) -> str | None:
    """Записать runs/<run_id>/manifest.json + постоянные копии обложек."""
    import generate_short as gs
    try:
        rd = str(gs.run_dir(st.run_id))
        thumb_ru = gs._persist_thumb(rd, st.thumb_ru, "thumb_ru")
        thumb_en = gs._persist_thumb(rd, st.thumb_en, "thumb_en")
        manifest = gs._build_manifest(
            st, plan, thumb_ru=thumb_ru, thumb_en=thumb_en)
        path = gs.gs_manifest.write_manifest(rd, manifest)
        gs.log.info("манифест прогона: %s", path)
        return path
    except Exception as e:
        # Манифест — вспомогательный артефакт: его сбой не должен ронять
        # публикацию обычного прогона.
        gs.log.warning("не удалось записать manifest.json: %s", e)
        return None


def _planned_publish_keys(st: _RunState, plan: _PlatformPlan) -> list:
    """Ключи площадок (как в gs_state), которые прогон намерен опубликовать."""
    import generate_short as gs
    keys = []
    if st.youtube_ready:
        keys.append("youtube_en" if st.yt_lang == "en" else "youtube")
    if "vk" in plan.platforms:
        keys.append("vk")
    vk_clip_duplicate = (
        gs.VK_MODE == "clip" and "vk" in plan.platforms and bool(gs.COMMUNITY_TOKEN)
    )
    if "vk_clip" in plan.platforms and not vk_clip_duplicate:
        keys.append("vk_clip")
    if "telegram" in plan.platforms:
        keys.append("telegram")
    return keys


def _print_publish_plan(st: _RunState, plan: _PlatformPlan) -> None:
    """План публикации для `--stage publish --dry-run` (без сети и записи)."""
    import generate_short as gs
    print(f"[dry-run] план публикации run {st.run_id} «{st.topic}»:")
    yt_key = "youtube_en" if st.yt_lang == "en" else "youtube"
    if st.youtube_ready:
        if gs.is_platform_published(st.run_id, yt_key):
            print(f"[dry-run] YouTube ({yt_key}): пропущу — уже опубликован")
        else:
            thumb = (st.thumb_ru if st.yt_lang == "ru"
                     else (st.thumb_en or st.thumb_ru))
            print(f"[dry-run] YouTube ({yt_key}): опубликую {st.yt_video} "
                  f"(lang={st.yt_lang}, обложка={thumb})")
    elif "youtube" in plan.platforms:
        print("[dry-run] YouTube: пропущу — русская версия не готова")

    if "vk" in plan.platforms:
        if gs.is_platform_published(st.run_id, "vk"):
            print("[dry-run] VK: пропущу — уже опубликован")
        elif gs.COMMUNITY_TOKEN:
            print(f"[dry-run] VK: опубликую {st.video_ru}")
        else:
            print("[dry-run] VK: пропущу — нет VK_COMMUNITY_TOKEN")

    if "vk_clip" in plan.platforms:
        duplicate = (
            gs.VK_MODE == "clip" and "vk" in plan.platforms
            and bool(gs.COMMUNITY_TOKEN)
        )
        if gs.is_platform_published(st.run_id, "vk_clip"):
            print("[dry-run] VK Clip: пропущу — уже опубликован")
        elif duplicate:
            print("[dry-run] VK Clip: пропущу — VK_MODE=clip, клип идёт через 'vk'")
        elif gs.USER_TOKEN:
            print(f"[dry-run] VK Clip: опубликую {st.video_ru}")
        else:
            print("[dry-run] VK Clip: пропущу — нет VK_USER_TOKEN")

    if "telegram" in plan.platforms:
        if gs.is_platform_published(st.run_id, "telegram"):
            print("[dry-run] Telegram: пропущу — уже опубликован")
        elif gs.TG and gs.TG_CHAT:
            print(f"[dry-run] Telegram: опубликую {st.video_ru}")
        else:
            print("[dry-run] Telegram: пропущу — нет TG_BOT_TOKEN / TG_CHAT_ID")


def _rel_in_run_dir(run_dir_path: str, rel) -> str | None:
    import generate_short as gs
    if not rel:
        return None
    rel = str(rel)
    if gs.os.path.isabs(rel):
        return rel
    return gs.os.path.join(str(run_dir_path), rel)


def _plan_from_manifest(manifest: dict) -> _PlatformPlan:
    """Цели публикации из манифеста (не из текущих env)."""
    import generate_short as gs
    targets = manifest.get("targets") or {}
    return gs._PlatformPlan(
        yt_env=bool(targets.get("yt_upload", False)),
        yt_ready=bool(targets.get("yt_ready", False)),
        platforms={
            str(p) for p in (targets.get("platforms") or []) if str(p).strip()
        },
        en_wanted=bool(targets.get("en_youtube", False)),
    )


def _state_from_manifest(manifest: dict, run_dir_path: str, *,
                         dry_run: bool = False, started_at: str = "",
                         started_mono: float = 0.0) -> _RunState:
    """_RunState для publish-only строго из манифеста (пути — от run dir)."""
    import generate_short as gs
    yt = manifest.get("youtube") or {}
    videos = manifest.get("videos") or {}
    thumbs = manifest.get("thumbs") or {}
    ru_rel = videos.get("ru") or gs.MANIFEST_VIDEO_RU
    return gs._RunState(
        topic=str(manifest.get("topic") or ""),
        run_id=str(manifest.get("run_id") or ""),
        stage="publish",
        dry_run=dry_run,
        started_at=started_at,
        started_mono=started_mono,
        title_ru=str(manifest.get("title_ru") or ""),
        tags_ru=str(manifest.get("tags_ru") or ""),
        desc=str(manifest.get("description_ru") or ""),
        youtube_ready=bool(yt.get("ready", False)),
        yt_video=gs._rel_in_run_dir(run_dir_path, yt.get("video")),
        yt_title=str(
            yt.get("title")
            or (manifest.get("title_en") if (yt.get("lang") == "en")
                else manifest.get("title_ru"))
            or ""),
        yt_desc=str(
            yt.get("description")
            or (manifest.get("description_en") if (yt.get("lang") == "en")
                else manifest.get("description_ru"))
            or ""),
        yt_tags=str(
            yt.get("tags")
            or (manifest.get("tags_en") if (yt.get("lang") == "en")
                else manifest.get("tags_ru"))
            or ""),
        yt_lang=str(yt.get("lang") or manifest.get("lang") or "ru"),
        thumb_ru=gs._rel_in_run_dir(
            run_dir_path, thumbs.get("ru") or yt.get("thumb_ru")),
        thumb_en=gs._rel_in_run_dir(
            run_dir_path, thumbs.get("en") or yt.get("thumb_en")),
        video_ru=gs._rel_in_run_dir(run_dir_path, ru_rel) or gs.MANIFEST_VIDEO_RU,
    )
