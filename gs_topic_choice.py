# -*- coding: utf-8 -*-
"""Совместимость импорта: код перенесён в ``shorts_bot.content.gs_topic_choice``.

Тонкий shim для старых импортов ``import gs_topic_choice`` / ``from gs_topic_choice import ...`` и
запуска ``python gs_topic_choice.py ...``. Новый код импортирует из пакета ``shorts_bot``.
"""
import sys

if __name__ == "__main__":
    import runpy

    runpy.run_module("shorts_bot.content.gs_topic_choice", run_name="__main__", alter_sys=True)
else:
    from shorts_bot.content import gs_topic_choice as _module

    sys.modules[__name__] = _module
