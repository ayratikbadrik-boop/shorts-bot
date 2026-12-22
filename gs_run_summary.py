# -*- coding: utf-8 -*-
"""Совместимость импорта: код перенесён в ``shorts_bot.infra.gs_run_summary``.

Тонкий shim для старых импортов ``import gs_run_summary`` / ``from gs_run_summary import ...`` и
запуска ``python gs_run_summary.py ...``. Новый код импортирует из пакета ``shorts_bot``.
"""
import sys

if __name__ == "__main__":
    import runpy

    runpy.run_module("shorts_bot.infra.gs_run_summary", run_name="__main__", alter_sys=True)
else:
    from shorts_bot.infra import gs_run_summary as _module

    sys.modules[__name__] = _module
