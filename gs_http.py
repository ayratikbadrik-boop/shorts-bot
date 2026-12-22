# -*- coding: utf-8 -*-
"""Совместимость импорта: код перенесён в ``shorts_bot.infra.gs_http``.

Тонкий shim для старых импортов ``import gs_http`` / ``from gs_http import ...`` и
запуска ``python gs_http.py ...``. Новый код импортирует из пакета ``shorts_bot``.
"""
import sys

if __name__ == "__main__":
    import runpy

    runpy.run_module("shorts_bot.infra.gs_http", run_name="__main__", alter_sys=True)
else:
    from shorts_bot.infra import gs_http as _module

    sys.modules[__name__] = _module
