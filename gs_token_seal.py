# -*- coding: utf-8 -*-
"""Совместимость импорта: код перенесён в ``shorts_bot.infra.gs_token_seal``.

Тонкий shim для старых импортов ``import gs_token_seal`` / ``from gs_token_seal import ...`` и
запуска ``python gs_token_seal.py ...``. Новый код импортирует из пакета ``shorts_bot``.
"""
import sys

if __name__ == "__main__":
    import runpy

    runpy.run_module("shorts_bot.infra.gs_token_seal", run_name="__main__", alter_sys=True)
else:
    from shorts_bot.infra import gs_token_seal as _module

    sys.modules[__name__] = _module
