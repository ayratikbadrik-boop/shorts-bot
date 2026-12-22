# -*- coding: utf-8 -*-
"""CLI генератора shorts-bot: разбор аргументов, --help, --check-config.

Модуль не импортирует ``shorts_bot.pipeline`` (и его тяжёлые зависимости):
парсер и проверка конфигурации доступны отдельно. Запуск генератора
выполняется через переданный runner (``shorts_bot.pipeline.main``) или
отложенным импортом только для реального запуска.
"""
from __future__ import annotations

import argparse
import sys

from shorts_bot.infra.gs_config_check import check_config, format_report

DESCRIPTION = (
    "Генератор коротких вертикальных роликов (Shorts):\n"
    "тема -> сценарий -> кадры -> анимация -> озвучка -> рендер -> публикация на площадки из PLATFORMS.\n"
    "\n"
    "Без флагов запускает полный прогон с публикацией. Конфигурация читается из окружения и .env;\n"
    "перед запуском она проверяется: при ошибках генератор печатает «Конфигурация: ...» и выходит\n"
    "с кодом 2, ничего не создавая (ни runs/, ни стадий). Предупреждения пишутся в лог."
)

EPILOG = (
    "Примеры:\n"
    "  python generate_short.py                        полный прогон с публикацией\n"
    "  python generate_short.py --dry-run              полный прогон без публикации\n"
    "  python generate_short.py --stage script         только сценарий (останов после него)\n"
    "  python generate_short.py --stage publish --run-id 20260101-120000-tema\n"
    "                                                  публикация готового прогона из runs/<id>\n"
    "  python generate_short.py --stage publish --run-dir runs/20260101-120000-tema\n"
    "                                                  то же, но папка прогона указана явно\n"
    "  python generate_short.py --check-config         проверить конфигурацию и выйти\n"
    "                                                  (0 — ошибок нет, 1 — есть ошибки; без секретов)\n"
    "\n"
    "Коды возврата: 0 — успех; 1 — ошибка генерации/публикации (или --check-config нашёл ошибки);\n"
    "2 — конфигурация с ошибками (запуск не выполнялся)."
)


def build_parser() -> argparse.ArgumentParser:
    """Парсер аргументов командной строки generate_short.py."""
    parser = argparse.ArgumentParser(
        prog="generate_short.py",
        description=DESCRIPTION,
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="без публикации",
    )
    parser.add_argument(
        "--stage",
        default="all",
        choices=["all", "script", "publish"],
        help=(
            "all — полный прогон (по умолчанию); script — останов после сценария; "
            "publish — только публикация из runs/<run_id>/manifest.json без "
            "генерации и рендера (--run-id <id>, иначе самый свежий прогон)"
        ),
    )
    parser.add_argument(
        "--run-id",
        default=None,
        help="run_id (runs/<id>) для --stage publish; по умолчанию самый свежий runs/* с manifest.json",
    )
    parser.add_argument(
        "--run-dir",
        dest="run_dir",
        default=None,
        help="папка прогона для --stage publish (приоритет над --run-id)",
    )
    parser.add_argument(
        "--check-config",
        action="store_true",
        help=(
            "проверить конфигурацию и выйти: отчёт о заполненных настройках и проблемах "
            "в stdout (значения секретов не выводятся); код 0 — ошибок нет, 1 — есть ошибки; "
            "генерация, публикация и запись runs/ не выполняются"
        ),
    )
    return parser


def run_config_check(env=None, stream=None) -> int:
    """Напечатать отчёт о конфигурации. Возвращает 1, если есть ошибки, иначе 0."""
    errors, warnings = check_config(env)
    report = format_report(env, errors=errors, warnings=warnings)
    print(report, file=sys.stdout if stream is None else stream)
    return 1 if errors else 0


def main(argv=None, *, runner=None) -> int:
    """Точка входа CLI. runner — функция запуска генератора (shorts_bot.pipeline.main)."""
    args = build_parser().parse_args(argv)
    if args.check_config:
        return run_config_check()
    if runner is None:
        from shorts_bot.pipeline import main as runner
    return runner(
        dry_run=args.dry_run,
        stage=args.stage,
        run_id=args.run_id,
        run_dir_path=args.run_dir,
    )
