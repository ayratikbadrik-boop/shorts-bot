# -*- coding: utf-8 -*-
"""Совместимость импорта: код перенесён в ``shorts_bot.media.gs_thumbnail``.

Тонкий shim для старых импортов ``import gs_thumbnail`` / ``from gs_thumbnail import ...`` и
запуска ``python gs_thumbnail.py ...``. Новый код импортирует из пакета ``shorts_bot``.
"""
import sys

if __name__ == "__main__":
    import runpy

    runpy.run_module("shorts_bot.media.gs_thumbnail", run_name="__main__", alter_sys=True)
else:
    from shorts_bot.media import gs_thumbnail as _module

    sys.modules[__name__] = _module
