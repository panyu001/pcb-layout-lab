# -*- coding: utf-8 -*-
"""嘉立创EDA PCB 布局查看器（Flet）。

左侧：连接嘉立创EDA、读取当前 PCB、显示与筛选选项、元件/网络列表；
右侧：绘制元件封装、焊盘、走线、过孔与网络飞线，支持缩放、平移和点选。
"""

from __future__ import annotations

import asyncio
from datetime import datetime
import json
from pathlib import Path

import flet as ft

from easyeda_client import (
    EasyEDACli,
    EasyEDAError,
    list_backup_projects,
    make_demo_board,
    parse_any_json,
    read_project_backup,
    read_pro_pcb_cli,
)
from pcb_model import PcbBoard, net_color
from pcb_render import BG, RenderOptions, Viewport, fit_viewport, render_board


def _blank_png() -> bytes:
    """Image.src 不允许为空，提供有效的占位 PNG。"""
    import io
    from PIL import Image as PILImage

    buf = io.BytesIO()
    PILImage.new("RGB", (2, 2), BG).save(buf, format="PNG")
    return buf.getvalue()


class PcbViewerApp:
    def __init__(self, page: ft.Page):
        self.page = page
        self.board: PcbBoard | None = None
        self.options = RenderOptions()
        self.viewport = Viewport()
        self.render_result = None
        self.cli: EasyEDACli | None = None
        self.refresh_task: asyncio.Task | None = None
        self.last_cursor: tuple[float, float] | None = None
        self.last_read_time: str | None = None
        self.canvas_w = 960
        self.canvas_h = 640
        self.logs: list[str] = []

        self._build_ui()
        page.run_task(self._initial_load)

    # ------------------------------------------------------------------ #
    # UI 构建
    # ------------------------------------------------------------------ #

    def _build_ui(self):
        page = self.page
        page.title = "嘉立创EDA PCB 布局查看器"
        page.window.width = 1440
        page.window.height = 900
        page.window.min_width = 960
        page.window.min_height = 620
        page.padding = 0
        page.spacing = 0
        page.bgcolor = BG
        page.theme_mode = ft.ThemeMode.DARK
        page.theme = ft.Theme(color_scheme_seed="#3DD68C")
        page.on_keyboard_event = self._on_keyboard

        # 左侧控件
        self.mode = ft.Dropdown(
            label="数据来源",
            value="cli",
            color="#E6F4FA",
            options=[
                ft.DropdownOption(key="cli", text="嘉立创EDA 专业版（原生 CLI）"),
                ft.DropdownOption(key="backup", text="当前项目（本地备份，免连接）"),
                ft.DropdownOption(key="file", text="导入 PCB JSON 文件"),
                ft.DropdownOption(key="demo", text="演示数据"),
            ],
            on_select=self._on_mode_change,
        )
        self.btn_connect = ft.Button("连接嘉立创EDA", icon=ft.Icons.LINK, on_click=self._on_connect)
        self.btn_read = ft.Button("读取当前 PCB", icon=ft.Icons.REFRESH, on_click=self._on_read)
        self.btn_file = ft.OutlinedButton("选择 JSON 文件", icon=ft.Icons.FOLDER_OPEN, on_click=self._on_pick_file, visible=False)
        self.cli_path = ft.TextField(
            label="CLI 路径（可留空自动探测）", value="", color="#E6F4FA", dense=True, visible=False,
            hint_text=r"C:\Program Files\lceda-pro\lceda-pro.exe",
        )
        self.cli_session = ft.Dropdown(
            label="编辑器会话", value="", color="#E6F4FA", dense=True, visible=False, width=318,
            options=[], on_select=self._on_cli_session,
        )
        self.backup_selector = ft.Dropdown(
            label="本地备份项目", value="", color="#E6F4FA", dense=True, visible=False,
            options=[], on_select=self._on_backup_select,
        )
        self.btn_doctor = ft.OutlinedButton("检测环境", icon=ft.Icons.HEALTH_AND_SAFETY, visible=False, on_click=self._on_doctor)
        self.status = ft.Text("未连接", size=12, color="#FFA94D", selectable=True)
        self.hint = ft.Text(
            "直接调用嘉立创EDA 专业版自带的 CLI：点击「连接 CLI」即可读取当前 PCB 并更新元器件信息。",
            size=11, color="#8FA4B8", selectable=True,
        )

        self.chk_components = ft.Checkbox(label="元件封装", value=True, on_change=self._on_option_change)
        self.chk_pads = ft.Checkbox(label="焊盘/过孔", value=True, on_change=self._on_option_change)
        self.chk_tracks = ft.Checkbox(label="已布走线", value=True, on_change=self._on_option_change)
        self.chk_ratsnest = ft.Checkbox(label="网络飞线", value=True, on_change=self._on_option_change)
        self.chk_designators = ft.Checkbox(label="元件位号", value=True, on_change=self._on_option_change)
        self.chk_net_names = ft.Checkbox(label="网络名", value=False, on_change=self._on_option_change)
        self.chk_grid = ft.Checkbox(label="网格", value=True, on_change=self._on_option_change)
        self.chk_auto_refresh = ft.Checkbox(label="自动刷新(3s)", value=False, on_change=self._on_auto_refresh)
        self.net_filter = ft.Dropdown(
            label="高亮网络",
            value="",
            color="#E6F4FA",
            options=[ft.DropdownOption(key="", text="全部网络")],
            on_select=self._on_net_filter,
        )
        self.btn_fit = ft.OutlinedButton("适应窗口", on_click=lambda e: self._fit_and_redraw())
        self.btn_zoom_in = ft.IconButton(icon=ft.Icons.ZOOM_IN, tooltip="放大", on_click=lambda e: self._zoom(1.25))
        self.btn_zoom_out = ft.IconButton(icon=ft.Icons.ZOOM_OUT, tooltip="缩小", on_click=lambda e: self._zoom(0.8))
        self.zoom_text = ft.Text("100%", size=11, color="#8FA4B8")

        self.search = ft.TextField(
            label="筛选位号 / 封装", color="#E6F4FA", dense=True, on_change=lambda e: self._build_lists(),
        )
        self.component_list = ft.Column(scroll=ft.ScrollMode.ADAPTIVE, spacing=2)
        self.net_list = ft.Column(scroll=ft.ScrollMode.ADAPTIVE, spacing=2)
        self.list_container = ft.Container(self.component_list, height=270, padding=4)
        self.tab_components = ft.TextButton("元件", on_click=lambda e: self._switch_list("components"))
        self.tab_nets = ft.TextButton("网络", on_click=lambda e: self._switch_list("nets"))
        self.log_text = ft.Text("", size=10, color="#7E93A8", selectable=True, font_family="Consolas")

        left = ft.Container(
            width=370,
            bgcolor="#141B24",
            padding=14,
            content=ft.Column(
                scroll=ft.ScrollMode.ADAPTIVE,
                spacing=12,
                controls=[
                    ft.Text("嘉立创EDA PCB 布局查看器", size=19, weight=ft.FontWeight.BOLD, color="#E6F4F1"),
                    self._card("1. 连接嘉立创EDA", [
                        self.mode,
                        ft.Row([self.btn_connect, self.btn_read], spacing=8),
                        self.btn_file,
                        self.cli_path,
                        self.cli_session,
                        self.btn_doctor,
                        self.backup_selector,
                        self.status,
                        self.hint,
                    ]),
                    self._card("2. 显示选项", [
                        ft.Row(
                            wrap=True, spacing=4, run_spacing=2,
                            controls=[
                                self.chk_components, self.chk_pads, self.chk_tracks,
                                self.chk_ratsnest, self.chk_designators, self.chk_net_names,
                                self.chk_grid, self.chk_auto_refresh,
                            ],
                        ),
                        self.net_filter,
                        ft.Row([self.btn_fit, self.btn_zoom_out, self.btn_zoom_in, self.zoom_text],
                               alignment=ft.MainAxisAlignment.SPACE_BETWEEN),
                    ]),
                    self._card("3. 元件与网络", [
                        self.search,
                        ft.Row([self.tab_components, self.tab_nets], spacing=4),
                        self.list_container,
                    ]),
                    self._card("日志", [self.log_text]),
                ],
            ),
        )

        # 右侧显示框
        self.display_title = ft.Text("PCB 布局显示", size=16, weight=ft.FontWeight.W_600, color="#E6F4F1")
        self.display_info = ft.Text("等待数据...", size=11, color="#8FA4B8")
        self.selection_info = ft.Text("", size=11, color="#FFE066")
        self.cursor_info = ft.Text("X --, Y -- mm", size=11, color="#8FA4B8")
        self.btn_export = ft.IconButton(
            icon=ft.Icons.DOWNLOAD, tooltip="导出布局 PNG", on_click=self._on_export,
        )
        self.image = ft.Image(src=_blank_png(), fit=ft.BoxFit.FILL)
        self.canvas = ft.Container(
            expand=True,
            bgcolor=BG,
            alignment=ft.Alignment.CENTER,
            on_size_change=self._on_canvas_resize,
            content=ft.GestureDetector(
                content=self.image,
                on_scroll=self._on_scroll,
                on_pan_update=self._on_pan,
                on_tap=self._on_tap,
                on_hover=self._on_hover,
                mouse_cursor=ft.MouseCursor.PRECISE,
            ),
        )
        # FilePicker 属于 Service，实例化后自动注册，不能放入 overlay
        self.picker = ft.FilePicker()

        right = ft.Container(
            expand=True,
            bgcolor=BG,
            padding=10,
            content=ft.Column(
                spacing=8,
                controls=[
                    ft.Row(
                        [self.display_title, self.display_info, self.selection_info, self.btn_export],
                        alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                    ft.Container(self.canvas, border=self._border("#253547"), border_radius=8, expand=True),
                    ft.Row([
                        ft.Text(
                            "滚轮缩放 · 拖动平移 · 点击元件/焊盘高亮 · F 适应窗口 · +/- 缩放 · Esc 取消高亮 | 虚线=飞线 实线=走线",
                            size=11, color="#6F869C",
                        ),
                        self.cursor_info,
                    ], alignment=ft.MainAxisAlignment.SPACE_BETWEEN),
                ],
            ),
        )

        self._apply_mode_ui(self.mode.value or "cli")
        page.add(ft.Row(expand=True, spacing=0, controls=[left, right]))

    @staticmethod
    def _border(color: str, width: int = 1) -> ft.Border:
        side = ft.BorderSide(width, color)
        return ft.Border(top=side, right=side, bottom=side, left=side)

    def _card(self, title: str, controls: list) -> ft.Container:
        return ft.Container(
            bgcolor="#1B2430",
            border=self._border("#2A394B"),
            border_radius=10,
            padding=12,
            content=ft.Column(spacing=8, controls=[ft.Text(title, size=13, weight=ft.FontWeight.W_600, color="#7EE2B8"), *controls]),
        )

    # ------------------------------------------------------------------ #
    # 数据加载与绘制
    # ------------------------------------------------------------------ #

    def _on_option_change(self, e):
        """将左侧复选框状态同步到渲染选项并立即重绘。"""
        self.options.show_components = self.chk_components.value
        self.options.show_pads = self.chk_pads.value
        self.options.show_tracks = self.chk_tracks.value
        self.options.show_ratsnest = self.chk_ratsnest.value
        self.options.show_designators = self.chk_designators.value
        self.options.show_net_names = self.chk_net_names.value
        self.options.show_grid = self.chk_grid.value
        self._redraw()

    @staticmethod
    def _safe_update(control: ft.BaseControl | None = None):
        """控件尚未挂载时忽略更新，避免首帧时序异常。"""
        if control is None:
            return
        try:
            control.update()
        except RuntimeError:
            pass

    def _log(self, msg: str):
        self.logs.append(msg)
        self.logs = self.logs[-5:]
        self.log_text.value = "\n".join(self.logs)
        self._safe_update(self.log_text)

    def _set_status(self, msg: str, color: str = "#8FA4B8"):
        self.status.value = msg
        self.status.color = color
        self._safe_update(self.status)

    def _load_board(self, board: PcbBoard, message: str = ""):
        self.board = board
        self.options.selected_component = ""
        self.options.highlight_net = ""
        self.net_filter.value = ""
        self.net_filter.options = [
            ft.DropdownOption(key="", text="全部网络"),
            *[ft.DropdownOption(key=n, text=f"{n}  ({len([p for p in board.pads if p.net == n])} 焊盘)") for n in board.nets[:300]],
        ]
        self._safe_update(self.net_filter)
        self.display_title.value = f"{board.project} / {board.name}"
        self.display_info.value = (
            f"元件 {len(board.components)}  ·  焊盘 {len(board.pads)}  ·  "
            f"网络 {len(board.nets)}  ·  走线 {len(board.tracks)}  ·  来源 {board.source}"
        )
        self._safe_update(self.display_title)
        self._safe_update(self.display_info)
        self._build_lists()
        self.fit_viewport()
        self._redraw()
        if message:
            self._log(message)
        self.last_read_time = datetime.now().strftime("%H:%M:%S")
        self._set_status(
            f"{self.last_read_time} 已加载：{board.name}（{board.source}）", "#69DB7C"
        )

    def _update_board_preserve_view(self, board: PcbBoard):
        """自动刷新时保留当前缩放、平移与高亮状态。"""
        self.board = board
        self.display_title.value = f"{board.project} / {board.name}"
        self.display_info.value = (
            f"元件 {len(board.components)}  ·  焊盘 {len(board.pads)}  ·  "
            f"网络 {len(board.nets)}  ·  走线 {len(board.tracks)}  ·  来源 {board.source}"
        )
        self._safe_update(self.display_title)
        self._safe_update(self.display_info)
        self._build_lists()
        self._redraw()
        self.last_read_time = datetime.now().strftime("%H:%M:%S")
        self._set_status(
            f"最后读取 {self.last_read_time} · {len(board.components)} 元件 · {board.source}",
            "#69DB7C",
        )

    def _build_lists(self):
        board = self.board
        if board is None:
            return
        keyword = (self.search.value or "").strip().lower()
        self.component_list.controls.clear()
        for c in board.components:
            if keyword and keyword not in f"{c.designator} {c.footprint} {c.name}".lower():
                continue
            info = (
                f"{c.designator}  {c.footprint or c.name}    X {c.x:.2f}  Y {c.y:.2f} mm    "
                f"{c.width:.2f} × {c.height:.2f} mm    θ {c.rotation:.0f}°"
            )
            self.component_list.controls.append(
                ft.Container(
                    padding=ft.Padding(left=6, top=4, right=6, bottom=4),
                    border_radius=4,
                    bgcolor="#2C3A20" if c.designator == self.options.selected_component else None,
                    on_click=lambda e, name=c.designator: self._select_component(name),
                    content=ft.Text(info, size=11, color="#DCE8F2", selectable=True),
                )
            )
        self.net_list.controls.clear()
        for n in board.nets:
            if keyword and keyword not in n.lower():
                continue
            pads = [p for p in board.pads if p.net == n]
            info = f"{n}    {len(pads)} 焊盘"
            self.net_list.controls.append(
                ft.Container(
                    padding=ft.Padding(left=6, top=4, right=6, bottom=4),
                    border_radius=4,
                    on_click=lambda e, net=n: self._select_net(net),
                    content=ft.Row([
                        ft.Container(width=10, height=10, bgcolor=net_color(n), border_radius=5),
                        ft.Text(info, size=11, color="#DCE8F2", selectable=True),
                    ], spacing=8),
                )
            )
        self._safe_update(self.component_list)
        self._safe_update(self.net_list)

    def fit_viewport(self):
        if self.board is None:
            return
        self.viewport = fit_viewport(self.board, self.canvas_w, self.canvas_h)
        self._update_zoom_label()

    def _update_zoom_label(self):
        self.zoom_text.value = f"{self.viewport.scale:.1f} px/mm"
        self._safe_update(self.zoom_text)

    def _redraw(self):
        if self.board is None:
            return
        self.render_result = render_board(
            self.board, self.canvas_w, self.canvas_h, self.viewport, self.options,
        )
        self.image.src = self.render_result.png
        self.image.width = self.canvas_w
        self.image.height = self.canvas_h
        self._safe_update(self.image)

    def _fit_and_redraw(self):
        self.fit_viewport()
        self._redraw()

    def _zoom(self, factor: float, anchor: tuple[float, float] | None = None):
        if self.board is None:
            return
        w, h = self.canvas_w, self.canvas_h
        ax, ay = anchor or (w / 2, h / 2)
        wx, wy = self.viewport.to_world(ax, ay, w, h)
        self.viewport.scale = max(0.3, min(300.0, self.viewport.scale * factor))
        self.viewport.cx = wx - (ax - w / 2) / self.viewport.scale
        self.viewport.cy = wy - (ay - h / 2) / self.viewport.scale
        self._update_zoom_label()
        self._redraw()

    def _switch_list(self, tab: str):
        self.list_container.content = self.component_list if tab == "components" else self.net_list
        self.tab_components.style = ft.ButtonStyle(
            color=ft.Colors.PRIMARY if tab == "components" else None
        )
        self.tab_nets.style = ft.ButtonStyle(
            color=ft.Colors.PRIMARY if tab == "nets" else None
        )
        self._safe_update(self.list_container)
        self._safe_update(self.tab_components)
        self._safe_update(self.tab_nets)

    def _select_component(self, name: str):
        self.options.selected_component = "" if self.options.selected_component == name else name
        self.selection_info.value = ""
        if self.options.selected_component and self.board:
            c = next((x for x in self.board.components if x.designator == name), None)
            if c:
                self.selection_info.value = (
                    f"选中 {c.designator} ({c.footprint or c.name})："
                    f"X={c.x:.2f}, Y={c.y:.2f} mm，{c.width:.2f}×{c.height:.2f} mm"
                )
        self._safe_update(self.selection_info)
        self._build_lists()
        self._redraw()

    def _select_net(self, net: str):
        self.options.highlight_net = "" if self.options.highlight_net == net else net
        self.net_filter.value = self.options.highlight_net
        self._safe_update(self.net_filter)
        self._redraw()

    # ------------------------------------------------------------------ #
    # 事件处理
    # ------------------------------------------------------------------ #

    async def _initial_load(self):
        # 等待首帧控件挂载完成再更新，避免 update() 时序问题
        await asyncio.sleep(0.2)
        if self.mode.value == "cli":
            await self._connect_cli()
            if self.board is not None:
                return
        elif self.mode.value == "backup":
            await self._read_backup()
            if self.board is not None:
                return
        self._load_board(
            make_demo_board(),
            "已载入演示板，可在左上角选择「嘉立创EDA 专业版（原生 CLI）」连接客户端",
        )

    async def _on_keyboard(self, e: ft.KeyboardEvent):
        key = (e.key or "").lower()
        if key == "f":
            self._fit_and_redraw()
        elif key in ("+", "="):
            self._zoom(1.25)
        elif key == "-":
            self._zoom(0.8)
        elif key == "escape":
            self.options.highlight_net = ""
            self.net_filter.value = ""
            self._safe_update(self.net_filter)
            self._redraw()

    def _on_canvas_resize(self, e):
        w = int(e.width or 0) - 2
        h = int(e.height or 0) - 2
        if w < 100 or h < 100 or (w == self.canvas_w and h == self.canvas_h):
            return
        first = self.render_result is None
        self.canvas_w, self.canvas_h = w, h
        if first:
            self.fit_viewport()
        self._redraw()

    def _on_scroll(self, e: ft.ScrollEvent):
        if not e.scroll_delta.y:
            return
        factor = 1.15 if e.scroll_delta.y < 0 else 1 / 1.15
        self._zoom(factor, (e.local_position.x, e.local_position.y))

    def _on_pan(self, e: ft.DragUpdateEvent):
        if not e.local_delta:
            return
        self.viewport.cx -= e.local_delta.x / self.viewport.scale
        self.viewport.cy -= e.local_delta.y / self.viewport.scale
        self._redraw()

    def _on_tap(self, e: ft.TapEvent):
        if self.render_result is None:
            return
        sx, sy = e.local_position.x, e.local_position.y
        name = self.render_result.hit_component(sx, sy)
        if name:
            self._select_component(name)
            return
        net = self.render_result.hit_net(sx, sy)
        if net:
            self._select_net(net)

    def _on_hover(self, e: ft.PointerEvent):
        if self.render_result is None:
            return
        x, y = self.render_result.viewport.to_world(
            e.local_position.x, e.local_position.y, self.canvas_w, self.canvas_h
        )
        pos = (round(x, 1), round(y, 1))
        if pos == self.last_cursor:
            return
        self.last_cursor = pos
        self.cursor_info.value = f"X {pos[0]:.1f}, Y {pos[1]:.1f} mm"
        self._safe_update(self.cursor_info)

    def _on_net_filter(self, e):
        self.options.highlight_net = self.net_filter.value or ""
        self._redraw()

    async def _on_mode_change(self, e):
        mode = self.mode.value
        self._apply_mode_ui(mode)
        for c in (self.btn_connect, self.btn_read, self.btn_file, self.chk_auto_refresh,
                  self.hint, self.cli_path, self.cli_session, self.btn_doctor,
                  self.backup_selector, self.mode):
            self._safe_update(c)
        if mode == "backup":
            await self._read_backup()
        elif mode == "cli":
            await self._connect_cli()
        elif mode == "demo":
            self._load_board(make_demo_board(), "已载入演示板")

    def _apply_mode_ui(self, mode: str):
        """根据数据来源模式切换控件可见性与提示文案（不触发 update）。"""
        self.cli_path.visible = mode == "cli"
        self.cli_session.visible = mode == "cli"
        self.btn_doctor.visible = mode == "cli"
        self.backup_selector.visible = mode == "backup"
        # 仅 CLI 模式支持轮询刷新
        if mode != "cli" and self.chk_auto_refresh.value:
            self.chk_auto_refresh.value = False
            if self.refresh_task and not self.refresh_task.done():
                self.refresh_task.cancel()
            self.refresh_task = None
        self.chk_auto_refresh.disabled = mode != "cli"
        if mode == "backup":
            self.btn_connect.visible = True
            self.btn_connect.content = "读取最新备份"
            self.btn_read.visible = False
            self.btn_file.visible = False
            self.hint.value = (
                "直接读取嘉立创EDA 专业版在本机保存的在线项目备份（online-projects-backup），"
                "默认取最近修改的项目，点击即可查看当前 PCB 布局与网络。"
            )
        elif mode == "cli":
            self.btn_connect.visible = True
            self.btn_connect.content = "连接 CLI"
            self.btn_read.visible = True
            self.btn_file.visible = False
            self.hint.value = (
                "直接调用嘉立创EDA 专业版自带的 lceda-pro / easyeda-pro 命令行："
                "点击「连接 CLI」自动检测环境并读取当前 PCB，更新元件与网络信息。客户端需处于运行状态。"
            )
        elif mode == "file":
            self.btn_connect.visible = False
            self.btn_read.visible = False
            self.btn_file.visible = True
            self.hint.value = "支持导入嘉立创EDA 专业版 JSON 数据。"
        else:
            self.btn_connect.visible = False
            self.btn_read.visible = False
            self.btn_file.visible = False
            self.hint.value = "演示数据，无需连接嘉立创EDA。"

    def _on_auto_refresh(self, e):
        if self.chk_auto_refresh.value:
            if self.refresh_task is None or self.refresh_task.done():
                self.refresh_task = self.page.run_task(self._auto_refresh_loop)
            self._log("已开启自动刷新（每 3 秒）")
        else:
            if self.refresh_task and not self.refresh_task.done():
                self.refresh_task.cancel()
            self.refresh_task = None
            self._log("已关闭自动刷新")

    async def _auto_refresh_loop(self):
        try:
            while self.chk_auto_refresh.value:
                await asyncio.sleep(3.0)
                if self.mode.value != "cli" or self.cli is None:
                    continue
                try:
                    board = await asyncio.to_thread(
                        read_pro_pcb_cli, self.cli, self.cli_session.value or None
                    )
                    self._update_board_preserve_view(board)
                except Exception as exc:  # noqa: BLE001
                    self._log(f"自动刷新失败：{exc}")
        except asyncio.CancelledError:
            pass

    async def _on_connect(self, e):
        mode = self.mode.value
        if mode == "backup":
            await self._read_backup()
        elif mode == "cli":
            await self._connect_cli()
        elif mode == "demo":
            self._load_board(make_demo_board(), "已载入演示板")

    async def _connect_cli(self):
        """连接本机嘉立创EDA 原生 CLI（easyeda-pro / lceda-pro）。"""
        self._set_status("正在探测嘉立创EDA 命令行...", "#FFD166")
        try:
            cli = self.cli
            if cli is None:
                path = (self.cli_path.value or "").strip()
                cli = EasyEDACli.detect() if not path else EasyEDACli(path)
                if cli is None and path:
                    raise EasyEDAError(f"找不到 CLI：{path}")
                if cli is None:
                    raise EasyEDAError(
                        "未检测到 easyeda-pro / lceda-pro，请安装嘉立创EDA 专业版 4.1.70 以上版本，"
                        "或在左侧手动填写 CLI 路径"
                    )
                self.cli = cli
                if not cli.exe_path and not cli.node_cli:
                    raise EasyEDAError("未找到客户端内置的 CLI 运行时")
            if cli.exe_path and not self.cli_path.value:
                self.cli_path.value = cli.exe_path
                self._safe_update(self.cli_path)
            self._set_status("正在检测 CLI 环境...", "#FFD166")
            health = await asyncio.to_thread(cli.doctor)
            connected = bool(health.get("connected"))
            endpoint = health.get("endpoint") or "未知"
            version = health.get("bridgeVersion") or "-"
            self._log(f"CLI doctor：endpoint={endpoint} connected={connected} version={version}")
            sessions = await asyncio.to_thread(cli.session_list)
            self.cli_session.options = [
                ft.DropdownOption(
                    key=s["sessionId"],
                    text=f"{s.get('title') or s['sessionId'][:8]} · {s.get('origin', '?')}",
                )
                for s in sessions
            ]
            user_session = next((s for s in sessions if s.get("origin") == "user"), None)
            self.cli_session.value = (user_session or sessions[0])["sessionId"] if sessions else ""
            self.cli_session.visible = True
            self._safe_update(self.cli_session)
            if connected and sessions:
                self._set_status(
                    f"CLI 已连接（{endpoint}）· 会话 {len(sessions)} 个", "#69DB7C"
                )
                await self._on_read(None)
            elif connected:
                self._set_status(f"CLI 已连接（{endpoint}），但没有打开的编辑器会话", "#FFA94D")
                await self._read_backup(fallback="CLI 无会话，已读取本地项目备份")
            else:
                self._log(f"CLI doctor：endpoint={endpoint} 未连接，尝试本地项目备份")
                await self._read_backup(fallback="CLI 未连接到编辑器，已改读本地项目备份")
        except EasyEDAError as exc:
            self._log(f"CLI 连接失败：{exc}")
            await self._read_backup(fallback=f"CLI 连接失败（{exc}），已改读本地项目备份")

    async def _on_doctor(self, e):
        if self.cli is None:
            self.cli = EasyEDACli.detect()
        if self.cli is None:
            self._set_status("未检测到嘉立创EDA CLI", "#FF6B6B")
            return
        try:
            health = await asyncio.to_thread(self.cli.doctor)
            self._set_status(
                f"doctor：endpoint={health.get('endpoint')} connected={health.get('connected')} "
                f"version={health.get('bridgeVersion') or '-'}",
                "#69DB7C" if health.get("connected") else "#FFA94D",
            )
            self._log(f"CLI doctor：{health}")
        except EasyEDAError as exc:
            self._set_status(f"doctor 失败：{exc}", "#FF6B6B")

    async def _on_cli_session(self, e):
        self._log(f"已选择会话 {self.cli_session.value}")

    async def _on_read(self, e):
        if self.mode.value == "backup":
            await self._read_backup()
        elif self.mode.value == "cli":
            await self._read_via_cli()

    async def _read_via_cli(self):
        """通过原生 CLI 读取当前 PCB；连不上时自动改读本地项目备份。"""
        if self.cli is None:
            self.cli = EasyEDACli.detect()
        if self.cli is None:
            await self._read_backup(fallback="未检测到嘉立创EDA CLI，已改读本地项目备份")
            return
        self._set_status("正在通过 CLI 读取当前 PCB...", "#FFD166")
        try:
            board = await asyncio.to_thread(
                read_pro_pcb_cli, self.cli, self.cli_session.value or None
            )
            self._load_board(board, f"CLI 读取完成：{len(board.components)} 个元件，{len(board.nets)} 个网络")
        except EasyEDAError as exc:
            self._log(f"CLI 读取失败：{exc}")
            await self._read_backup(fallback="CLI 读取失败，已改读本地项目备份")
        except Exception as exc:  # noqa: BLE001
            self._log(f"CLI 解析失败：{exc}")
            await self._read_backup(fallback="CLI 解析失败，已改读本地项目备份")

    async def _read_backup(self, fallback: str = ""):
        """读取嘉立创EDA 本地项目备份（默认最新修改的项目）。"""
        self._set_status("正在读取本地项目备份...", "#FFD166")
        try:
            entries = list_backup_projects()
            if not entries:
                raise EasyEDAError(
                    "未找到嘉立创EDA 本地项目备份（Documents\\LCEDA-Pro\\online-projects-backup）"
                )
            self.backup_selector.options = [
                ft.DropdownOption(key=e["project"], text=f"{e['project']}  ·  {e['time']}")
                for e in entries
            ]
            selected = self.backup_selector.value or entries[0]["project"]
            entry = next((e for e in entries if e["project"] == selected), entries[0])
            self.backup_selector.value = entry["project"]
            self._safe_update(self.backup_selector)
            board, info = read_project_backup(entry["latest"], project=entry["project"])
            board.source = f"本地项目备份 {entry['time']}"
            if info.get("pcbs") and len(info["pcbs"]) > 1:
                self._log("该项目包含多个 PCB：" + "、".join(
                    f"{p['title']}({p['records']}条)" for p in info["pcbs"]
                ) + f"，已显示数据最多的 {board.name}")
            prefix = f"{fallback}；" if fallback else ""
            self._load_board(
                board,
                f"{prefix}本地备份 {entry['time']}：{len(board.components)} 个元件，{len(board.nets)} 个网络",
            )
            if fallback:
                self._set_status(f"{fallback} · {board.name}（{entry['time']}）", "#FFA94D")
        except EasyEDAError as exc:
            self._set_status(f"读取本地备份失败：{exc}", "#FF6B6B")
            self._log(f"读取本地备份失败：{exc}")
        except Exception as exc:  # noqa: BLE001
            self._set_status(f"解析本地备份失败：{exc}", "#FF6B6B")
            self._log(f"解析本地备份失败：{exc}")

    async def _on_backup_select(self, e):
        await self._read_backup()

    async def _on_pick_file(self, e):
        files = await self.picker.pick_files(
            dialog_title="选择嘉立创EDA PCB JSON",
            allowed_extensions=["json", "txt"],
        )
        if not files:
            return
        try:
            with Path(files[0].path).open("r", encoding="utf-8") as f:
                data = json.load(f)
            board = parse_any_json(data)
            self._load_board(board, f"已导入 {files[0].name}")
        except Exception as exc:  # noqa: BLE001
            self._set_status(f"导入失败：{exc}", "#FF6B6B")
            self._log(f"导入失败：{exc}")

    async def _on_export(self, e):
        if self.render_result is None:
            return
        name = (self.board.name if self.board else "pcb").replace("/", "_")
        path = await self.picker.save_file(
            dialog_title="保存 PCB 布局 PNG",
            file_name=f"{name}_layout.png",
            allowed_extensions=["png"],
            src_bytes=self.render_result.png,
        )
        if path:
            self._log(f"已导出布局 PNG：{path}")

def main(page: ft.Page):
    PcbViewerApp(page)


if __name__ == "__main__":
    ft.run(main)
