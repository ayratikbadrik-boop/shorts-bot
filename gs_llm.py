# -*- coding: utf-8 -*-
"""Совместимость импорта: код перенесён в ``shorts_bot.content.gs_llm``.

Тонкий shim для старых импортов ``import gs_llm`` / ``from gs_llm import ...`` и
запуска ``python gs_llm.py ...``. Новый код импортирует из пакета ``shorts_bot``.
"""
import sys

if __name__ == "__main__":
    import runpy

    runpy.run_module("shorts_bot.content.gs_llm", run_name="__main__", alter_sys=True)
else:
    from shorts_bot.content import gs_llm as _module

    sys.modules[__name__] = _module
