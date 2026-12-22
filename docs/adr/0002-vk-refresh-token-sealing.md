# ADR-0002. Шифрование и ротация VK refresh-токена

Статус: Принято
Дата: 2026-12-20

## Контекст

VK ID выдаёт одноразовый refresh-токен: каждый обмен по `refresh_token` возвращает новый refresh, а старый сразу инвалидируется. Токен хранится в GitHub secret `VK_USER_REFRESH` и передаётся в job `generate` через `env` (`VK_USER_REFRESH`). Обновить секрет может только API GitHub с токеном, у которого есть право записи секретов (`GH_PAT`), но держать `GH_PAT` в `generate`, который ставит зависимости и исполняет внешний код (Silero с `trust_repo=True`, Kaggle), небезопасно. Кроме того, репозиторий публичный: артефакты GitHub Actions доступны на чтение всем, поэтому plaintext нового refresh-токена нельзя класть в артефакт между job'ами.

## Решение

Ротация вынесена в отдельный job `rotate-token`, а передача нового токена из `generate` в `rotate-token` идёт только шифротекстом через артефакт `vk-refresh-token`.

- Секреты и ключи: `VK_USER_REFRESH` — текущий refresh-токен (виден job'у `generate`); `VK_TOKEN_SEAL_KEY` — приватный ключ X25519, доступен только `rotate-token`; `GH_PAT` — только в шаге `Rotate VK refresh token` job'а `rotate-token`. Публичный ключ `VK_TOKEN_SEAL_PUBKEY` не секретен и задан в `env` шага `Encrypt rotated VK refresh token` в `.github/workflows/shorts.yml`.
- `shorts_bot.publish.gs_publish.vk_refresh_user_token()` обменивает refresh-токен на `https://id.vk.com/oauth2/auth` (`grant_type=refresh_token`, `client_id` из `VK_CLIENT_ID`, по умолчанию `54959094`). Access-токен кэшируется на процесс; если VK вернул новый refresh, он кэшируется и пишется в plaintext-файл `VK_NEW_REFRESH_FILE` (по умолчанию `vk_new_refresh.txt`) с правами `0600` через `os.open`. Провал refresh запоминается в процессе, чтобы не повторять запрос с мёртвым токеном.
- `shorts_bot/infra/gs_token_seal.py` реализует sealed box libsodium (`crypto_box_seal`: эфемерный X25519 + XSalsa20-Poly1305). API: `seal_token(token, public_key_b64) -> str`, `open_token(sealed_b64, private_key_b64) -> str`, `generate_keypair() -> tuple[str, str]`. Ключ — 32 байта (`KEY_BYTES = 32`), минимальная длина шифротекста — 48 байт. PyNaCl импортируется лениво (модуль импортируется без него, понятная `TokenSealError` — только при вызове криптофункций); тексты ошибок не содержат токен, ключи или шифротекст; base64 проверяется строго.
- В `generate` шаг `Encrypt rotated VK refresh token` (`if: always()`) читает `vk_new_refresh.txt`: если файла нет или он пуст, пишется `vk_refresh_sealed.json` с `{"empty": true}`; иначе `{"empty": false, "sealed": seal_token(token, VK_TOKEN_SEAL_PUBKEY)}`, файлу ставится `chmod 600`. Следующий шаг (`if: always()`) удаляет plaintext `vk_new_refresh.txt`. Артефакт `vk-refresh-token` с `vk_refresh_sealed.json` загружается с `if: always()` и `retention-days: 1`.
- `rotate-token` (`needs: generate`, `if: always()`, права `contents: read` и `actions: write`, Python 3.12): checkout с `persist-credentials: false` (нужен только `shorts_bot/infra/gs_token_seal.py`, чтобы job с `GH_PAT` не мог коммитить), скачивание артефакта `vk-refresh-token` с `continue-on-error: true`, установка PyNaCl командой `python -m pip install --quiet --only-binary=:all: --require-hashes -r .github/requirements-rotate.txt` (запинены `pynacl==1.6.2`, `cffi==2.1.1`, `pycparser==3.12` с sha256-хешами). Если артефакт не скачан — ошибка (нельзя подтвердить отсутствие ротации); `{"empty": true}` — штатный выход 0; иначе `open_token(sealed, VK_TOKEN_SEAL_KEY)`, затем секрет `VK_USER_REFRESH` обновляется через GitHub API: запрос публичного ключа репозитория, шифрование токена sealed box'ом GitHub, `PUT /actions/secrets/VK_USER_REFRESH` с `encrypted_value` и `key_id`, до 3 попыток с паузой 5 секунд. При неудаче job падает, а зашифрованный артефакт остаётся на retention (1 сутки) для ручного восстановления секрета; при успехе локальный `vk_refresh_sealed.json` удаляется.
- Шаг `Delete token artifact` (`if: success()`, то есть после успешной ротации или штатного «ротации не было») удаляет артефакты `vk-refresh-token` текущего `workflow_run` через API GitHub, используя штатный `GITHUB_TOKEN` с правом `actions: write`. При сбое ротации артефакт не удаляется.
- Для `generate` PyNaCl ставится из `requirements.txt` (`pynacl==1.6.2`); для `rotate-token` используется отдельный hash-pinned файл `.github/requirements-rotate.txt` (Linux x86_64, Python 3.12).

## Последствия

- `GH_PAT` (право записи секретов) и приватный ключ расшифровки не попадают в `generate`, который ставит зависимости и исполняет внешний код. В артефакт попадает только шифротекст, retention минимальный, после успешной ротации артефакт удаляется.
- Plaintext refresh неизбежно присутствует в раннере `generate`: в `env` (`VK_USER_REFRESH`), в памяти процесса и кратковременно в `vk_new_refresh.txt` (0600), после чего файл удаляется. При компрометации кода на этом шаге токен всё равно может быть прочитан — это принятый остаточный риск.
- Если `rotate-token` не смог доставить артефакт или обновить секрет, старый refresh уже недействителен (VK инвалидирует его при обмене); зашифрованный артефакт живёт только 1 сутки, дальше потребуется ручное обновление секрета или повторная авторизация VK ID.
- Смена пары ключей требует обновления публичного ключа в workflow и секрета `VK_TOKEN_SEAL_KEY`; `generate_keypair()` помогает сгенерировать пару.
- Установка PyNaCl в `rotate-token` зависит от hash-pinned колёс для Linux x86_64 CPython 3.12; при смене платформы/версии файл нужно обновлять.
- Пустой маркер `{"empty": true}` отличает штатное отсутствие ротации от ошибки доставки артефакта.

## Альтернативы

- Передавать новый refresh между job'ами как output или plaintext-артефакт — отклонено: артефакты публичного репозитория доступны на чтение всем, а job outputs попадают в логи.
- Выполнять ротацию внутри `generate` — отклонено: `GH_PAT` с правом записи секретов оказался бы в job, который ставит зависимости и запускает внешний код.
- Обновлять секрет вручную — отклонено: refresh одноразовый, без автоматической ротации следующий запуск требует повторной авторизации VK ID.
- Внешний vault/хранилище секретов — отклонено как лишняя инфраструктура; GitHub Secrets достаточно.
