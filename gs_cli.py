# -*- coding: utf-8 -*-
"""Совместимость импорта: код перенесён в ``shorts_bot.gs_cli``.

Тонкий shim для старых импортов ``import gs_cli`` / ``from gs_cli import ...`` и
запуска ``python gs_cli.py ...``. Новый код импортирует из пакета ``shorts_bot``.
"""
import sys

if __name__ == "__main__":
    import runpy

    runpy.run_module("shorts_bot.gs_cli", run_name="__main__", alter_sys=True)
else:
    from shorts_bot import gs_cli as _module

    sys.modules[__name__] = _module
