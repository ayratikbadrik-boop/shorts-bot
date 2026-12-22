# -*- coding: utf-8 -*-
"""Совместимость импорта: код перенесён в ``shorts_bot.publish.gs_publish_tg``.

Тонкий shim для старых импортов ``import gs_publish_tg`` / ``from gs_publish_tg import ...`` и
запуска ``python gs_publish_tg.py ...``. Новый код импортирует из пакета ``shorts_bot``.
"""
import sys

if __name__ == "__main__":
    import runpy

    runpy.run_module("shorts_bot.publish.gs_publish_tg", run_name="__main__", alter_sys=True)
else:
    from shorts_bot.publish import gs_publish_tg as _module

    sys.modules[__name__] = _module
