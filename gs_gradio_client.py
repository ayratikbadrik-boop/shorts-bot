# -*- coding: utf-8 -*-
"""Совместимость импорта: код перенесён в ``shorts_bot.hf.gs_gradio_client``.

Тонкий shim для старых импортов ``import gs_gradio_client`` / ``from gs_gradio_client import ...`` и
запуска ``python gs_gradio_client.py ...``. Новый код импортирует из пакета ``shorts_bot``.
"""
import sys

if __name__ == "__main__":
    import runpy

    runpy.run_module("shorts_bot.hf.gs_gradio_client", run_name="__main__", alter_sys=True)
else:
    from shorts_bot.hf import gs_gradio_client as _module

    sys.modules[__name__] = _module
