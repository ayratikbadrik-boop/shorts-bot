# -*- coding: utf-8 -*-
"""Совместимость импорта: код перенесён в ``shorts_bot.hf.gs_hf_animate``.

Тонкий shim для старых импортов ``import gs_hf_animate`` / ``from gs_hf_animate import ...`` и
запуска ``python gs_hf_animate.py ...``. Новый код импортирует из пакета ``shorts_bot``.
"""
import sys

if __name__ == "__main__":
    import runpy

    runpy.run_module("shorts_bot.hf.gs_hf_animate", run_name="__main__", alter_sys=True)
else:
    from shorts_bot.hf import gs_hf_animate as _module

    sys.modules[__name__] = _module
