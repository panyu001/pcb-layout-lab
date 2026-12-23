# -*- coding: utf-8 -*-
"""嘉立创EDA 中间件数据层：统一项目数据导出 / 读取 / BOM / 网络表。

作为 EDA 与 Python/AI 算法之间的桥：
- 从嘉立创EDA 读取 PCB、原理图、网表与默认约束；
- 输出统一的 JSON 数据包（jlc-eda-middleware-v1）；
- 提供 BOM / 网络表 CSV 导出与基础数据校验。

命令行：
    python middleware.py --out project_data.json --pcb PCB2_1
    python middleware.py --out project_data.json --bom-csv bom.csv --netlist-csv nets.csv
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import os
from typing import Any

from constraints import LayoutConstraints, default_constraints
from easyeda_client import EasyEDACli, EasyEDAError, read_pro_pcb_cli
from pcb_model import Component, Pad, PcbBoard, Track, Via, update_component_bbox
from schematic_grouping import (
    ProjectInfo,
    analyze_schematic,
    groups_to_dict,
    read_project_info,
    resolve_session_id,
)

FORMAT = "jlc-eda-middleware-v1"


# --------------------------------------------------------------------------- #
# PCB 模型 <-> 字典
# --------------------------------------------------------------------------- #


def _pad_to_dict(p: Pad) -> dict[str, Any]:
    return {
        "number": p.number,
        "x": round(p.x, 4),
        "y": round(p.y, 4),
        "width": round(p.width, 4),
        "height": round(p.height, 4),
        "rotation": round(p.rotation, 3),
        "net": p.net,
        "shape": p.shape,
        "component": p.component,
        "layer": p.layer,
    }


def _pad_from_dict(d: dict[str, Any]) -> Pad:
    return Pad(
        number=str(d.get("number") or ""),
        x=float(d.get("x") or 0),
        y=float(d.get("y") or 0),
        width=float(d.get("width") or 0),
        height=float(d.get("height") or 0),
        rotation=float(d.get("rotation") or 0),
        net=str(d.get("net") or ""),
        shape=str(d.get("shape") or "RECT"),
        component=str(d.get("component") or ""),
        layer=d.get("layer", 11),
    )


def board_to_dict(board: PcbBoard) -> dict[str, Any]:
    components = []
    for c in board.components:
        components.append({
            "id": c.id,
            "designator": c.designator,
            "name": c.name,
            "footprint": c.footprint,
            "x": round(c.x, 4),
            "y": round(c.y, 4),
            "rotation": round(c.rotation, 3),
            "layer": c.layer,
            "width": round(c.width, 4),
            "height": round(c.height, 4),
            "bbox": [round(v, 4) for v in c.bbox],
            "pads": [_pad_to_dict(p) for p in c.pads],
        })
    return {
        "name": board.name,
        "uuid": board.uuid,
        "project": board.project,
        "source": board.source,
        "bounds": [round(v, 4) for v in board.bounds()],
        "outline": [[round(x, 4), round(y, 4)] for x, y in board.outline],
        "components": components,
        "pads": [_pad_to_dict(p) for p in board.pads],
        "nets": list(board.nets),
        "tracks": [
            {
                "points": [[round(x, 4), round(y, 4)] for x, y in t.points],
                "width": round(t.width, 4),
                "layer": t.layer,
                "net": t.net,
            }
            for t in board.tracks
        ],
        "vias": [
            {
                "x": round(v.x, 4),
                "y": round(v.y, 4),
                "diameter": round(v.diameter, 4),
                "hole": round(v.hole, 4),
                "net": v.net,
            }
            for v in board.vias
        ],
    }


def board_from_dict(data: dict[str, Any]) -> PcbBoard:
    board = PcbBoard(
        project=str(data.get("project") or ""),
        name=str(data.get("name") or ""),
        uuid=str(data.get("uuid") or ""),
        source=str(data.get("source") or ""),
        outline=[(float(p[0]), float(p[1])) for p in (data.get("outline") or []) if len(p) >= 2],
        nets=[str(n) for n in (data.get("nets") or [])],
    )
    all_pads: list[Pad] = []
    for cd in data.get("components") or []:
        pads = [_pad_from_dict(p) for p in (cd.get("pads") or [])]
        comp = Component(
            id=str(cd.get("id") or ""),
            designator=str(cd.get("designator") or ""),
            name=str(cd.get("name") or ""),
            footprint=str(cd.get("footprint") or ""),
            x=float(cd.get("x") or 0),
            y=float(cd.get("y") or 0),
            rotation=float(cd.get("rotation") or 0),
            layer=cd.get("layer", 1),
            width=float(cd.get("width") or 0),
            height=float(cd.get("height") or 0),
            pads=pads,
        )
        bbox = cd.get("bbox")
        if isinstance(bbox, list) and len(bbox) == 4:
            comp.bbox = tuple(float(v) for v in bbox)  # type: ignore[assignment]
        else:
            update_component_bbox(comp)
        board.components.append(comp)
        all_pads.extend(pads)
    # 板级焊盘列表：保留与元件焊盘的共享引用；若数据中另有独立焊盘则补上
    board.pads = all_pads
    if not all_pads:
        board.pads = [_pad_from_dict(p) for p in (data.get("pads") or [])]
    board.tracks = [
        Track(
            points=[(float(p[0]), float(p[1])) for p in (td.get("points") or []) if len(p) >= 2],
            width=float(td.get("width") or 0.25),
            layer=td.get("layer", 1),
            net=str(td.get("net") or ""),
        )
        for td in (data.get("tracks") or [])
    ]
    board.vias = [
        Via(
            x=float(vd.get("x") or 0),
            y=float(vd.get("y") or 0),
            diameter=float(vd.get("diameter") or 0.6),
            hole=float(vd.get("hole") or 0.3),
            net=str(vd.get("net") or ""),
        )
        for vd in (data.get("vias") or [])
    ]
    return board


# --------------------------------------------------------------------------- #
# 项目数据导出
# --------------------------------------------------------------------------- #


def _match_schematic_groups(board: PcbBoard, groups) -> tuple[str, list[dict[str, Any]], dict[str, str]]:
    """把原理图分组映射到当前 PCB：选择与板子位号重合度最高的原理图。"""
    board_map = {c.designator: c for c in board.components}
    by_sch: dict[str, list] = {}
    for g in groups:
        by_sch.setdefault(g.schematic, []).append(g)
    best_sch = ""
    best_overlap = -1
    for sch, glist in by_sch.items():
        des = {c.designator for g in glist for c in g.components if c.designator in board_map}
        if len(des) > best_overlap:
            best_overlap = len(des)
            best_sch = sch

    mapped_groups: list[dict[str, Any]] = []
    comp_to_group: dict[str, str] = {}
    for g in by_sch.get(best_sch, []):
        matched = []
        for sc in g.components:
            comp = board_map.get(sc.designator)
            if comp is None:
                continue
            matched.append(sc.designator)
            comp_to_group.setdefault(sc.designator, g.name)
        if not matched:
            continue
        boxes = [board_map[d].bbox for d in matched]
        bbox = [
            round(min(b[0] for b in boxes), 3),
            round(min(b[1] for b in boxes), 3),
            round(max(b[2] for b in boxes), 3),
            round(max(b[3] for b in boxes), 3),
        ]
        mapped_groups.append({
            "name": g.name,
            "page": g.page,
            "schematic": g.schematic,
            "reason": g.reason,
            "components": matched,
            "signal_nets": g.signal_nets,
            "bbox": bbox,
            "center": [round((bbox[0] + bbox[2]) / 2, 3), round((bbox[1] + bbox[3]) / 2, 3)],
        })
    return best_sch, mapped_groups, comp_to_group


def export_project(
    cli: EasyEDACli,
    session_id: str | None = None,
    pcb_uuid: str | None = None,
    pcb_name: str | None = None,
    include_schematic: bool = True,
    include_all_pcbs: bool = False,
) -> dict[str, Any]:
    """读取当前项目并构建统一数据集（jlc-eda-middleware-v1）。"""
    sid = resolve_session_id(cli, session_id)
    info: ProjectInfo = read_project_info(cli, sid)

    target_uuid = pcb_uuid
    if not target_uuid and pcb_name:
        for p in info.pcb_items:
            if p.name == pcb_name or p.uuid == pcb_name:
                target_uuid = p.uuid
                break
        if not target_uuid:
            raise EasyEDAError(f"项目中找不到 PCB：{pcb_name}")
    board = read_pro_pcb_cli(cli, sid, target_uuid)
    if not board.uuid:
        board.uuid = target_uuid or ""

    dataset: dict[str, Any] = {
        "format": FORMAT,
        "version": 1,
        "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "project": {
            "uuid": info.uuid,
            "name": info.name,
            "boards": [{"uuid": p.uuid, "name": p.name} for p in info.pcb_items],
            "schematics": info.schematics,
            "pages": [
                {
                    "uuid": p.uuid,
                    "name": p.name,
                    "schematic": p.schematic_name,
                    "width": p.width,
                    "height": p.height,
                }
                for p in info.pages
            ],
        },
        "pcb": board_to_dict(board),
        "constraints": default_constraints(board).to_dict(),
        "schematics": {"pages": [], "groups": []},
        "pcb_groups": [],
        "board_component_to_group": {},
    }

    if include_schematic:
        try:
            _info2, groups = analyze_schematic(cli, sid)
            gdict = groups_to_dict(info, groups)
            dataset["schematics"] = {
                "pages": gdict["project"]["pages"],
                "groups": gdict["groups"],
            }
            matched_sch, mapped, mapping = _match_schematic_groups(board, groups)
            dataset["pcb_groups"] = mapped
            dataset["board_component_to_group"] = mapping
            dataset["matched_schematic"] = matched_sch
        except Exception as exc:  # noqa: BLE001
            dataset["schematics_error"] = str(exc)

    if include_all_pcbs:
        boards: dict[str, Any] = {}
        for p in info.pcb_items:
            if p.uuid == board.uuid:
                boards[p.uuid] = dataset["pcb"]
                continue
            try:
                b = read_pro_pcb_cli(cli, sid, p.uuid)
                boards[p.uuid] = board_to_dict(b)
            except Exception as exc:  # noqa: BLE001
                boards[p.uuid] = {"name": p.name, "uuid": p.uuid, "error": str(exc)}
        dataset["pcbs"] = boards

    return dataset


def save_dataset(dataset: dict[str, Any], path: str) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(dataset, f, ensure_ascii=False, indent=2)


def load_dataset(path: str) -> dict[str, Any]:
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict) or data.get("format") != FORMAT:
        raise ValueError(f"不是有效的 {FORMAT} 数据文件：{path}")
    return data


def validate_dataset(dataset: dict[str, Any]) -> list[str]:
    """对数据集做基础一致性检查，返回警告列表。"""
    warnings: list[str] = []
    pcb = dataset.get("pcb") or {}
    comps = pcb.get("components") or []
    des_list = [str(c.get("designator") or "") for c in comps]
    if len(des_list) != len(set(des_list)):
        warnings.append("PCB 中存在重复位号")
    known = set(des_list)
    for c in comps:
        if not c.get("designator"):
            warnings.append("存在空位号元件")
        for pad in c.get("pads") or []:
            if pad.get("component") and pad.get("component") not in known:
                warnings.append(f"焊盘引用了不存在的元件：{pad.get('component')}")
    nets = set(str(n) for n in (pcb.get("nets") or []))
    pad_nets = {str(p.get("net")) for p in (pcb.get("pads") or []) if p.get("net")}
    missing = sorted(pad_nets - nets)
    if missing:
        warnings.append(f"{len(missing)} 个焊盘网络未出现在 nets 列表中：{', '.join(missing[:5])}")
    for g in dataset.get("pcb_groups") or []:
        for d in g.get("components") or []:
            if d not in known:
                warnings.append(f"分组 {g.get('name')} 引用了不存在的位号 {d}")
    return warnings


# --------------------------------------------------------------------------- #
# CSV 导出
# --------------------------------------------------------------------------- #


def export_bom_csv(dataset: dict[str, Any], path: str) -> None:
    comps = (dataset.get("pcb") or {}).get("components") or []
    groups: dict[tuple[str, str, str], list[str]] = {}
    for c in comps:
        key = (
            str(c.get("name") or ""),
            str(c.get("footprint") or ""),
            str(c.get("value") or ""),
        )
        groups.setdefault(key, []).append(str(c.get("designator") or ""))
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["位号", "型号/值", "封装", "数量"])
        for (name, footprint, value), des in sorted(groups.items(), key=lambda kv: kv[1][0]):
            writer.writerow([", ".join(sorted(des)), value or name, footprint, len(des)])


def export_netlist_csv(dataset: dict[str, Any], path: str) -> None:
    pcb = dataset.get("pcb") or {}
    comps = {c.get("designator"): c for c in (pcb.get("components") or [])}
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["网络", "元件位号", "焊盘号"])
        for pad in pcb.get("pads") or []:
            net = str(pad.get("net") or "")
            if not net:
                continue
            comp = str(pad.get("component") or "")
            if not comp:
                for c in comps.values():
                    if any(p.get("number") == pad.get("number") and p.get("x") == pad.get("x") for p in c.get("pads") or []):
                        comp = str(c.get("designator") or "")
                        break
            writer.writerow([net, comp, pad.get("number") or ""])


# --------------------------------------------------------------------------- #
# 命令行入口
# --------------------------------------------------------------------------- #


def main() -> None:
    parser = argparse.ArgumentParser(description="导出嘉立创EDA 当前项目为统一中间件数据包")
    parser.add_argument("--out", default="project_data.json", help="输出 JSON 路径")
    parser.add_argument("--pcb", default=None, help="PCB 名称或 uuid（默认当前打开的 PCB）")
    parser.add_argument("--session", default=None, help="编辑器会话 ID")
    parser.add_argument("--no-schematic", action="store_true", help="不读取原理图与分组")
    parser.add_argument("--all-pcbs", action="store_true", help="同时导出项目内所有 PCB 几何")
    parser.add_argument("--bom-csv", default=None, help="导出 BOM CSV 路径")
    parser.add_argument("--netlist-csv", default=None, help="导出网络表 CSV 路径")
    args = parser.parse_args()

    cli = EasyEDACli.detect()
    if cli is None:
        raise SystemExit("未检测到嘉立创EDA 专业版 CLI（lceda-pro / easyeda-pro）")
    try:
        dataset = export_project(
            cli,
            session_id=args.session,
            pcb_name=args.pcb,
            include_schematic=not args.no_schematic,
            include_all_pcbs=args.all_pcbs,
        )
    except EasyEDAError as exc:
        raise SystemExit(f"导出失败：{exc}")

    save_dataset(dataset, args.out)
    warnings = validate_dataset(dataset)
    pcb = dataset["pcb"]
    print(f"项目：{dataset['project']['name']}")
    print(f"PCB：{pcb['name']} · 元件 {len(pcb['components'])} · 焊盘 {len(pcb['pads'])} · 网络 {len(pcb['nets'])}")
    if dataset.get("pcb_groups"):
        print(f"原理图分组：{len(dataset['pcb_groups'])} 组（匹配原理图 {dataset.get('matched_schematic', '')}）")
    print(f"默认约束：锁定 {len(dataset['constraints']['locked'])} 个器件")
    print(f"已导出：{args.out}")
    if warnings:
        print(f"数据校验警告（{len(warnings)}）：")
        for w in warnings[:10]:
            print("  -", w)
    else:
        print("数据校验：通过")

    if args.bom_csv:
        export_bom_csv(dataset, args.bom_csv)
        print(f"已导出 BOM：{args.bom_csv}")
    if args.netlist_csv:
        export_netlist_csv(dataset, args.netlist_csv)
        print(f"已导出网络表：{args.netlist_csv}")


if __name__ == "__main__":
    main()
