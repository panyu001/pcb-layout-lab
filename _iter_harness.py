# -*- coding: utf-8 -*-
"""临时 QA 工具：启动真实 Flet 窗口、执行指定操作并截图。"""
import asyncio
import os
import sys

import flet as ft

import main

OP = sys.argv[1] if len(sys.argv) > 1 else "default"
ITER = sys.argv[2] if len(sys.argv) > 2 else "00"


def run(page: ft.Page):
    page.enable_screenshots = True
    app = main.PcbViewerApp(page)

    async def task():
        await asyncio.sleep(1.3)
        if OP == "net":
            app.chk_net_names.value = True
            app._on_option_change(None)
            app._select_net("GND")
        elif OP == "component":
            app._select_component("U1")
        elif OP == "search":
            app.search.value = "C"
            app._build_lists()
        elif OP == "zoom":
            app._zoom(1.9)
        elif OP == "tabs":
            app._switch_list("nets")
        elif OP == "standard":
            app.mode.value = "standard"
            await app._on_mode_change(None)
            await app._start_receiver()
        elif OP == "export":
            await app._on_export(None)
        elif OP in ("keyboard", "keyzoom"):
            await app._on_keyboard(ft.KeyboardEvent(
                name="on_keyboard_event", data="f", control=None,
                key="+" if OP == "keyzoom" else "f",
                shift=False, ctrl=False, alt=False, meta=False,
            ))
        elif OP == "fit":
            app._fit_and_redraw()
        elif OP == "cli":
            import easyeda_client as ec
            app.mode.value = "cli"
            await app._on_mode_change(None)
            app.cli = ec.EasyEDACli(os.path.join("_iter", "fake_cli.cmd"))
            await app._connect_cli()
        elif OP == "cli_real":
            app.mode.value = "cli"
            await app._on_mode_change(None)
            await app._connect_cli()
        elif OP == "reload_backup":
            await app._on_connect(None)
        elif OP == "final":
            app.chk_net_names.value = True
            app._on_option_change(None)
            app._select_net("GND")
            app._select_component("U1")
            app.search.value = "C"
            app._build_lists()
            app._switch_list("nets")
            app._zoom(1.15)
        elif OP == "auto":
            app.chk_auto_refresh.value = True
            app._on_auto_refresh(None)
        await asyncio.sleep(0.5)
        png = await page.take_screenshot()
        os.makedirs("_iter", exist_ok=True)
        with open(f"_iter/iter_{ITER}.png", "wb") as f:
            f.write(png)
        print(f"[{OP}] screenshot {len(png)} bytes", flush=True)
        os._exit(0)

    page.run_task(task)


ft.run(run)
