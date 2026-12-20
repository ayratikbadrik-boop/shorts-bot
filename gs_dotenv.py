# -*- coding: utf-8 -*-
"""Загрузка локального `.env` (python-dotenv) без падений.

Модуль-обёртка для точки входа generate_short.py: читает `.env` из текущей
директории (или по переданному пути). Уже заданные переменные окружения
НЕ перетираются (override=False). Если файла нет или пакет python-dotenv
не установлен — тихий no-op.
"""

import os


def load_env_file(path=".env"):
    """Загрузить `.env` в os.environ, не перетирая существующие переменные.

    Возвращает True, если файл удалось загрузить, иначе False.
    Никогда не бросает исключений: отсутствие файла/пакета и ошибки чтения
    считаются тихим no-op.
    """
    try:
        if not path or not os.path.isfile(path):
            return False
    except (TypeError, ValueError):
        return False
    try:
        import dotenv
    except Exception:
        return False
    try:
        return bool(dotenv.load_dotenv(path, override=False))
    except Exception:
        return False
