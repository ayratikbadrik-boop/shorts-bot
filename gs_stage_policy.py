# -*- coding: utf-8 -*-
"""Совместимость импорта: код перенесён в ``shorts_bot.infra.gs_stage_policy``.

Тонкий shim для старых импортов ``import gs_stage_policy`` / ``from gs_stage_policy import ...`` и
запуска ``python gs_stage_policy.py ...``. Новый код импортирует из пакета ``shorts_bot``.
"""
import sys

if __name__ == "__main__":
    import runpy

    runpy.run_module("shorts_bot.infra.gs_stage_policy", run_name="__main__", alter_sys=True)
else:
    from shorts_bot.infra import gs_stage_policy as _module

    sys.modules[__name__] = _module
