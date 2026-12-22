# -*- coding: utf-8 -*-
"""Совместимость импорта: код перенесён в ``shorts_bot.content.gs_tts``.

Тонкий shim для старых импортов ``import gs_tts`` / ``from gs_tts import ...`` и
запуска ``python gs_tts.py ...``. Новый код импортирует из пакета ``shorts_bot``.
"""
import sys

if __name__ == "__main__":
    import runpy

    runpy.run_module("shorts_bot.content.gs_tts", run_name="__main__", alter_sys=True)
else:
    from shorts_bot.content import gs_tts as _module

    sys.modules[__name__] = _module
