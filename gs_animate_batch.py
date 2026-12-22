# -*- coding: utf-8 -*-
"""Совместимость импорта: код перенесён в ``shorts_bot.media.gs_animate_batch``.

Тонкий shim для старых импортов ``import gs_animate_batch`` / ``from gs_animate_batch import ...`` и
запуска ``python gs_animate_batch.py ...``. Новый код импортирует из пакета ``shorts_bot``.
"""
import sys

if __name__ == "__main__":
    import runpy

    runpy.run_module("shorts_bot.media.gs_animate_batch", run_name="__main__", alter_sys=True)
else:
    from shorts_bot.media import gs_animate_batch as _module

    sys.modules[__name__] = _module
