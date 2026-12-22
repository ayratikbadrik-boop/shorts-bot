# -*- coding: utf-8 -*-
"""Совместимость импорта: код перенесён в ``shorts_bot.qa.gs_qa``.

Тонкий shim для старых импортов ``import gs_qa`` / ``from gs_qa import ...`` и
запуска ``python gs_qa.py ...``. Новый код импортирует из пакета ``shorts_bot``.
"""
import sys

if __name__ == "__main__":
    import runpy

    runpy.run_module("shorts_bot.qa.gs_qa", run_name="__main__", alter_sys=True)
else:
    from shorts_bot.qa import gs_qa as _module

    sys.modules[__name__] = _module
