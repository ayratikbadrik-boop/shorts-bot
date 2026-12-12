# -*- coding: utf-8 -*-
# Часть проекта generate_short (разбивка из одного файла)
#
# Оживление: батч-режим Kaggle — все кадры одним запуском ядра.
# Сначала готовятся кадры всех сцен (_prepare_image, с кешем и санитизацией),
# затем один вызов animate_scenes_batch (~28-30 мин на 6 сцен) возвращает
# scene{i}_anim.mp4 (60 fps при KAGGLE_RIFE=1). Клипы строятся как раньше
# (make_clip с reuse_image — кадры не генерируются второй раз), а визуал
# оживлённых сцен подменяется через build_anim_clip. Неудача какой-то сцены
# в батче не роняет ролик — она остаётся статичной.
# Время работы Kaggle вычитается из бюджета пайплайна (t_pipeline += ...),
# чтобы ожидание ядра не съедало бюджет генерации сцен.

import logging, os, shutil, sys, tempfile, time
from gs_clips import _prepare_image, build_anim_clip, make_clip
from gs_config import (CHANNELS, CHANNELS_EN, COMMUNITY_TOKEN, DONATE, EN_YOUTUBE,
                       FOLDER, KEEP_TMP, KEEP_VIDEO, PARTNERS, TG, TG_CHAT, THUMB_ON,
                       USER_TOKEN, YA_API_KEY)
from gs_kaggle import KaggleSkipped, animate_scenes_batch
from gs_publish import PublishSkipped, VkAmbiguous, publish_vk, publish_vk_clip, send_tg, upload_youtube
from gs_render import assemble_and_render
from gs_script import (_is_cta, make_hashtags, make_scenes, make_scenes_en, make_title,
                       make_title_en, make_topic, make_video_prompt)
from gs_thumbnail import _add_thumb_caption, make_thumbnail
from gs_topics import holiday_seed, read_used_topics, save_used_topic, wiki_seed

log = logging.getLogger(__name__)


def _setup_logging():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        handlers=[logging.FileHandler("run.log", encoding="utf-8"),
                  logging.StreamHandler()],
        force=True)


def _cleanup_output_videos(keep):
    if keep:
        print("Видео сохранены для разбора")
        return
    if KEEP_VIDEO:
        print("Видео сохранены по KEEP_VIDEO=1")
        return
    for p in ("short_ru.mp4", "short_en.mp4"):
        try:
            if os.path.exists(p):
                os.remove(p)
        except Exception as e:
            print(f"Не удалось удалить {p}: {str(e)[:60]}")


def _animate_batch(items, tmp, t_pipeline):
    """Батч-оживление всех кадров одним ядром. Возвращает (anim_paths, t_pipeline).

    Ожидание Kaggle сдвигает стартовую метку бюджета на своё время, поэтому
    бюджет пайплайна меряет работу генерации, а не ожидание ядра. Компенсация
    делается и при ошибке: иначе 45-минутный таймаут ядра съел бы весь бюджет
    (1800 с), шаг 3 не собрал бы ни одного клипа, и статический fallback не
    спас бы ролик. Любая ошибка (KaggleSkipped, пустые секреты, падение ядра)
    даёт anim_paths=None — все сцены останутся статичными, пайплайн продолжится.
    """
    if not items:
        return None, t_pipeline
    print(f"Оживление: Kaggle-батч на {len(items)} кадров — один запуск ядра")
    t_k = time.time()
    anim_paths = None
    try:
        anim_paths = animate_scenes_batch(items, tmp)
    except KaggleSkipped as e:
        print(f"Kaggle: пропущен ({e}) — все сцены останутся статичными")
    except Exception as e:
        print(f"Kaggle-батч не удался ({type(e).__name__}: {str(e)[:120]}) — "
              f"все сцены останутся статичными")
    finally:
        elapsed = time.time() - t_k
        t_pipeline += elapsed
    if anim_paths:
        print(f"Kaggle-батч занял {elapsed / 60:.1f} мин — бюджет пайплайна компенсирован")
    return anim_paths or None, t_pipeline


def main():
    _setup_logging()
    missing = [n for n, v in (("YANDEX_API_KEY", YA_API_KEY),
                              ("YANDEX_FOLDER_ID", FOLDER)) if not v]
    if missing:
        log.error("не заданы секреты: %s", ", ".join(missing))
        return 1
    used = read_used_topics()
    try:
        holiday = holiday_seed()
        wiki = None
        if holiday:
            print(f"Праздничное окно: {holiday['name']} ({holiday['date']}, через "
                  f"{holiday['days_left']} дн.) — приоритет над Википедией")
        else:
            wiki = wiki_seed()
            if wiki:
                print(f"Опорный факт (Википедия): {wiki['title']}")
        topic = make_topic(used, wiki, holiday)
        print("Тема:", topic)
        story, master, style, char = make_video_prompt(topic, wiki, holiday)
        scenes = make_scenes(topic, story, style, char, wiki, holiday)
    except Exception as e:
        log.exception("генерация сценария не удалась: %s", e)
        return 1
    if not scenes:
        log.error("сценарий пуст — нечего рендерить")
        return 1

    failures = []
    tmp_ru = tempfile.mkdtemp()
    tmp_en = None
    crashed = False
    published_any = False
    anim_paths = None
    clips = []
    clips_en = []

    try:
        PIPELINE_BUDGET_SEC = max(120, int(os.getenv("PIPELINE_BUDGET_SEC") or "1800"))
    except (TypeError, ValueError):
        PIPELINE_BUDGET_SEC = 1800
    t_pipeline = time.time()

    try:
        # ---------- 1. Кадры всех сцен заранее ----------
        items_ru = []
        for i, s in enumerate(scenes):
            if time.time() - t_pipeline > PIPELINE_BUDGET_SEC:
                log.warning(
                    "пайплайн: бюджет %d с исчерпан, пропускаем сцены %d..%d",
                    PIPELINE_BUDGET_SEC, i, len(scenes) - 1)
                print(f"Пайплайн: бюджет {PIPELINE_BUDGET_SEC} с исчерпан — "
                      f"сцены {i + 1}/{len(scenes)} не генерим")
                break
            reuse = None
            if i == len(scenes) - 1 and i > 0 and _is_cta(s):
                reuse = os.path.join(tmp_ru, f"img{i - 1}.png")
            img = _prepare_image(s, i, tmp_ru, style, master, reuse)
            prompt = f"{s.get('prompt') or master}, {master}, {style}"
            items_ru.append((img, prompt))

        # ---------- 2. Батч-оживление одним ядром ----------
        anim_paths, t_pipeline = _animate_batch(items_ru, tmp_ru, t_pipeline)

        # ---------- 3. Клипы (кадры уже готовы — только озвучка и оверлеи) ----------
        # Один проход по сценам в правильном порядке. Для сцен [0, n_items)
        # кадр уже подготовлен в шаге 1 и лежит по пути tmp_ru/img{i}.png —
        # _prepare_image (с ранним выходом, см. gs_clips.py) вернёт его как
        # есть, без повторного усиления контраста. Для сцен [n_items, len)
        # _prepare_image сгенерирует кадр через кеш/API. Результат складываем
        # в dict по индексу, чтобы порядок не зависел от прерываний по бюджету.
        clips_by_idx = {}
        for i, s in enumerate(scenes):
            if time.time() - t_pipeline > PIPELINE_BUDGET_SEC:
                log.warning(
                    "пайплайн: бюджет %d с исчерпан, пропускаем сцены %d..%d",
                    PIPELINE_BUDGET_SEC, i, len(scenes) - 1)
                print(f"Пайплайн: бюджет {PIPELINE_BUDGET_SEC} с исчерпан — "
                      f"сцены {i + 1}/{len(scenes)} не генерим")
                break
            if i == len(scenes) - 1 and i > 0 and _is_cta(s):
                # CTA всегда показывает кадр предыдущей сцены
                reuse = os.path.join(tmp_ru, f"img{i - 1}.png")
            else:
                reuse = None
            clip = make_clip(s, i, tmp_ru, style, master, reuse_image=reuse,
                             is_last=(i == len(scenes) - 1))
            clips_by_idx[i] = clip
        clips = [clips_by_idx[i] for i in sorted(clips_by_idx)]
        if not clips:
            log.error("пайплайн: бюджет исчерпан до первой сцены — рендерить нечего")
            print("КРИТИЧНО: бюджет пайплайна исчерпан до первой сцены")
            return 1

        # ---------- 4. Подмена визуала оживлённых сцен ----------
        for i, ap in enumerate(anim_paths or []):
            if not ap or i >= len(clips):
                continue
            old = clips[i]
            try:
                clips[i] = build_anim_clip(ap, scenes[i]["text"], tmp_ru, old,
                                           hook_text=scenes[i].get("hook") if i == 0 else None,
                                           cap_index=i, lang="ru",
                                           is_last=(i == len(scenes) - 1))
                try: old.close()
                except Exception: pass
                print(f"Сцена {i + 1}: анимация подменена")
            except Exception as e:
                print(f"Анимация сцены {i + 1} не собралась ({e}) — статика")

        assemble_and_render(clips, tmp_ru, "short_ru.mp4")
        print("Русская версия готова: short_ru.mp4")
        thumb_base = None
        if THUMB_ON:
            try:
                thumb_base = make_thumbnail(topic, char, master, style, tmp_ru,
                                            fallback_image=os.path.join(tmp_ru, "img0.png"))
            except Exception as e:
                log.warning("обложка не собралась: %s", e)
                print(f"Обложка не собралась ({str(e)[:80]})")
        title_ru = make_title(topic)
        tags_ru = make_hashtags(topic, "ru")
        desc = f"{topic}\n\nПодпишись, чтобы не пропустить новые факты!\n\n{CHANNELS}"
        if DONATE: desc += f"\n\nПоддержать: {DONATE}"
        if PARTNERS: desc += f"\n\n{PARTNERS}"
        desc += "\n\n" + tags_ru
        yt_env = (os.getenv("YT_UPLOAD", "on") or "on").lower() == "on"
        yt_ready = all((os.environ.get(k) or "").strip() for k in
                       ("YT_REFRESH_TOKEN", "YT_CLIENT_ID", "YT_CLIENT_SECRET"))
        platforms = {p.strip().lower() for p in
                     (os.getenv("PLATFORMS") or "vk,telegram,youtube").split(",") if p.strip()}
        video_yt, title_yt, desc_yt, tags_en, lang_yt = "short_ru.mp4", title_ru, desc, tags_ru, "ru"
        if EN_YOUTUBE and yt_env and yt_ready and "youtube" in platforms:
            try:
                scenes_en = make_scenes_en(scenes)
                if scenes_en:
                    if time.time() - t_pipeline > PIPELINE_BUDGET_SEC:
                        log.warning("пайплайн: бюджет исчерпан — EN-версию пропускаем")
                        print("EN-версия: пропущена (бюджет пайплайна исчерпан)")
                    else:
                        tmp_en = tempfile.mkdtemp()
                        # EN использует те же кадры из tmp_ru — оживление тоже
                        # достаётся бесплатно, без второго запуска ядра.
                        # CTA, как и в RU, показывает кадр предыдущей сцены.
                        clips_en = []
                        for i, s in enumerate(scenes_en):
                            if i == len(scenes_en) - 1 and i > 0 and _is_cta(s):
                                reuse_en = os.path.join(tmp_ru, f"img{i - 1}.png")
                            else:
                                reuse_en = os.path.join(tmp_ru, f"img{i}.png")
                            clips_en.append(make_clip(s, i, tmp_en, style, master,
                                                      reuse_image=reuse_en,
                                                      lang="en",
                                                      is_last=(i == len(scenes_en) - 1)))
                        for i, ap in enumerate(anim_paths or []):
                            if not ap or i >= len(clips_en):
                                continue
                            old_en = clips_en[i]
                            try:
                                clips_en[i] = build_anim_clip(ap, scenes_en[i]["text"],
                                                              tmp_en, old_en,
                                                              cap_index=i, lang="en",
                                                              is_last=(i == len(scenes_en) - 1))
                                try: old_en.close()
                                except Exception: pass
                            except Exception as e:
                                print(f"EN: анимация сцены {i + 1} не собралась ({e}) — статика")
                        assemble_and_render(clips_en, tmp_en, "short_en.mp4")
                        video_yt, lang_yt = "short_en.mp4", "en"
                        title_yt = make_title_en(topic)
                        tags_en = make_hashtags(topic, "en")
                        desc_yt = (f"{title_yt}\n\nSubscribe for more amazing facts!\n\n{CHANNELS_EN}")
                        if DONATE: desc_yt += f"\n\nSupport: {DONATE}"
                        if PARTNERS: desc_yt += f"\n\n{PARTNERS}"
                        desc_yt += "\n\n" + tags_en
                        print("Английская версия готова: short_en.mp4")
                else:
                    # make_scenes_en вернул пусто: раньше это проходило молча,
                    # и на YouTube тихо уходила русская версия. Теперь лог честный.
                    log.warning("make_scenes_en вернул пусто — YouTube пойдёт с русской")
                    print("EN-версия: перевод сцен не получен — YouTube пойдёт с русской")
            except Exception as e:
                log.exception("EN версия не собралась — YouTube пойдёт с русской")
                print(f"EN версия не собралась ({type(e).__name__}: {str(e)[:120]}) — YouTube пойдёт с русской")

        thumb_ru = _add_thumb_caption(thumb_base, tmp_ru, title_ru, "ru") if thumb_base else None
        thumb_en = None
        if thumb_base and video_yt == "short_en.mp4":
            thumb_en = _add_thumb_caption(thumb_base, tmp_en, title_yt, "en")

        def _try_publish(name, fn, *args, **kwargs):
            try:
                fn(*args, **kwargs)
                print(f"{name}: OK")
                return True
            except PublishSkipped as e:
                log.info("%s: пропущено — %s", name, e)
                print(f"{name}: пропущено — {e}")
                return False
            except VkAmbiguous as e:
                print(f"{name}: НЕЯСНО — {e} (считаем как успех)")
                return True
            except Exception as e:
                log.exception("%s: ОШИБКА", name)
                failures.append(f"{name}: {e}")
                return False

        if yt_env and yt_ready and "youtube" in platforms:
            yt_thumb = thumb_en if lang_yt == "en" else thumb_ru
            if _try_publish("YouTube", upload_youtube,
                            video_yt, title_yt, desc_yt, tags_en, lang_yt, yt_thumb):
                published_any = True
        else:
            print("YouTube: пропущен (off / нет токенов / не в PLATFORMS)")

        if "vk" in platforms and COMMUNITY_TOKEN:
            if _try_publish("VK", publish_vk, "short_ru.mp4", title_ru, desc):
                published_any = True
        elif "vk" in platforms:
            print("VK: пропущен (нет VK_COMMUNITY_TOKEN)")

        if "vk_clip" in platforms and USER_TOKEN:
            if _try_publish("VK Clip", publish_vk_clip, "short_ru.mp4", title_ru, desc):
                published_any = True
        elif "vk_clip" in platforms:
            print("VK Clip: пропущен (нет VK_USER_TOKEN)")

        if "telegram" in platforms and TG and TG_CHAT:
            if _try_publish("Telegram", send_tg, "short_ru.mp4", desc):
                published_any = True
        elif "telegram" in platforms:
            print("Telegram: пропущен (нет TG_BOT_TOKEN / TG_CHAT_ID)")

    except Exception as e:
        log.exception("пайплайн упал")
        print(f"КРИТИЧНО: пайплайн упал — {type(e).__name__}: {e}")
        crashed = True
    finally:
        for c in clips + clips_en:
            try: c.close()
            except Exception: pass
        _cleanup_output_videos(keep=(not published_any) or bool(failures))
        if not KEEP_TMP:
            shutil.rmtree(tmp_ru, ignore_errors=True)
            if tmp_en:
                shutil.rmtree(tmp_en, ignore_errors=True)

    if published_any:
        try:
            save_used_topic(topic)
        except Exception as e:
            log.exception("save_used_topic упал: %s", e)
            print(f"Журнал тем: не удалось сохранить ({type(e).__name__}: {e})")

    if crashed or not published_any:
        log.error("успешных публикаций нет: failures=%s", failures)
        print(f"ИТОГ: успешных публикаций нет (failures={failures})")
        return 1
    if failures:
        log.warning("частичный успех: %s", failures)
        print(f"ИТОГ: частичный успех, ошибки: {failures}")
    else:
        log.info("всё опубликовано")
        print("ИТОГ: всё опубликовано")
    return 0


if __name__ == "__main__":
    sys.exit(main())
