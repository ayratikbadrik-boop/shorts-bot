# -*- coding: utf-8 -*-
"""Совместимость импорта: код перенесён в ``shorts_bot.hf.gs_hf_common``.

Тонкий shim для старых импортов ``import gs_hf_common`` / ``from gs_hf_common import ...`` и
запуска ``python gs_hf_common.py ...``. Новый код импортирует из пакета ``shorts_bot``.
"""
import sys

if __name__ == "__main__":
    import runpy

    runpy.run_module("shorts_bot.hf.gs_hf_common", run_name="__main__", alter_sys=True)
else:
    from shorts_bot.hf import gs_hf_common as _module

    sys.modules[__name__] = _module
