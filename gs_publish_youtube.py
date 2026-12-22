# -*- coding: utf-8 -*-
"""Совместимость импорта: код перенесён в ``shorts_bot.publish.gs_publish_youtube``.

Тонкий shim для старых импортов ``import gs_publish_youtube`` / ``from gs_publish_youtube import ...`` и
запуска ``python gs_publish_youtube.py ...``. Новый код импортирует из пакета ``shorts_bot``.
"""
import sys

if __name__ == "__main__":
    import runpy

    runpy.run_module("shorts_bot.publish.gs_publish_youtube", run_name="__main__", alter_sys=True)
else:
    from shorts_bot.publish import gs_publish_youtube as _module

    sys.modules[__name__] = _module
