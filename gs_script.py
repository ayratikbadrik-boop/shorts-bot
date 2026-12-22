# -*- coding: utf-8 -*-
"""Совместимость импорта: код перенесён в ``shorts_bot.content.gs_script``.

Тонкий shim для старых импортов ``import gs_script`` / ``from gs_script import ...`` и
запуска ``python gs_script.py ...``. Новый код импортирует из пакета ``shorts_bot``.
"""
import sys

if __name__ == "__main__":
    import runpy

    runpy.run_module("shorts_bot.content.gs_script", run_name="__main__", alter_sys=True)
else:
    from shorts_bot.content import gs_script as _module

    sys.modules[__name__] = _module
