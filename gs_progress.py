# -*- coding: utf-8 -*-
"""Совместимость импорта: код перенесён в ``shorts_bot.infra.gs_progress``.

Тонкий shim для старых импортов ``import gs_progress`` / ``from gs_progress import ...`` и
запуска ``python gs_progress.py ...``. Новый код импортирует из пакета ``shorts_bot``.
"""
import sys

if __name__ == "__main__":
    import runpy

    runpy.run_module("shorts_bot.infra.gs_progress", run_name="__main__", alter_sys=True)
else:
    from shorts_bot.infra import gs_progress as _module

    sys.modules[__name__] = _module
