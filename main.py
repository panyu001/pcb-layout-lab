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
import time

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
from middleware import export_project
from pcb_model import PcbBoard, net_color, rotate_component_90, update_component_bbox
from pcb_render import BG, RenderOptions, Viewport, fit_viewport, render_board, render_component_sprite
from constraints import LayoutConstraints, default_constraints, load_constraints
from metrics import compute_metrics
from proposal import Proposal, draw_proposal_overlay, validate_proposal
from routing_preview import simulate_routing
from scoring import score_layout
from storage import VersionStore
from schematic_grouping import (
    ComponentGroup,
    ProjectInfo,
    SchematicPage,
    analyze_schematic,
    read_project_info,
    render_schematic_page,
)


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
        self.proposal_preview: Proposal | None = None
        self.proposal_invalid: set[str] = set()
        self.proposal_name = ""
        self.constraints_override: LayoutConstraints | None = None
        self.constraints_board_uuid = ""
        self.constraints_source = "默认（自动锁定连接器）"
        self.version_store = VersionStore()
        self.version_records = []
        self.current_score: dict | None = None
        self.current_display_png: bytes | None = None
        self.simulated_routing = None
        self.drag_designator: str | None = None
        self.drag_start_screen: tuple[float, float] | None = None
        self.drag_last_screen: tuple[float, float] | None = None
        self.drag_sprite_origin: tuple[float, float] | None = None
        self._suppress_tap_until = 0.0
        self.cli: EasyEDACli | None = None
        self.refresh_task: asyncio.Task | None = None
        self.last_cursor: tuple[float, float] | None = None
        self.last_read_time: str | None = None
        self.canvas_w = 960
        self.canvas_h = 640
        self.logs: list[str] = []
        # 原理图与元器件分组状态
        self.project_info: ProjectInfo | None = None
        self.schematic_groups: list[ComponentGroup] = []
        self.schematic_page_images: dict[str, bytes] = {}
        self.schematic_groups_loaded = False
        self.current_schematic_png: bytes | None = None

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
            width=300,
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
            width=300,
            label="CLI 路径（可留空自动探测）", value="", color="#E6F4FA", dense=True, visible=False,
            hint_text=r"C:\Program Files\lceda-pro\lceda-pro.exe",
        )
        self.cli_session = ft.Dropdown(
            label="编辑器会话", value="", color="#E6F4FA", dense=True, visible=False, width=318,
            options=[], on_select=self._on_cli_session,
        )
        self.backup_selector = ft.Dropdown(
            width=300,
            label="本地备份项目", value="", color="#E6F4FA", dense=True, visible=False,
            options=[], on_select=self._on_backup_select,
        )
        self.btn_doctor = ft.OutlinedButton("检测环境", icon=ft.Icons.HEALTH_AND_SAFETY, visible=False, on_click=self._on_doctor)
        self.status = ft.Text("未连接", size=12, color="#FFA94D", selectable=True)
        self.hint = ft.Text(
            "直接调用嘉立创EDA 专业版自带的 CLI：点击「连接 CLI」即可读取当前 PCB 并更新元器件信息。",
            size=11, color="#8FA4B8", selectable=True,
        )
        self.view_mode = ft.Dropdown(
            width=300,
            label="显示内容",
            value="pcb",
            color="#E6F4FA",
            options=[
                ft.DropdownOption(key="pcb", text="PCB 图"),
                ft.DropdownOption(key="schematic", text="电原理图"),
            ],
            on_select=self._on_view_mode_change,
        )
        self.pcb_selector = ft.Dropdown(
            width=300,
            label="PCB 文档",
            value="",
            color="#E6F4FA",
            dense=True,
            options=[],
            on_select=self._on_pcb_change,
        )
        self.schematic_page_selector = ft.Dropdown(
            width=300,
            label="原理图图页",
            value="",
            color="#E6F4FA",
            dense=True,
            options=[],
            on_select=self._on_schematic_page_change,
            visible=False,
        )
        self.btn_refresh_schematic = ft.OutlinedButton(
            "刷新原理图", icon=ft.Icons.REFRESH, on_click=self._on_refresh_schematic, visible=False,
        )
        self.btn_export_data = ft.OutlinedButton(
            "导出项目数据", icon=ft.Icons.DATA_OBJECT, on_click=self._on_export_project,
        )
        self.btn_preview = ft.OutlinedButton(
            "预览提案", icon=ft.Icons.LAYERS, on_click=self._on_pick_proposal,
        )
        self.btn_clear_preview = ft.OutlinedButton(
            "清除预览", icon=ft.Icons.CLOSE, on_click=self._on_clear_preview, visible=False,
        )
        self.btn_load_constraints = ft.OutlinedButton(
            "加载约束", icon=ft.Icons.RULE, on_click=self._on_pick_constraints,
        )
        self.btn_save_constraints = ft.OutlinedButton(
            "保存约束", icon=ft.Icons.SAVE, on_click=self._on_save_constraints,
        )
        self.constraints_text = ft.Text("约束：默认（自动锁定连接器）", size=11, color="#8FA4B8", selectable=True)
        self.project_info_text = ft.Text("项目信息：未读取", size=11, color="#8FA4B8", selectable=True)

        self.chk_components = ft.Checkbox(label="元件封装", value=True, on_change=self._on_option_change)
        self.chk_pads = ft.Checkbox(label="焊盘/过孔", value=True, on_change=self._on_option_change)
        self.chk_tracks = ft.Checkbox(label="已布走线", value=True, on_change=self._on_option_change)
        self.chk_ratsnest = ft.Checkbox(label="网络飞线", value=True, on_change=self._on_option_change)
        self.chk_designators = ft.Checkbox(label="元件位号", value=True, on_change=self._on_option_change)
        self.chk_net_names = ft.Checkbox(label="网络名", value=False, on_change=self._on_option_change)
        self.chk_grid = ft.Checkbox(label="网格", value=True, on_change=self._on_option_change)
        self.chk_sim_routing = ft.Checkbox(label="模拟走线", value=False, on_change=self._on_option_change)
        self.chk_congestion = ft.Checkbox(label="拥塞热力图", value=False, on_change=self._on_option_change)
        self.chk_auto_refresh = ft.Checkbox(label="自动刷新(3s)", value=False, on_change=self._on_auto_refresh)
        self.net_filter = ft.Dropdown(
            width=300,
            label="高亮网络",
            value="",
            color="#E6F4FA",
            options=[ft.DropdownOption(key="", text="全部网络")],
            on_select=self._on_net_filter,
        )
        self.side_selector = ft.Dropdown(
            width=300,
            label="显示面",
            value="all",
            color="#E6F4FA",
            dense=True,
            options=[
                ft.DropdownOption(key="all", text="全部层"),
                ft.DropdownOption(key="front", text="正面 / 顶层"),
                ft.DropdownOption(key="back", text="反面 / 底层"),
            ],
            on_select=self._on_side_change,
        )
        self.chk_mirror_back = ft.Checkbox(
            label="反面镜像(翻板)", value=False, on_change=self._on_option_change,
        )
        self.btn_fit = ft.OutlinedButton("适应窗口", on_click=lambda e: self._fit_and_redraw())
        self.btn_zoom_in = ft.IconButton(icon=ft.Icons.ZOOM_IN, tooltip="放大", on_click=lambda e: self._zoom(1.25))
        self.btn_zoom_out = ft.IconButton(icon=ft.Icons.ZOOM_OUT, tooltip="缩小", on_click=lambda e: self._zoom(0.8))
        self.zoom_text = ft.Text("100%", size=11, color="#8FA4B8")

        self.search = ft.TextField(
            width=300,
            label="筛选位号 / 封装 / 分组", color="#E6F4FA", dense=True, on_change=lambda e: self._on_search_change(),
        )
        self.component_list = ft.Column(scroll=ft.ScrollMode.ADAPTIVE, spacing=2)
        self.net_list = ft.Column(scroll=ft.ScrollMode.ADAPTIVE, spacing=2)
        self.group_list = ft.Column(scroll=ft.ScrollMode.ADAPTIVE, spacing=2)
        self.list_container = ft.Container(self.component_list, height=270, padding=4)
        self.tab_components = ft.TextButton("元件", on_click=lambda e: self._switch_list("components"))
        self.tab_nets = ft.TextButton("网络", on_click=lambda e: self._switch_list("nets"))
        self.tab_groups = ft.TextButton("分组", on_click=lambda e: self._switch_list("groups"))
        self.log_text = ft.Text("", size=10, color="#7E93A8", selectable=True, font_family="Consolas")
        # 版本历史与评分
        self.version_note = ft.TextField(
            width=300,
            label="版本备注（可选）", color="#E6F4FA", dense=True,
        )
        self.btn_save_version = ft.Button(
            "保存当前版本", icon=ft.Icons.BOOKMARK_ADD, on_click=self._on_save_version,
        )
        self.btn_refresh_versions = ft.TextButton("刷新历史", on_click=self._on_refresh_versions)
        self.version_list = ft.Column(scroll=ft.ScrollMode.ADAPTIVE, spacing=2)
        self.version_container = ft.Container(self.version_list, height=160, padding=4)
        self.version_info = ft.Text("版本：--", size=11, color="#8FA4B8", selectable=True)
        self.score_text = ft.Text("评分：--", size=11, color="#8FA4B8", selectable=True)

        # ---------------- 顶栏 ----------------
        header = ft.Container(
            height=52,
            bgcolor="#101821",
            padding=ft.Padding(left=16, right=16, top=12, bottom=10),
            border=ft.Border(bottom=ft.BorderSide(1, "#1E2A36")),
            content=ft.Row(
                [
                    ft.Text("嘉立创EDA PCB 布局工作台", size=16, weight=ft.FontWeight.BOLD, color="#E6F4F1"),
                    ft.Container(expand=True),
                    self.status,
                ],
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
            ),
        )

        # ---------------- 左栏：功能列表 ----------------
        self.proposal_status = ft.Text("", size=11, color="#8FA4B8", selectable=True)
        self.functions = [
            ("connect", "连接并显示", ft.Icons.LINK),
            ("display", "显示与图层", ft.Icons.VISIBILITY),
            ("browse", "元件 / 网络 / 分组", ft.Icons.FORMAT_LIST_BULLETED),
            ("constraint", "约束与提案", ft.Icons.RULE),
            ("history", "版本与评分", ft.Icons.INSIGHTS),
        ]
        self.nav_items = {}
        nav_controls = []
        for key, label, icon in self.functions:
            item = ft.Container(
                padding=ft.Padding(left=12, right=10, top=9, bottom=9),
                border_radius=8,
                bgcolor="#141B24",
                on_click=lambda e, k=key: self._on_function_select(k),
                content=ft.Row(
                    [ft.Icon(icon, size=16, color="#7EE2B8"), ft.Text(label, size=12, color="#C7D6E3")],
                    spacing=9,
                ),
            )
            self.nav_items[key] = item
            nav_controls.append(item)

        left = ft.Container(
            width=228,
            bgcolor="#0F151D",
            padding=ft.Padding(left=10, right=10, top=14, bottom=10),
            border=ft.Border(right=ft.BorderSide(1, "#1E2A36")),
            content=ft.Column(
                spacing=6,
                controls=[
                    ft.Text("功能", size=11, color="#6F869C", weight=ft.FontWeight.W_600),
                    *nav_controls,
                ],
            ),
        )

        # ---------------- 右栏：属性 / 参数 ----------------
        self.prop_title = ft.Text("连接并显示", size=12, weight=ft.FontWeight.W_600, color="#7EE2B8")
        self.prop_pages = {
            "connect": self._card("连接并显示", [
                self.mode,
                ft.Row([self.btn_connect, self.btn_read], spacing=8),
                self.btn_file,
                self.cli_path,
                self.cli_session,
                self.btn_doctor,
                self.backup_selector,
                self.hint,
                self.view_mode,
                self.pcb_selector,
                self.schematic_page_selector,
                self.btn_refresh_schematic,
                self.project_info_text,
            ]),
            "display": self._card("显示与图层", [
                ft.Column(
                    spacing=0,
                    controls=[
                        ft.Row([self.chk_components, self.chk_pads], spacing=0),
                        ft.Row([self.chk_tracks, self.chk_ratsnest], spacing=0),
                        ft.Row([self.chk_designators, self.chk_net_names], spacing=0),
                        ft.Row([self.chk_grid, self.chk_sim_routing], spacing=0),
                        ft.Row([self.chk_congestion, self.chk_auto_refresh], spacing=0),
                    ],
                ),
                self.side_selector,
                self.chk_mirror_back,
                self.net_filter,
                ft.Row([self.btn_fit, self.btn_zoom_out, self.btn_zoom_in, self.zoom_text],
                       alignment=ft.MainAxisAlignment.SPACE_BETWEEN),
            ]),
            "browse": self._card("元件 / 网络 / 分组", [
                self.search,
                ft.Row([self.tab_components, self.tab_nets, self.tab_groups], spacing=4),
                self.list_container,
            ]),
            "constraint": self._card("约束与提案", [
                ft.Row([self.btn_export_data, self.btn_preview, self.btn_clear_preview],
                       spacing=8, wrap=True, run_spacing=6),
                ft.Row([self.btn_load_constraints, self.btn_save_constraints], spacing=8, wrap=True),
                self.constraints_text,
                self.proposal_status,
            ]),
            "history": self._card("版本与评分", [
                self.score_text,
                self.version_note,
                ft.Row([self.btn_save_version, self.btn_refresh_versions], spacing=8, wrap=True),
                self.version_container,
                self.version_info,
            ]),
        }
        for key, prop_page in self.prop_pages.items():
            prop_page.visible = key == "connect"
        self.active_function = "connect"
        self.prop_column = ft.Column(
            scroll=ft.ScrollMode.ADAPTIVE, spacing=10, controls=list(self.prop_pages.values()),
        )
        props = ft.Container(
            width=352,
            bgcolor="#0F151D",
            padding=ft.Padding(left=10, right=10, top=14, bottom=10),
            border=ft.Border(left=ft.BorderSide(1, "#1E2A36")),
            content=ft.Column(
                spacing=10,
                controls=[
                    ft.Row(
                        [
                            ft.Text("属性 / 参数", size=11, color="#6F869C", weight=ft.FontWeight.W_600),
                            ft.Container(expand=True),
                            self.prop_title,
                        ],
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                    self.prop_column,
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
        self.drag_sprite = ft.Image(
            src=_blank_png(), visible=False, fit=ft.BoxFit.FILL,
            left=0, top=0, width=1, height=1,
        )
        self.canvas_stack = ft.Stack(
            controls=[self.image, self.drag_sprite],
            width=self.canvas_w, height=self.canvas_h,
        )
        self.canvas = ft.Container(
            expand=True,
            bgcolor=BG,
            alignment=ft.Alignment.CENTER,
            on_size_change=self._on_canvas_resize,
            content=ft.GestureDetector(
                content=self.canvas_stack,
                drag_interval=16,
                on_scroll=self._on_scroll,
                on_pan_start=self._on_pan_start,
                on_pan_update=self._on_pan,
                on_pan_end=self._on_pan_end,
                on_pan_cancel=self._on_pan_end,
                on_tap=self._on_tap,
                on_hover=self._on_hover,
                mouse_cursor=ft.MouseCursor.PRECISE,
            ),
        )
        self.schematic_image = ft.Image(src=_blank_png(), fit=ft.BoxFit.CONTAIN)
        self.schematic_canvas = ft.Container(
            expand=True,
            bgcolor="#FFFFFF",
            alignment=ft.Alignment.CENTER,
            content=self.schematic_image,
            visible=False,
        )
        self.canvas_host = ft.Container(
            border=self._border("#253547"), border_radius=8, expand=True,
            content=self.canvas,
        )
        self.footer_hint = ft.Text(
            "滚轮缩放 · 拖动元件移动（板框固定）· 点击选中后按空格旋转90° · F 适应窗口 · +/- 缩放 · Esc 取消高亮 | 虚线=飞线 实线=走线",
            size=11, color="#6F869C",
        )
        # FilePicker 属于 Service，实例化后自动注册，不能放入 overlay
        self.picker = ft.FilePicker()

        center = ft.Container(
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
                    self.canvas_host,
                    ft.Row([
                        self.footer_hint,
                        self.cursor_info,
                    ], alignment=ft.MainAxisAlignment.SPACE_BETWEEN),
                ],
            ),
        )

        # ---------------- 底部：时间线 / 日志 ----------------
        self.log_body = ft.Container(self.log_text, height=84, padding=ft.Padding(left=12, right=12, bottom=8))
        self.log_toggle = ft.TextButton("隐藏日志", on_click=self._toggle_log)
        self.log_panel = ft.Container(
            height=126,
            bgcolor="#0F151D",
            border=ft.Border(top=ft.BorderSide(1, "#1E2A36")),
            content=ft.Column(
                spacing=0,
                controls=[
                    ft.Row(
                        [
                            ft.Text("时间线 / 日志", size=11, color="#6F869C", weight=ft.FontWeight.W_600),
                            ft.Container(expand=True),
                            self.log_toggle,
                        ],
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                        spacing=8,
                    ),
                    self.log_body,
                ],
            ),
        )

        page.add(
            ft.Column(
                expand=True,
                spacing=0,
                controls=[
                    header,
                    ft.Row(expand=True, spacing=0, controls=[left, center, props]),
                    self.log_panel,
                ],
            )
        )
        # 默认进入第一个功能：连接并显示
        self._on_function_select("connect")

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
    # 多面板工作区：功能切换
    # ------------------------------------------------------------------ #

    def _refresh_nav(self):
        labels = {key: label for key, label, _ in self.functions}
        for key, item in self.nav_items.items():
            active = key == self.active_function
            item.bgcolor = "#1F2E3D" if active else "#141B24"
            item.border = ft.Border(left=ft.BorderSide(3, "#3DD68C")) if active else None
            for ctrl in item.content.controls:
                if isinstance(ctrl, ft.Text):
                    ctrl.color = "#EAF6F2" if active else "#C7D6E3"
                    ctrl.weight = ft.FontWeight.W_600 if active else ft.FontWeight.NORMAL
                elif isinstance(ctrl, ft.Icon):
                    ctrl.color = "#3DD68C" if active else "#5E7A8C"
            self._safe_update(item)
        self.prop_title.value = labels.get(self.active_function, "")
        self._safe_update(self.prop_title)

    def _on_function_select(self, key: str):
        self.active_function = key
        for page_key, page in self.prop_pages.items():
            page.visible = page_key == key
        self._safe_update(self.prop_column)
        self._refresh_nav()

    def _toggle_log(self, e=None):
        show = not self.log_body.visible
        self.log_body.visible = show
        self.log_panel.height = 126 if show else 42
        self.log_toggle.content = "隐藏日志" if show else "显示日志"
        self._safe_update(self.log_panel)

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
        self.options.view_side = self.side_selector.value or "all"
        self.options.mirror_back = bool(self.chk_mirror_back.value)
        self.options.show_simulated_routing = bool(self.chk_sim_routing.value)
        self.options.show_congestion = bool(self.chk_congestion.value)
        self._redraw()

    def _on_side_change(self, e):
        self.options.view_side = self.side_selector.value or "all"
        self.options.mirror_back = bool(self.chk_mirror_back.value)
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
        if (
            self.proposal_preview is not None
            and self.proposal_preview.board_uuid
            and board.uuid
            and self.proposal_preview.board_uuid != board.uuid
        ):
            self.proposal_preview = None
            self.proposal_invalid = set()
            self.proposal_name = ""
            self.btn_clear_preview.visible = False
            self._safe_update(self.btn_clear_preview)
            self._log("已切换 PCB，自动清除旧提案预览")
        if (
            self.constraints_override is not None
            and self.constraints_board_uuid
            and board.uuid
            and self.constraints_board_uuid != board.uuid
        ):
            self.constraints_override = None
            self.constraints_board_uuid = ""
            self.constraints_source = "默认（自动锁定连接器）"
            self._log("已切换 PCB，约束恢复为默认规则")
        self.board = board
        self.simulated_routing = None
        self._refresh_constraints_text()
        self.options.selected_component = ""
        self.options.highlight_net = ""
        self.net_filter.value = ""
        self.net_filter.options = [
            ft.DropdownOption(key="", text="全部网络"),
            *[ft.DropdownOption(key=n, text=f"{n}  ({len([p for p in board.pads if p.net == n])} 焊盘)") for n in board.nets[:300]],
        ]
        self._safe_update(self.net_filter)
        self._update_display_header()
        if self.mode.value != "cli":
            self.project_info = None
            self.schematic_groups = []
            self.schematic_groups_loaded = False
            self.schematic_page_images.clear()
            self.current_schematic_png = None
            self.project_info_text.value = f"当前数据：{board.project} / {board.name}（{board.source}）"
            self.schematic_page_selector.options = []
            self.schematic_page_selector.value = ""
            self.pcb_selector.options = []
            self.pcb_selector.value = ""
            self._safe_update(self.project_info_text)
            self._safe_update(self.schematic_page_selector)
            self._safe_update(self.pcb_selector)
            if self.view_mode.value == "schematic":
                self._show_group_message("原理图读取需要先连接嘉立创EDA 专业版（原生 CLI）。")
                self._update_display_header()
        self._build_lists()
        self.fit_viewport()
        self._redraw()
        self._update_score_display()
        self._refresh_version_list()
        if message:
            self._log(message)
        self.last_read_time = datetime.now().strftime("%H:%M:%S")
        self._set_status(
            f"{self.last_read_time} 已加载：{board.name}（{board.source}）", "#69DB7C"
        )

    def _update_board_preserve_view(self, board: PcbBoard):
        """自动刷新时保留当前缩放、平移与高亮状态。"""
        self.board = board
        self._update_display_header()
        self._build_lists()
        self._redraw()
        self._update_score_display()
        self.last_read_time = datetime.now().strftime("%H:%M:%S")
        self._set_status(
            f"最后读取 {self.last_read_time} · {len(board.components)} 元件 · {board.source}",
            "#69DB7C",
        )

    # ------------------------------------------------------------------ #
    # 原理图与元器件分组
    # ------------------------------------------------------------------ #

    def _update_display_header(self):
        if self.view_mode.value == "schematic":
            info = self.project_info
            page = self._current_schematic_page()
            if page is not None:
                comp_count = sum(len(g.components) for g in self.schematic_groups)
                self.display_title.value = (
                    f"{info.name if info else '当前项目'} / 原理图 {page.schematic_name} / {page.name}"
                )
                if self.schematic_groups_loaded:
                    self.display_info.value = (
                        f"图页 {page.name} · 已分组 {len(self.schematic_groups)} 组 · "
                        f"{comp_count} 个元器件 · 来源 嘉立创EDA 原理图"
                    )
                else:
                    self.display_info.value = f"图页 {page.name} · 等待分析元器件分组..."
            else:
                self.display_title.value = "电原理图显示"
                self.display_info.value = "等待读取原理图..."
        elif self.board is not None:
            b = self.board
            self.display_title.value = f"{b.project} / {b.name}"
            self.display_info.value = (
                f"元件 {len(b.components)}  ·  焊盘 {len(b.pads)}  ·  "
                f"网络 {len(b.nets)}  ·  走线 {len(b.tracks)}  ·  来源 {b.source}"
            )
        else:
            self.display_title.value = "PCB 布局显示"
            self.display_info.value = "等待数据..."
        self._safe_update(self.display_title)
        self._safe_update(self.display_info)

    def _current_schematic_page(self) -> SchematicPage | None:
        info = self.project_info
        if info is None or not info.pages:
            return None
        uid = self.schematic_page_selector.value or ""
        page = next((p for p in info.pages if p.uuid == uid), None)
        if page is None:
            page = info.pages[0]
            self.schematic_page_selector.value = page.uuid
        return page

    def _on_search_change(self):
        self._build_lists()
        if self.schematic_groups:
            self._build_group_list()

    def _apply_project_info(self, info: ProjectInfo):
        self.project_info = info
        lines = [f"项目：{info.name}"]
        lines.append("PCB：" + ("、".join(info.pcbs) if info.pcbs else "-"))
        lines.append(
            "原理图：" + ("、".join(info.schematics) if info.schematics else "-")
            + f"（{len(info.pages)} 个图页）"
        )
        self.project_info_text.value = "\n".join(lines)
        current = self.schematic_page_selector.value or ""
        self.schematic_page_selector.options = [
            ft.DropdownOption(key=p.uuid, text=f"{p.name} · {p.schematic_name}") for p in info.pages
        ]
        if not any(p.uuid == current for p in info.pages):
            self.schematic_page_selector.value = info.pages[0].uuid if info.pages else ""
        # PCB 文档列表：优先同步为当前已加载的 PCB
        pcb_uuid = (self.board.uuid if self.board is not None else "") or self.pcb_selector.value or ""
        self.pcb_selector.options = [
            ft.DropdownOption(key=p.uuid, text=p.name) for p in info.pcb_items
        ]
        if not any(p.uuid == pcb_uuid for p in info.pcb_items):
            match = next((p for p in info.pcb_items if self.board and p.name == self.board.name), None)
            pcb_uuid = match.uuid if match else (info.pcb_items[0].uuid if info.pcb_items else "")
        self.pcb_selector.value = pcb_uuid
        self._safe_update(self.project_info_text)
        self._safe_update(self.schematic_page_selector)
        self._safe_update(self.pcb_selector)

    async def _refresh_project_metadata(self):
        if self.cli is None or self.mode.value != "cli":
            return
        try:
            info = await asyncio.to_thread(
                read_project_info, self.cli, self.cli_session.value or None
            )
            self._apply_project_info(info)
        except Exception as exc:  # noqa: BLE001
            self._log(f"读取项目信息失败：{exc}")

    def _apply_view_ui(self):
        is_sch = self.view_mode.value == "schematic"
        self.pcb_selector.visible = not is_sch
        self.schematic_page_selector.visible = is_sch
        self.btn_refresh_schematic.visible = is_sch
        self.btn_preview.visible = not is_sch
        self.btn_clear_preview.visible = (not is_sch) and self.proposal_preview is not None
        self.btn_load_constraints.visible = not is_sch
        self.btn_save_constraints.visible = not is_sch
        self.constraints_text.visible = not is_sch
        self.side_selector.visible = not is_sch
        self.chk_mirror_back.visible = not is_sch
        self.schematic_canvas.visible = is_sch
        self.canvas_host.content = self.schematic_canvas if is_sch else self.canvas
        self.footer_hint.value = (
            "原理图模式：选择图页查看电原理图；左侧「分组」按功能分区框与连线关系归类元器件，"
            "方便 PCB 布局时把相关元器件摆放在一起"
            if is_sch else
            "滚轮缩放 · 拖动元件移动（板框固定）· 点击选中后按空格旋转90° · F 适应窗口 · +/- 缩放 · Esc 取消高亮 | 虚线=飞线 实线=走线"
        )
        self._update_display_header()
        for c in (self.pcb_selector, self.schematic_page_selector, self.btn_refresh_schematic,
                  self.btn_preview, self.btn_clear_preview,
                  self.btn_load_constraints, self.btn_save_constraints, self.constraints_text,
                  self.side_selector, self.chk_mirror_back,
                  self.canvas_host, self.footer_hint, self.display_title, self.display_info):
            self._safe_update(c)

    async def _on_pcb_change(self, e):
        if self.mode.value != "cli" or self.cli is None:
            return
        pcb_uuid = self.pcb_selector.value or None
        if self.view_mode.value != "pcb":
            self.view_mode.value = "pcb"
            self._apply_view_ui()
        await self._read_via_cli(pcb_uuid=pcb_uuid)

    def _show_group_message(self, text: str):
        self.group_list.controls.clear()
        self.group_list.controls.append(ft.Text(text, size=11, color="#FFA94D", selectable=True))
        self._switch_list("groups")
        self._safe_update(self.group_list)

    async def _on_view_mode_change(self, e):
        self.selection_info.value = ""
        self._safe_update(self.selection_info)
        self._apply_view_ui()
        if self.view_mode.value == "schematic":
            await self._ensure_schematic_loaded()

    async def _on_schematic_page_change(self, e):
        if self.view_mode.value == "schematic":
            await self._load_schematic_page()

    async def _on_refresh_schematic(self, e):
        self.schematic_page_images.clear()
        self.schematic_groups_loaded = False
        self.schematic_groups = []
        await self._ensure_schematic_loaded(force=True)

    async def _on_export_project(self, e):
        if self.mode.value != "cli" or self.cli is None:
            self._set_status("导出项目数据需要连接嘉立创EDA CLI", "#FFA94D")
            return
        self._set_status("正在导出项目数据（PCB + 原理图 + 分组 + 约束）...", "#FFD166")
        try:
            dataset = await asyncio.to_thread(
                export_project,
                self.cli,
                self.cli_session.value or None,
                self.pcb_selector.value or None,
                None,
                True,
                False,
            )
            if self.constraints_override is not None:
                dataset["constraints"] = self.constraints_override.to_dict()
            payload = json.dumps(dataset, ensure_ascii=False, indent=2).encode("utf-8")
            pcb_name = str((dataset.get("pcb") or {}).get("name") or "project")
            file_name = f"{pcb_name}_data.json".replace("/", "_")
            path = await self.picker.save_file(
                dialog_title="保存项目数据 JSON",
                file_name=file_name,
                allowed_extensions=["json"],
                src_bytes=payload,
            )
            if path:
                comps = len((dataset.get("pcb") or {}).get("components") or [])
                groups = len(dataset.get("pcb_groups") or [])
                self._log(f"已导出项目数据：{path}（元件 {comps}，分组 {groups}）")
                self._set_status("项目数据已导出", "#69DB7C")
            else:
                self._set_status("已取消导出", "#8FA4B8")
        except Exception as exc:  # noqa: BLE001
            self._log(f"导出项目数据失败：{exc}")
            self._set_status(f"导出项目数据失败：{exc}", "#FF6B6B")

    def _current_constraints(self) -> LayoutConstraints:
        if self.constraints_override is not None:
            return self.constraints_override
        if self.board is not None:
            return default_constraints(self.board)
        return LayoutConstraints()

    def _refresh_constraints_text(self):
        c = self._current_constraints()
        self.constraints_text.value = (
            f"约束：{self.constraints_source} · 锁定 {len(c.locked)} · 区域 {len(c.areas)}"
            f" · keepout {len(c.keepouts)} · 相对 {len(c.relative)} · 边距 {c.board_margin}mm"
        )
        self._safe_update(self.constraints_text)

    def _revalidate_preview(self):
        if self.proposal_preview is None or self.board is None:
            return None
        validation = validate_proposal(self.board, self.proposal_preview, self._current_constraints())
        invalid: set[str] = set()
        for issue in validation.issues:
            if issue.get("designator"):
                invalid.add(str(issue["designator"]))
            for des in issue.get("designators") or []:
                invalid.add(str(des))
        self.proposal_invalid = invalid
        return validation

    async def _on_pick_constraints(self, e):
        if self.board is None:
            self._set_status("请先加载 PCB 数据，再加载约束文件", "#FFA94D")
            return
        files = await self.picker.pick_files(
            dialog_title="选择布局约束 JSON",
            allowed_extensions=["json"],
        )
        if not files:
            return
        try:
            constraints = load_constraints(files[0].path)
            self.constraints_override = constraints
            self.constraints_board_uuid = self.board.uuid or ""
            self.constraints_source = files[0].name
            self._refresh_constraints_text()
            validation = self._revalidate_preview()
            self._update_score_display()
            if validation is not None:
                self._redraw()
                status = "校验通过" if validation.ok else f"校验未通过（{len(validation.issues)} 项问题）"
                self._log(f"已应用约束 {files[0].name}，当前提案{status}")
                self._set_status(
                    f"约束已加载，提案{status}", "#69DB7C" if validation.ok else "#FFA94D"
                )
            else:
                self._log(f"已加载约束 {files[0].name}")
                self._set_status("约束已加载", "#69DB7C")
        except Exception as exc:  # noqa: BLE001
            self._log(f"加载约束失败：{exc}")
            self._set_status(f"加载约束失败：{exc}", "#FF6B6B")

    async def _on_save_constraints(self, e):
        if self.board is None:
            self._set_status("请先加载 PCB 数据，再保存约束文件", "#FFA94D")
            return
        try:
            constraints = self._current_constraints()
            payload = json.dumps(constraints.to_dict(), ensure_ascii=False, indent=2).encode("utf-8")
            name = f"{self.board.name or 'pcb'}_constraints.json".replace("/", "_")
            path = await self.picker.save_file(
                dialog_title="保存布局约束 JSON",
                file_name=name,
                allowed_extensions=["json"],
                src_bytes=payload,
            )
            if path:
                self._log(f"已保存约束：{path}")
                self._set_status("约束已保存", "#69DB7C")
            else:
                self._set_status("已取消保存约束", "#8FA4B8")
        except Exception as exc:  # noqa: BLE001
            self._log(f"保存约束失败：{exc}")
            self._set_status(f"保存约束失败：{exc}", "#FF6B6B")

    def _update_score_display(self):
        if self.board is None:
            self.score_text.value = "评分：--"
            self._safe_update(self.score_text)
            return
        try:
            constraints = self._current_constraints()
            prop = self.proposal_preview or Proposal()
            validation = validate_proposal(self.board, prop, constraints)
            metrics = compute_metrics(self.board, prop, constraints, validation=validation)
            self.simulated_routing = simulate_routing(self.board, prop, constraints)
            route_summary = self.simulated_routing.summary()
            score = score_layout(
                self.board, prop, constraints, metrics=metrics, validation=validation,
                route_summary=route_summary,
            )
            self.current_score = score
            sub = score["subscores"]
            self.score_text.value = (
                f"评分：{score['total_score']:.2f}（{score['grade']}） · "
                f"硬性校验：{'通过' if score['hard_pass'] else '未通过'}\n"
                f"合法 {sub['legality']:.0f} · 可布 {sub['routability']:.0f} · "
                f"线长 {sub['wirelength']:.0f} · 交叉 {sub['crossing_via']:.0f} · "
                f"约束 {sub['constraints']:.0f} · 制造 {sub['manufacturability']:.0f}\n"
                f"模拟走线：完成 {route_summary['completion_rate'] * 100:.0f}% · "
                f"过孔 {route_summary['via_count']} · 拥塞 {route_summary['congestion']:.2f}"
            )
        except Exception as exc:  # noqa: BLE001
            self.current_score = None
            self.score_text.value = f"评分失败：{exc}"
        self._safe_update(self.score_text)

    def _refresh_version_list(self):
        try:
            board_uuid = self.board.uuid if self.board else ""
            records = self.version_store.list_versions(board_uuid or None, limit=50)
            self.version_records = records
            self.version_list.controls.clear()
            if not records:
                self.version_list.controls.append(
                    ft.Text("暂无历史版本，点击「保存当前版本」创建。", size=11, color="#8FA4B8")
                )
            else:
                for rec in records:
                    score = rec.score.get("total_score")
                    score_txt = f"{score:.1f}分" if isinstance(score, (int, float)) else "-"
                    label = (
                        f"#{rec.id} {rec.created_at[5:16].replace('T', ' ')} "
                        f"[{rec.kind}] {rec.algorithm or '-'} {score_txt}"
                    )
                    if rec.note.strip():
                        label += f" · {rec.note.strip()}"
                    self.version_list.controls.append(
                        ft.Container(
                            padding=ft.Padding(left=6, top=3, right=6, bottom=3),
                            border_radius=4,
                            bgcolor="#16212D",
                            content=ft.Column(
                                spacing=0,
                                controls=[
                                    ft.Text(label, size=10.5, color="#DCE8F2", selectable=True),
                                    ft.Row(
                                        spacing=2,
                                        controls=[
                                            ft.TextButton(
                                                "加载",
                                                on_click=lambda e, vid=rec.id: self.page.run_task(
                                                    self._load_version_preview, vid
                                                ),
                                            ),
                                            ft.TextButton(
                                                "对比上一版",
                                                on_click=lambda e, vid=rec.id: self.page.run_task(
                                                    self._diff_version, vid
                                                ),
                                            ),
                                        ],
                                    ),
                                ],
                            ),
                        )
                    )
            self._safe_update(self.version_list)
        except Exception as exc:  # noqa: BLE001
            self._log(f"读取版本历史失败：{exc}")

    async def _on_refresh_versions(self, e):
        self._refresh_version_list()
        self._set_status("版本历史已刷新", "#8FA4B8")

    async def _on_save_version(self, e):
        if self.board is None:
            self._set_status("请先加载 PCB 数据，再保存版本", "#FFA94D")
            return
        try:
            self._update_score_display()
            constraints = self._current_constraints()
            proposal = self.proposal_preview
            score = self.current_score or score_layout(self.board, proposal, constraints)
            metrics = score.get("raw_metrics") or compute_metrics(
                self.board, proposal, constraints
            )
            parent_id = self.version_records[0].id if self.version_records else None
            record = await asyncio.to_thread(
                self.version_store.save_version,
                self.board,
                proposal,
                constraints,
                metrics,
                score,
                "manual",
                proposal.algorithm if proposal else "",
                {},
                self.version_note.value or "",
                [],
                parent_id,
                self.current_display_png,
            )
            self.version_note.value = ""
            self._safe_update(self.version_note)
            self.version_info.value = (
                f"已保存版本 #{record.id}：评分 {score.get('total_score', '-')}，"
                f"移动 {len(proposal.moves) if proposal else 0} 个器件"
            )
            self._safe_update(self.version_info)
            self._refresh_version_list()
            self._log(f"已保存版本 #{record.id}（{record.board_name}）")
            self._set_status(f"已保存版本 #{record.id}", "#69DB7C")
        except Exception as exc:  # noqa: BLE001
            self._log(f"保存版本失败：{exc}")
            self._set_status(f"保存版本失败：{exc}", "#FF6B6B")

    async def _load_version_preview(self, version_id: int):
        try:
            item = await asyncio.to_thread(self.version_store.load_version, version_id)
            record = item["record"]
            board = item["board"]
            self._load_board(board, f"已加载历史版本 #{version_id}")
            self.constraints_override = item["constraints"]
            self.constraints_board_uuid = board.uuid or ""
            self.constraints_source = f"版本 #{version_id}"
            self._refresh_constraints_text()
            self.proposal_preview = item["proposal"]
            self.proposal_name = f"版本 #{version_id}"
            self.proposal_invalid = set()
            validation = self._revalidate_preview()
            self.btn_clear_preview.visible = (
                self.proposal_preview is not None and bool(self.proposal_preview.moves)
            )
            self._safe_update(self.btn_clear_preview)
            self._update_score_display()
            self._redraw()
            score = item["score"].get("total_score", "-")
            self.version_info.value = (
                f"已加载版本 #{version_id}：{record.note or record.algorithm or record.kind}，"
                f"评分 {score}"
            )
            self._safe_update(self.version_info)
            if validation is not None:
                self._set_status(
                    f"版本 #{version_id} 预览：{'校验通过' if validation.ok else f'校验未通过({len(validation.issues)})'}",
                    "#69DB7C" if validation.ok else "#FFA94D",
                )
        except Exception as exc:  # noqa: BLE001
            self._log(f"加载历史版本失败：{exc}")
            self._set_status(f"加载历史版本失败：{exc}", "#FF6B6B")

    async def _diff_version(self, version_id: int):
        try:
            older = [r for r in self.version_records if r.id < version_id]
            if not older:
                self._set_status("该版本没有更早版本可对比", "#FFA94D")
                return
            prev = max(older, key=lambda r: r.id)
            diff = await asyncio.to_thread(self.version_store.diff_versions, prev.id, version_id)
            delta = diff.get("metrics_delta") or {}
            summary = (
                f"对比 #{prev.id} → #{version_id}：移动 {diff.get('changed_count', 0)} 个器件，"
                f"新增 {len(diff.get('added_designators', []))}，删除 {len(diff.get('removed_designators', []))}；"
                f"评分变化 {diff.get('score_delta', 0):+.2f}，"
                f"HPWL {delta.get('hpwl_signal_mm', 0):+.2f} mm，"
                f"交叉 {delta.get('crossings_signal', 0):+.0f}"
            )
            self.version_info.value = summary
            self._safe_update(self.version_info)
            self._log(summary)
            self._set_status(f"版本对比 #{prev.id} → #{version_id}", "#8FA4B8")
        except Exception as exc:  # noqa: BLE001
            self._log(f"版本对比失败：{exc}")
            self._set_status(f"版本对比失败：{exc}", "#FF6B6B")

    async def _on_pick_proposal(self, e):
        if self.board is None:
            self._set_status("请先加载 PCB 数据，再预览布局提案", "#FFA94D")
            return
        files = await self.picker.pick_files(
            dialog_title="选择布局提案 JSON",
            allowed_extensions=["json"],
        )
        if not files:
            return
        try:
            with Path(files[0].path).open("r", encoding="utf-8") as f:
                data = json.load(f)
            proposal = Proposal.from_dict(data)
            if proposal.board_uuid and self.board.uuid and proposal.board_uuid != self.board.uuid:
                self._log("提示：提案的 board_uuid 与当前 PCB 不一致，仍按位号尝试预览")
            constraints = self._current_constraints()
            validation = validate_proposal(self.board, proposal, constraints)
            invalid: set[str] = set()
            for issue in validation.issues:
                if issue.get("designator"):
                    invalid.add(str(issue["designator"]))
                for des in issue.get("designators") or []:
                    invalid.add(str(des))
            self.proposal_preview = proposal
            self.proposal_invalid = invalid
            self.proposal_name = files[0].name
            self.btn_clear_preview.visible = True
            self._safe_update(self.btn_clear_preview)
            self._update_score_display()
            self._redraw()
            status = "校验通过" if validation.ok else f"校验未通过（{len(validation.issues)} 项问题）"
            self._log(
                f"已加载提案 {files[0].name}：{len(proposal.moves)} 个移动，{status}"
            )
            self._set_status(f"提案预览：{status}", "#69DB7C" if validation.ok else "#FFA94D")
        except Exception as exc:  # noqa: BLE001
            self._log(f"加载提案失败：{exc}")
            self._set_status(f"加载提案失败：{exc}", "#FF6B6B")

    async def _on_clear_preview(self, e):
        self.proposal_preview = None
        self.proposal_invalid = set()
        self.proposal_name = ""
        self.btn_clear_preview.visible = False
        self._safe_update(self.btn_clear_preview)
        self._update_score_display()
        self._redraw()
        self._log("已清除提案预览")
        self._set_status("已清除提案预览", "#8FA4B8")

    async def _ensure_schematic_loaded(self, force: bool = False):
        if self.mode.value != "cli" or self.cli is None:
            self._set_status("原理图读取需要先连接嘉立创EDA 专业版 CLI", "#FFA94D")
            self._show_group_message("原理图读取需要先连接嘉立创EDA 专业版（原生 CLI）。")
            self._update_display_header()
            return
        if self.project_info is None or force:
            await self._refresh_project_metadata()
        info = self.project_info
        if info is None or not info.pages:
            self._set_status("当前项目没有可读取的原理图图页", "#FFA94D")
            self._show_group_message("当前项目没有可读取的原理图图页。")
            self._update_display_header()
            return
        if force:
            self.schematic_page_images.clear()
            self.schematic_groups_loaded = False
        await self._load_schematic_page()
        if force or not self.schematic_groups_loaded:
            self._set_status("正在分析原理图并分组...", "#FFD166")
            try:
                info2, groups = await asyncio.to_thread(
                    analyze_schematic, self.cli, self.cli_session.value or None
                )
                self._apply_project_info(info2)
                self.schematic_groups = groups
                self.schematic_groups_loaded = True
                self._build_group_list()
                self._switch_list("groups")
                total = sum(len(g.components) for g in groups)
                self._log(f"原理图分组完成：{len(groups)} 组，{total} 个元器件")
                self._set_status(f"原理图已加载并分组：{len(groups)} 组 / {total} 个元器件", "#69DB7C")
            except Exception as exc:  # noqa: BLE001
                self._log(f"原理图分组失败：{exc}")
                self._set_status(f"原理图分组失败：{exc}", "#FF6B6B")
                self._show_group_message(f"原理图分组失败：{exc}")
        else:
            self._build_group_list()
        self._update_display_header()
        self._safe_update(self.display_title)
        self._safe_update(self.display_info)

    async def _load_schematic_page(self):
        if self.mode.value != "cli" or self.cli is None:
            return
        info = self.project_info
        page = self._current_schematic_page()
        if info is None or page is None:
            return
        try:
            png = self.schematic_page_images.get(page.uuid)
            if png is None:
                self._set_status(f"正在渲染原理图 {page.name}...", "#FFD166")
                png = await asyncio.to_thread(
                    render_schematic_page, self.cli, page, info.uuid,
                    self.cli_session.value or None, 1600,
                )
                self.schematic_page_images[page.uuid] = png
            self.current_schematic_png = png
            self.schematic_image.src = png
            self.schematic_image.width = max(100, self.canvas_w)
            self.schematic_image.height = max(100, self.canvas_h)
            self._safe_update(self.schematic_image)
            self._safe_update(self.schematic_page_selector)
            self._update_display_header()
            self._set_status(f"已加载原理图：{page.schematic_name} / {page.name}", "#69DB7C")
        except Exception as exc:  # noqa: BLE001
            self._log(f"渲染原理图失败：{exc}")
            self._set_status(f"渲染原理图失败：{exc}", "#FF6B6B")

    def _build_group_list(self):
        keyword = (self.search.value or "").strip().lower()
        self.group_list.controls.clear()
        if not self.schematic_groups:
            self.group_list.controls.append(
                ft.Text("暂无分组数据，请切换到「电原理图」并连接嘉立创EDA。", size=11, color="#8FA4B8", selectable=True)
            )
            self._safe_update(self.group_list)
            return
        for g in self.schematic_groups:
            comp_texts = [f"{c.designator} {c.value or c.device} {c.footprint}".strip() for c in g.components]
            header_text = f"[{g.page}] {g.name}  ({len(g.components)})"
            if keyword and keyword not in header_text.lower() and not any(keyword in t.lower() for t in comp_texts):
                continue
            self.group_list.controls.append(
                ft.Container(
                    padding=ft.Padding(left=6, top=5, right=6, bottom=3),
                    bgcolor="#1F2C3A",
                    border_radius=4,
                    content=ft.Text(
                        header_text, size=11, weight=ft.FontWeight.W_600, color="#7EE2B8", selectable=True
                    ),
                )
            )
            for c in g.components:
                extra = "  ".join(x for x in (c.value or c.device, c.footprint) if x)
                info = f"    {c.designator:<7} {extra}".rstrip()
                self.group_list.controls.append(
                    ft.Container(
                        padding=ft.Padding(left=10, top=1, right=6, bottom=1),
                        content=ft.Text(info, size=10.5, color="#DCE8F2", selectable=True),
                    )
                )
            if g.signal_nets:
                self.group_list.controls.append(
                    ft.Container(
                        padding=ft.Padding(left=10, top=1, right=6, bottom=3),
                        content=ft.Text(
                            "信号网络：" + "、".join(g.signal_nets[:6]),
                            size=10, color="#8FA4B8", selectable=True,
                        ),
                    )
                )
        if not self.group_list.controls:
            self.group_list.controls.append(
                ft.Text("没有匹配的分组或元器件。", size=11, color="#8FA4B8", selectable=True)
            )
        self._safe_update(self.group_list)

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
        if self.canvas_stack.width != self.canvas_w or self.canvas_stack.height != self.canvas_h:
            self.canvas_stack.width = self.canvas_w
            self.canvas_stack.height = self.canvas_h
            self._safe_update(self.canvas_stack)
        if not self.drag_designator and self.drag_sprite.visible:
            self.drag_sprite.visible = False
            self._safe_update(self.drag_sprite)
        if (self.options.show_simulated_routing or self.options.show_congestion) and self.simulated_routing is None:
            try:
                self.simulated_routing = simulate_routing(
                    self.board, self.proposal_preview or Proposal(), self._current_constraints()
                )
            except Exception as exc:  # noqa: BLE001
                self._log(f"模拟走线失败：{exc}")
        routing = (
            self.simulated_routing
            if (self.options.show_simulated_routing or self.options.show_congestion)
            else None
        )
        self.render_result = render_board(
            self.board, self.canvas_w, self.canvas_h, self.viewport, self.options, routing=routing,
        )
        png = self.render_result.png
        side = self.options.view_side or "all"
        mirror_cx = None
        if side == "back" and self.options.mirror_back:
            bx0, _, bx1, _ = self.board.bounds()
            mirror_cx = (bx0 + bx1) / 2
        if self.proposal_preview is not None and self.proposal_preview.moves:
            png = draw_proposal_overlay(
                png, self.board, self.proposal_preview, self.viewport,
                invalid_designators=self.proposal_invalid,
                mirror_center_x=mirror_cx,
                view_side=side,
            )
        self.current_display_png = png
        self.image.src = png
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
        if tab == "components":
            self.list_container.content = self.component_list
        elif tab == "nets":
            self.list_container.content = self.net_list
        else:
            self.list_container.content = self.group_list
        self.tab_components.style = ft.ButtonStyle(
            color=ft.Colors.PRIMARY if tab == "components" else None
        )
        self.tab_nets.style = ft.ButtonStyle(
            color=ft.Colors.PRIMARY if tab == "nets" else None
        )
        self.tab_groups.style = ft.ButtonStyle(
            color=ft.Colors.PRIMARY if tab == "groups" else None
        )
        self._safe_update(self.list_container)
        self._safe_update(self.tab_components)
        self._safe_update(self.tab_nets)
        self._safe_update(self.tab_groups)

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
        if self.view_mode.value != "pcb":
            return
        key = (e.key or "").lower()
        if key == "f":
            self._fit_and_redraw()
        elif key in ("+", "="):
            self._zoom(1.25)
        elif key == "-":
            self._zoom(0.8)
        elif key in (" ", "space", "spacebar"):
            self._rotate_selected_component()
        elif key == "escape":
            self.options.highlight_net = ""
            self.net_filter.value = ""
            self._safe_update(self.net_filter)
            self._redraw()

    def _rotate_selected_component(self):
        if self.view_mode.value != "pcb" or self.board is None or self.drag_designator:
            return
        designator = self.options.selected_component
        if not designator and self.last_cursor is not None:
            comp = self.board.hit_component(self.last_cursor[0], self.last_cursor[1])
            if comp is not None:
                designator = comp.designator
                self.options.selected_component = designator
        comp = next((c for c in self.board.components if c.designator == designator), None)
        if comp is None:
            return
        if self.proposal_preview is not None:
            self.proposal_preview = None
            self.proposal_invalid = set()
            self.proposal_status.value = ""
            self._safe_update(self.proposal_status)
        rotate_component_90(comp, self.board, clockwise=False)
        self.simulated_routing = None
        self.selection_info.value = (
            f"已旋转 {comp.designator} ({comp.footprint or comp.name})："
            f"{comp.rotation:.0f}°（仅本地预览，未写回EDA）"
        )
        self._safe_update(self.selection_info)
        self._log(f"旋转 {comp.designator} 到 {comp.rotation:.0f}°")
        self._update_score_display()
        self._build_lists()
        self._redraw()

    def _on_canvas_resize(self, e):
        w = int(e.width or 0) - 2
        h = int(e.height or 0) - 2
        if w < 100 or h < 100 or (w == self.canvas_w and h == self.canvas_h):
            return
        if self.drag_designator:
            self.drag_designator = None
            self.drag_start_screen = None
            self.drag_last_screen = None
            self.drag_sprite_origin = None
            self.drag_sprite.visible = False
            self._safe_update(self.drag_sprite)
        self.canvas_w, self.canvas_h = w, h
        self.canvas_stack.width = w
        self.canvas_stack.height = h
        self._safe_update(self.canvas_stack)
        # 板框固定并始终适应画布，窗口最大化时保留四周留白
        self.fit_viewport()
        self._redraw()
        if self.view_mode.value == "schematic":
            self.schematic_image.width = w
            self.schematic_image.height = h
            self._safe_update(self.schematic_image)

    def _on_scroll(self, e: ft.ScrollEvent):
        if self.drag_designator or not e.scroll_delta.y:
            return
        factor = 1.15 if e.scroll_delta.y < 0 else 1 / 1.15
        self._zoom(factor, (e.local_position.x, e.local_position.y))

    def _screen_to_world(self, sx: float, sy: float) -> tuple[float, float]:
        x, y = self.viewport.to_world(sx, sy, self.canvas_w, self.canvas_h)
        if (
            self.board is not None
            and (self.options.view_side or "all") == "back"
            and self.options.mirror_back
        ):
            bx0, _, bx1, _ = self.board.bounds()
            x = 2 * ((bx0 + bx1) / 2) - x
        return x, y

    def _move_component_by(self, designator: str, dx: float, dy: float):
        if self.board is None or not dx and not dy:
            return
        comp = next((c for c in self.board.components if c.designator == designator), None)
        if comp is None:
            return
        comp.x += dx
        comp.y += dy
        seen: set[int] = set()
        pads = list(comp.pads) + [p for p in self.board.pads if p.component == designator]
        for pad in pads:
            if id(pad) in seen:
                continue
            seen.add(id(pad))
            pad.x += dx
            pad.y += dy
        for i, line in enumerate(comp.silk):
            comp.silk[i] = [(x + dx, y + dy) for x, y in line]
        update_component_bbox(comp)

    def _on_pan_start(self, e):
        if self.view_mode.value != "pcb" or self.board is None or self.render_result is None:
            return
        pos = getattr(e, "local_position", None)
        if pos is None:
            return
        name = self.render_result.hit_component(pos.x, pos.y)
        if not name:
            return
        comp = next((c for c in self.board.components if c.designator == name), None)
        if comp is None:
            return
        self.options.selected_component = name
        # 手动拖动后旧的算法提案叠加层失效，避免位置错乱
        if self.proposal_preview is not None:
            self.proposal_preview = None
            self.proposal_invalid = set()
            self.proposal_status.value = ""
            self._safe_update(self.proposal_status)
        self.simulated_routing = None
        # 拖动开始只渲染一次“不含被拖元件”的静态底图，并把被拖元件渲染成透明精灵
        try:
            base = render_board(
                self.board, self.canvas_w, self.canvas_h, self.viewport, self.options,
                routing=None, exclude_components={name},
            )
            sprite = render_component_sprite(
                self.board, name, self.canvas_w, self.canvas_h, self.viewport, self.options,
            )
        except Exception as exc:  # noqa: BLE001
            self._log(f"拖动渲染失败：{exc}")
            return
        if sprite is None:
            return
        self.drag_designator = name
        self.drag_start_screen = (pos.x, pos.y)
        self.drag_last_screen = (pos.x, pos.y)
        self.render_result = base
        self.current_display_png = base.png
        self.image.src = base.png
        self.image.width = self.canvas_w
        self.image.height = self.canvas_h
        self._safe_update(self.image)
        png, sx, sy, sw, sh = sprite
        self.drag_sprite_origin = (sx, sy)
        self.drag_sprite.src = png
        self.drag_sprite.left = sx
        self.drag_sprite.top = sy
        self.drag_sprite.width = sw
        self.drag_sprite.height = sh
        self.drag_sprite.visible = True
        self._safe_update(self.drag_sprite)
        self.selection_info.value = f"拖动 {name} 中…"
        self._safe_update(self.selection_info)

    def _on_pan(self, e: ft.DragUpdateEvent):
        if not self.drag_designator or self.drag_start_screen is None or self.drag_sprite_origin is None:
            # 板框固定：不再平移画布
            return
        pos = getattr(e, "local_position", None)
        if pos is None:
            return
        self.drag_last_screen = (pos.x, pos.y)
        dx_px = pos.x - self.drag_start_screen[0]
        dy_px = pos.y - self.drag_start_screen[1]
        # 只移动精灵控件，不重绘整张 PCB 图
        self.drag_sprite.left = self.drag_sprite_origin[0] + dx_px
        self.drag_sprite.top = self.drag_sprite_origin[1] + dy_px
        self._safe_update(self.drag_sprite)

    def _on_pan_end(self, e):
        if not self.drag_designator:
            return
        name = self.drag_designator
        pos = getattr(e, "local_position", None)
        if pos is not None:
            self.drag_last_screen = (pos.x, pos.y)
        start = self.drag_start_screen
        end = self.drag_last_screen
        self.drag_designator = None
        self.drag_start_screen = None
        self.drag_last_screen = None
        self.drag_sprite_origin = None
        self.drag_sprite.visible = False
        self._safe_update(self.drag_sprite)
        if start is not None and end is not None and self.board is not None:
            scale = self.viewport.scale or 1.0
            dx = (end[0] - start[0]) / scale
            dy = (end[1] - start[1]) / scale
            if (self.options.view_side or "all") == "back" and self.options.mirror_back:
                dx = -dx
            if abs(dx) > 1e-9 or abs(dy) > 1e-9:
                self._move_component_by(name, dx, dy)
        self._suppress_tap_until = time.time() + 0.25
        if self.board is not None:
            comp = next((c for c in self.board.components if c.designator == name), None)
            if comp is not None:
                self.selection_info.value = (
                    f"已移动 {comp.designator} ({comp.footprint or comp.name})："
                    f"X={comp.x:.2f}, Y={comp.y:.2f} mm（仅本地预览，未写回EDA）"
                )
                self._safe_update(self.selection_info)
                self._log(f"手动移动 {name} 到 X={comp.x:.2f}, Y={comp.y:.2f} mm")
        self._update_score_display()
        self._build_lists()
        self._redraw()

    def _on_tap(self, e: ft.TapEvent):
        if self.drag_designator or time.time() < self._suppress_tap_until:
            return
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
        x, y = self._screen_to_world(e.local_position.x, e.local_position.y)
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
        self.btn_export_data.visible = mode == "cli"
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
                        read_pro_pcb_cli, self.cli, self.cli_session.value or None,
                        self.pcb_selector.value or None,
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
                await self._read_via_cli()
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
            await self._read_via_cli(self.pcb_selector.value or None)

    async def _read_via_cli(self, pcb_uuid: str | None = None):
        """通过原生 CLI 读取当前或指定 PCB；连不上时自动改读本地项目备份。"""
        if self.cli is None:
            self.cli = EasyEDACli.detect()
        if self.cli is None:
            await self._read_backup(fallback="未检测到嘉立创EDA CLI，已改读本地项目备份")
            return
        self._set_status("正在通过 CLI 读取当前 PCB...", "#FFD166")
        try:
            board = await asyncio.to_thread(
                read_pro_pcb_cli, self.cli, self.cli_session.value or None, pcb_uuid
            )
            self.schematic_page_images.clear()
            self.schematic_groups_loaded = False
            self.schematic_groups = []
            self._load_board(board, f"CLI 读取完成：{len(board.components)} 个元件，{len(board.nets)} 个网络")
            await self._refresh_project_metadata()
            if self.view_mode.value == "schematic":
                await self._ensure_schematic_loaded(force=True)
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
            self.project_info = None
            self.schematic_groups = []
            self.schematic_groups_loaded = False
            self.schematic_page_images.clear()
            self.current_schematic_png = None
            self._load_board(
                board,
                f"{prefix}本地备份 {entry['time']}：{len(board.components)} 个元件，{len(board.nets)} 个网络",
            )
            if self.view_mode.value == "schematic":
                self._show_group_message("原理图读取需要先连接嘉立创EDA 专业版（原生 CLI）。")
                self._update_display_header()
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
        if self.view_mode.value == "schematic":
            if not self.current_schematic_png:
                return
            page = self._current_schematic_page()
            proj = self.project_info.name if self.project_info else "schematic"
            name = f"{proj}_{page.name if page else ''}".replace("/", "_")
            path = await self.picker.save_file(
                dialog_title="保存原理图 PNG",
                file_name=f"{name}.png",
                allowed_extensions=["png"],
                src_bytes=self.current_schematic_png,
            )
            if path:
                self._log(f"已导出原理图 PNG：{path}")
            return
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
