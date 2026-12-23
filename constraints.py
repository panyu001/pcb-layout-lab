# -*- coding: utf-8 -*-
"""PCB 布局约束模型。

把「哪些器件不能动、哪些放左侧/右侧、哪些区域禁止放置、哪些器件必须靠近」
表示为可序列化的约束对象，供布局算法与提案校验器共同使用。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from fnmatch import fnmatch
from typing import Any

from pcb_model import PcbBoard


@dataclass
class RelativeConstraint:
    """相对位置约束：A 与 B 的中心距离不超过 max_dist。"""

    a: str
    b: str
    max_dist: float
    direction: str = ""  # 可选：left/right/above/below，表示 A 相对 B 的方向

    def to_dict(self) -> dict[str, Any]:
        return {
            "a": self.a,
            "b": self.b,
            "max_dist": self.max_dist,
            "direction": self.direction,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "RelativeConstraint":
        return cls(
            a=str(data.get("a") or ""),
            b=str(data.get("b") or ""),
            max_dist=float(data.get("max_dist") or 0),
            direction=str(data.get("direction") or ""),
        )


@dataclass
class LayoutConstraints:
    """布局约束集合。

    - locked / locked_patterns: 固定不可移动的位号（支持通配符，如 J*）
    - areas: 位号或通配符 -> 目标区域
        {"kind": "left"|"right"|"top"|"bottom"|"rect", "rect": [x0,y0,x1,y1]}
    - keepouts: 禁止放置矩形列表 [[x0,y0,x1,y1], ...]（板坐标，mm）
    - board_margin: 元器件包围盒距板框的最小边距（mm）
    - relative: 相对位置规则
    """

    locked: list[str] = field(default_factory=list)
    locked_patterns: list[str] = field(default_factory=list)
    areas: dict[str, dict[str, Any]] = field(default_factory=dict)
    keepouts: list[list[float]] = field(default_factory=list)
    board_margin: float = 0.0
    relative: list[RelativeConstraint] = field(default_factory=list)

    def is_locked(self, designator: str) -> bool:
        if designator in self.locked:
            return True
        return any(fnmatch(designator, pat) for pat in self.locked_patterns)

    def area_for(self, designator: str) -> dict[str, Any] | None:
        if designator in self.areas:
            return self.areas[designator]
        for pat, area in self.areas.items():
            if ("*" in pat or "?" in pat) and fnmatch(designator, pat):
                return area
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "locked": list(self.locked),
            "locked_patterns": list(self.locked_patterns),
            "areas": {k: dict(v) for k, v in self.areas.items()},
            "keepouts": [list(k) for k in self.keepouts],
            "board_margin": self.board_margin,
            "relative": [r.to_dict() for r in self.relative],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "LayoutConstraints":
        data = data or {}
        areas = {}
        for key, value in (data.get("areas") or {}).items():
            if isinstance(value, dict):
                areas[str(key)] = {
                    "kind": str(value.get("kind") or "rect"),
                    **({"rect": [float(v) for v in value.get("rect") or []]} if value.get("rect") else {}),
                }
        return cls(
            locked=[str(x) for x in (data.get("locked") or [])],
            locked_patterns=[str(x) for x in (data.get("locked_patterns") or [])],
            areas=areas,
            keepouts=[[float(v) for v in k] for k in (data.get("keepouts") or []) if len(k) == 4],
            board_margin=float(data.get("board_margin", 0.0)),
            relative=[
                RelativeConstraint.from_dict(r)
                for r in (data.get("relative") or [])
                if isinstance(r, dict)
            ],
        )


# 自动锁定规则：大接插件、连接器、安装孔等通常不应被自动布局移动
_CONNECTOR_FOOTPRINT_HINTS = (
    "CONN", "XH-", "PH-", "TYPE-C", "USB", "DB125", "TERMINAL", "HDR",
    "HEADER", "SOCKET", "RJ45", "HDMI", "FPC", "SIM", "SD-", "PJ-",
)
_AUTO_LOCK_PREFIXES = ("J", "CN", "CON", "H", "MH", "FID", "TP")


def auto_locked_designators(board: PcbBoard) -> list[str]:
    """根据位号前缀与封装关键词推断应当默认锁定的器件。"""
    locked: list[str] = []
    for comp in board.components:
        des = (comp.designator or "").upper()
        fp = (comp.footprint or "").upper()
        name = (comp.name or "").upper()
        if any(des.startswith(p) for p in _AUTO_LOCK_PREFIXES):
            locked.append(comp.designator)
            continue
        haystack = f"{fp} {name}"
        if any(hint in haystack for hint in _CONNECTOR_FOOTPRINT_HINTS):
            locked.append(comp.designator)
    return sorted(set(locked))


def default_constraints(board: PcbBoard) -> LayoutConstraints:
    """当前项目的默认约束：自动锁定连接器/接插件。"""
    locked = auto_locked_designators(board)
    return LayoutConstraints(
        locked=locked,
        locked_patterns=["J*", "CN*", "MH*", "FID*"],
        board_margin=0.0,
    )


def load_constraints(path: str) -> LayoutConstraints:
    import json

    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    return LayoutConstraints.from_dict(data)


def save_constraints(constraints: LayoutConstraints, path: str) -> None:
    import json

    with open(path, "w", encoding="utf-8") as f:
        json.dump(constraints.to_dict(), f, ensure_ascii=False, indent=2)
