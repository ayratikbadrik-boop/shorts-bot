# -*- coding: utf-8 -*-
"""Совместимость импорта: код перенесён в ``shorts_bot.infra.gs_manifest``.

Тонкий shim для старых импортов ``import gs_manifest`` / ``from gs_manifest import ...`` и
запуска ``python gs_manifest.py ...``. Новый код импортирует из пакета ``shorts_bot``.
"""
import sys

if __name__ == "__main__":
    import runpy

    runpy.run_module("shorts_bot.infra.gs_manifest", run_name="__main__", alter_sys=True)
else:
    from shorts_bot.infra import gs_manifest as _module

    sys.modules[__name__] = _module
