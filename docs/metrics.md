# Baseline-метрики прогона (Фаза 0)

Зафиксировано по реальному прогону GitHub Actions от 20.12.2026.
Репозиторий: `ayratikbadrik-boop/shorts-bot`.

| Параметр | Основной прогон | Сравнение (прошлый) |
|---|---|---|
| Run ID | `50620076082` (run #149) | `50614735421` (run #147) |
| Событие / ветка / head | workflow_dispatch, `main`, `d2ec5ad` | workflow_dispatch, `main`, `c115ecb` |
| created_at → updated_at (UTC) | 11:37:23 → 11:52:47 | 10:41:56 → 10:55:56 |
| conclusion | **failure** (generate / save-state / rotate-token — success; упал только dependency-audit) | success |
| Общая длительность прогона | **924 с** (15 мин 24 с) | 840 с (14 мин 00 с) |
| generate job | 882 с (11:37:47 → 11:52:29) | 814 с (10:42:03 → 10:55:37) |
| Шаг «Run generator» | 778 с (11:39:13 → 11:52:11) | 750 с (10:42:53 → 10:55:23) |
| Тема ролика | Почему некоторые фрукты взрываются в микроволновке; | Почему некоторые напитки пенятся при открытии; |
| Заголовок RU | 3 фрукта, которые взорвутся в микроволновке | — |
| run_id в логе | `359c38f8` | `15967d3b` |
| Итоговая длительность ролика | **47.1 с** (микс 47.13 с, цель 38–50 с) | 43.1 с (микс 43.1 с) |
| Файл | `short_ru.mp4`, 24 MiB, сборка 258.8 с | `short_ru.mp4`, 22 MiB, сборка 265.4 с |
| Unit tests | Ran 711 tests in 0.911s, OK (skipped=3) | Ran 349 tests in 0.490s, OK (skipped=3) |
| YouTube | https://youtu.be/4POsgXBeK78 | https://youtu.be/IWeasF_rzfc |

## 1. Длительность (run 50620076082)

### Джобы и шаги (UTC)

| Джоба / шаг | Начало → конец | Длительность | Результат |
|---|---|---|---|
| dependency-audit | 11:37:32 → 11:37:35 | 3 с | failure (на шаге Set up job) |
| generate | 11:37:47 → 11:52:29 | 882 с | success |
| — Unit tests | 11:38:55 → 11:38:57 | 2 с | success |
| — Run generator | 11:39:13 → 11:52:11 | 778 с | success |
| save-state | 11:52:35 → 11:52:41 | 6 с | success |
| rotate-token | 11:52:36 → 11:52:47 | 11 с | success |

Прошлый прогон (50614735421): generate 814 с (Unit tests 1 с, Run generator 750 с), dependency-audit 36 с (success), save-state 8 с, rotate-token 12 с.

### Стадии генерации (строки «✅ ЭТАП N/9 … — готово за …»)

| Этап | Длительность | Примечание |
|---|---|---|
| 1/9 Проверка секретов | 0 с | — |
| 2/9 Тема | 2 с | выбрана из 7 вариантов (попытка 1) |
| 3/9 Сценарий | 5 с | 6 сцен |
| 4/9 Картинки | 36 с | 5 кадров через HF Space FLUX.1-schnell (в логе план: «Alice AI: 6 кадров, ~4 сек на кадр») |
| 5/9 Оживление (HF → Kaggle fallback) | 4.2 мин (252 с) | HF Space 6/6 сцен: 38, 59, 36, 37, 36, 36 с |
| 6/9 Клипы | 2.7 мин (162 с) | 6 сцен, анимация подменена, тизеры |
| 7/9 Русское видео | 4.5 мин (270 с) | рендер 6 сцен (7.8–8.4 с каждая), сборка 258.8 с; музыка 48 с, 90 BPM; звук выровнен до −14 LUFS |
| 8/9 Английское видео | — | пропущено: `EN_YOUTUBE=off`, YouTube получил русскую версию |
| 9/9 Публикация | ~54 с (11:51:17 → 11:52:11) | YouTube, VK, Telegram |

Сумма по стадиям ≈ 781 с (сходится с 778 с шага Run generator, расхождение из-за округления «4.2 мин» и т.п.).
Прошлый прогон (стадии): 0 / 3 / 5 / 40 с; оживление 3.8 мин; клипы 2.4 мин; русское видео 4.6 мин; этап 8 пропущен.

## 2. Расход API (run 50620076082)

| Ресурс | Вызовов | Детали / тайминги из лога |
|---|---|---|
| LLM YandexGPT | **17** | Суммарно 24.88 с (сумма строк «YandexGPT: OK за»): тема — 1 (1.77 с); сценарий — 2 (1.49 + 3.28 с); EN-промты кадров — 5 (1.27+1.47+1.39+1.22+1.35 = 6.70 с); EN-промты оживления — 6 (1.26+1.45+1.30+1.20+1.23+1.40 = 7.84 с); заголовок/описание/хештеги — 3 (2.00+0.94+0.86 = 3.80 с) |
| LLM HF DeepSeek | **0** | `HF_TEXT_MODEL: deepseek-ai/DeepSeek-V4-Pro` задан, но `GEN_BACKEND: yandex`; вызовов DeepSeek в логе нет |
| HF Space image (FLUX.1-schnell) | **6** | 5 кадров (0–4) + 1 обложка; все «HF Space image OK», ≈6.6–7.7 с на кадр; этап 4 — 36 с |
| HF Space animate (zerogpu-aoti/wan2-2-fp8da-aoti-faster) | **6 сцен** | «HF: итого клипов 6 из 6 (мёртвые Space: нет)»; 38+59+36+37+36+36 = 242 с; этап — 4.2 мин |
| Kaggle (fallback оживления) | **0** | `HF: True, Kaggle: off`; откат не потребовался |
| TTS (Silero / Yandex SpeechKit) | **0 синтезов** | TTS-кэш восстановлен из ключа `tts-50614735421-1` и сохранён как `tts-50620076082-1`; голосовых сцен 6/6; явных строк синтеза («Silero: реплика», «SpeechKit: реплика», «TTS: кэш …») нет. Модели Silero ru/en предзагружены из torch-кэша («Silero ru: в кэше», «Silero en: в кэше») |
| Ретраи / fallback | **0** | В логе генератора нет неудачных попыток; тема выбрана с попытки 1 |

Примечание: денежная стоимость провайдерами не логируется — в логе есть только количество вызовов и тайминги.

## 3. Площадки: публикации, пропуски, ошибки (run 50620076082)

| Площадка | Статус | Доказательство / сообщения |
|---|---|---|
| YouTube | **OK** | https://youtu.be/4POsgXBeK78 ; «YouTube: обложка установлена»; «YouTube: OK». EN-версия не собиралась (`EN_YOUTUBE=off`), загружена RU-версия |
| VK | **OK** (через обход ошибок) | `video_id=456239154`; «VK: видео опубликовано на стене группы»; пост найден `wall.get` — пост 210; «VK: OK» |
| VK Clip | **пропущено** (полуручной режим) | «веб-токен не получен: … unauthorized»; `shortVideo.create` [ключ сообщества] — error 27 Group authorization failed; `shortVideo.create` [основной VK ID-токен] — error 3 Unknown method passed; «ни один способ не принят — перехожу в полуручной режим»; «ролик уже на стене — отдельная загрузка не требуется» |
| Telegram | **OK** | «Telegram: OK» (11:52:11) |
| TikTok | не настроено | `PLATFORMS: vk,vk_clip,telegram,youtube` — TikTok в списке нет |

Ошибки и предупреждения:

- **VK:** `video.save` [пользовательский токен] — `error 15: Access denied`; `video.save` [ключ сообщества] — `error 5: User authorization failed`; `wallpost=1 не удался (VK video.save error 5: User authorization failed) — перехожу к ручной публикации`; `wall.getById` — `error 1051: Method is not available for this profile type` и `error 27: Group authorization failed`; «wall.getById не подтвердил, но wall.get нашёл пост 210».
- **VK refresh_token:** «!!! ВНИМАНИЕ: VK выдал НОВЫЙ refresh_token — старый больше НЕ работает. Новый записан в файл vk_new_refresh.txt» → джоба `rotate-token` обновила секрет `VK_USER_REFRESH` автоматически и удалила 1 артефакт `vk-refresh-token`.
- **moviepy (×6):** `UserWarning: Warning: in file /tmp/tmp5pefz_m3/scene0_anim.mp4, 6065280 bytes wanted but 0 bytes read,at frame 56/57, at time 3.50/3.56 sec. Using the last valid frame instead.` (аналогично для scene1–scene5 при рендере) — на результат не повлияло.
- **dependency-audit:** ``##[error]Unable to resolve action `actions/checkout@3d3c42e5aac5ba825da76410c181273ba90b1`, unable to find version `3d3c42e5aac5ba825da76410c181273ba90b1` `` — единственная причина `conclusion=failure`; генерации и публикации не касается, pin исправлен отдельно (коммит `8aab855 fix(ci): correct actions/checkout pin in dependency-audit job`).
- **Этап 8/9:** `EN-версия: не собирается (EN_YOUTUBE=off) — YouTube получит русскую версию`.
- Прошлый прогон 50614735421: те же VK/VK Clip ошибки (error 15, 5, 1051, 27, 3, unauthorized; VK Clip пропущен) при `conclusion=success`.

## 4. Тесты и служебные проверки (run 50620076082)

- Unit tests: `Ran 711 tests in 0.911s`, `OK (skipped=3)`.
- Self-tests: `74/74 OK`, `16/16 OK`, `OK`, `OK`; `gs_tts silero spec self-test: 16/16 OK`.
- save-state: коммит `84a01b7 topic log + state`, `state сохранён: 6c7f5b271ba77a1ce52194124c3669277f0a19cd`.
- rotate-token: `Секрет VK_USER_REFRESH обновлён автоматически`, `Удалено артефактов vk-refresh-token: 1`.

## Как пересобрать метрики

1. Взять токен `GITHUB_MCP_TOKEN` из переменной окружения (не коммитить и не печатать; в CI он доступен как секрет репозитория). Использовать `requests.Session()` с заголовками `Authorization: Bearer <token>`, `User-Agent: v`, `Accept: application/vnd.github+json` и retry-циклом (в этом окружении возможны `SSL CERTIFICATE_VERIFY_FAILED`).
2. Запросить метаданные прогона: `GET https://api.github.com/repos/ayratikbadrik-boop/shorts-bot/actions/runs/<run_id>` → `created_at`, `updated_at`, `conclusion`, `head_sha`, `run_number`.
3. Запросить джобы и шаги: `GET .../actions/runs/<run_id>/jobs?per_page=100` → `started_at` / `completed_at` по джобам и шагам.
4. Скачать логи: `GET .../actions/runs/<run_id>/logs` (редирект на zip), распаковать, взять файл `generate/<N>_Run generator.txt` (в старых выгрузках — `3_generate.txt`). Логи большие — фильтровать скриптом и печатать только выжимки.
5. Греп-паттерны по логу генератора:
   - длительности стадий: `✅ ЭТАП \d/9: .* — готово за (.+)`;
   - длительность ролика: `Итоговая длительность: ([\d.]+) с` и `Микс собран: длительность ([\d.]+) с`;
   - LLM: `YandexGPT: OK за ([\d.]+) c` (количество и сумма), отсутствие/наличие `DeepSeek`;
   - картинки: `HF Space image OK` (в секции после «🚀 Запуск: all»);
   - оживление: `HF: сцена (\d+) готова за (\d+) с`, `HF: итого клипов (\d+) из (\d+)`, `HF: True, Kaggle: (on|off)`;
   - TTS: `Silero: реплика`, `SpeechKit: реплика`, `TTS: кэш .* — синтез пропущен`, `Cache restored from key: tts-`;
   - тесты: `Ran (\d+) tests in`, `^OK \(skipped=(\d+)\)`;
   - публикации/ошибки: строки с `YouTube:`, `VK:`, `VK clip:`, `VK Clip:`, `Telegram:`, `error \d+`, `ВНИМАНИЕ`, `##[error]`.
6. Итоги свести в таблицы выше. При сравнении брать соседний успешный прогон (например, `50614735421`).
