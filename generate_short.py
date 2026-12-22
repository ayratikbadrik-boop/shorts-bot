# -*- coding: utf-8 -*-
"""Тонкая точка входа CLI генератора shorts-bot.

Всё тело оркестратора (стадии, пайплайн, публикация) живёт в
``shorts_bot.pipeline``. В корне остаётся только запуск:

    python generate_short.py [аргументы]

Тяжёлые зависимости (подсистемы рендера) импортируются лениво:
``--help`` и ``--check-config`` обслуживает ``shorts_bot.gs_cli`` до импорта
``shorts_bot.pipeline`` — поведение и коды возврата прежние.
"""
import sys

from shorts_bot import gs_cli

if __name__ == "__main__":
    sys.exit(gs_cli.main(sys.argv[1:]))
