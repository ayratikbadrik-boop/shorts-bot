# Архитектурные решения (ADR)

Короткие записи о принятых архитектурных решениях проекта.

| Номер | Файл | Статус | О чём |
|---|---|---|---|
| ADR-0001 | [0001-state-and-topic-journal-in-git.md](0001-state-and-topic-journal-in-git.md) | Принято | Хранение `state.json` и журнала тем в ветке `main`, коммит job'ом `save-state`, миграция `used_topics.txt` → `topics_used` и resume по площадкам |
| ADR-0002 | [0002-vk-refresh-token-sealing.md](0002-vk-refresh-token-sealing.md) | Принято | Шифрование и ротация VK refresh-токена: секреты, sealed box в `gs_token_seal.py`, job `rotate-token` и hash-pinned установка PyNaCl |
