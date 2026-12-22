# -*- coding: utf-8 -*-
"""Совместимость импорта: код перенесён в ``shorts_bot.content.gs_styles``.

Тонкий shim для старых импортов ``import gs_styles`` / ``from gs_styles import ...`` и
запуска ``python gs_styles.py ...``. Новый код импортирует из пакета ``shorts_bot``.
"""
import sys

if __name__ == "__main__":
    import runpy

    runpy.run_module("shorts_bot.content.gs_styles", run_name="__main__", alter_sys=True)
else:
    from shorts_bot.content import gs_styles as _module

    sys.modules[__name__] = _module
