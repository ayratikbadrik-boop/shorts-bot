# -*- coding: utf-8 -*-
"""Совместимость импорта: код перенесён в ``shorts_bot.infra.gs_logging``.

Тонкий shim для старых импортов ``import gs_logging`` / ``from gs_logging import ...`` и
запуска ``python gs_logging.py ...``. Новый код импортирует из пакета ``shorts_bot``.
"""
import sys

if __name__ == "__main__":
    import runpy

    runpy.run_module("shorts_bot.infra.gs_logging", run_name="__main__", alter_sys=True)
else:
    from shorts_bot.infra import gs_logging as _module

    sys.modules[__name__] = _module
