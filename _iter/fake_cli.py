# -*- coding: utf-8 -*-
"""临时桩程序：模拟 easyeda-pro CLI 的输出，用于验证应用的 CLI 通路。"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import easyeda_client as ec


def build_payload():
    board = ec.make_demo_board()
    comps, pads = [], []
    for c in board.components:
        c_pads = []
        for p in c.pads:
            pid = f"{c.designator}_{p.number}"
            c_pads.append({
                "id": pid, "parentId": c.designator, "number": p.number,
                "x": p.x / ec.MIL_TO_MM, "y": -p.y / ec.MIL_TO_MM,
                "shape": ["RECTANGLE", p.width / ec.MIL_TO_MM, p.height / ec.MIL_TO_MM],
                "net": p.net, "rotation": 0, "layer": 11,
            })
            pads.append(c_pads[-1])
        comps.append({
            "id": c.designator, "designator": c.designator, "name": c.name,
            "footprint": c.footprint, "x": c.x / ec.MIL_TO_MM, "y": -c.y / ec.MIL_TO_MM,
            "rotation": 0, "layer": 1, "pads": c_pads,
        })
    return {
        "format": "easyeda-pro-v1",
        "project": {"name": "CLI_Demo_Board"},
        "pcb": {"name": "PCB_来自原生CLI"},
        "unit": "mil",
        "nets": sorted({p.net for p in board.pads if p.net}),
        "components": comps,
        "standalonePads": [],
        "tracks": [{"x1": p1[0] / ec.MIL_TO_MM, "y1": -p1[1] / ec.MIL_TO_MM,
                    "x2": p2[0] / ec.MIL_TO_MM, "y2": -p2[1] / ec.MIL_TO_MM,
                    "width": 12, "layer": 1, "net": net}
                   for net, p1, p2 in [(t.net, t.points[0], t.points[-1]) for t in board.tracks]],
        "vias": [{"x": v.x / ec.MIL_TO_MM, "y": -v.y / ec.MIL_TO_MM,
                  "diameter": v.diameter / ec.MIL_TO_MM, "hole": v.hole / ec.MIL_TO_MM, "net": v.net}
                 for v in board.vias],
        "outline": [[x / ec.MIL_TO_MM, -y / ec.MIL_TO_MM] for x, y in board.outline],
    }


def main():
    args = sys.argv[1:]
    value = None
    if args[:1] == ["doctor"]:
        value = {"endpoint": "JLCEDAPro077acfdb", "connected": True,
                 "bridgeVersion": "4.1.128", "versionMatch": True, "resultChannel": True}
    elif args[:2] == ["session", "list"]:
        value = [
            {"sessionId": "9aca2242-79bb-4e2b-9d03-754316927f96", "renderId": 1,
             "status": "alive", "headless": False, "origin": "user",
             "path": r"C:\Users\Panyu\Documents\EasyEDA-Pro\projects\Demo\Demo.eprj3",
             "title": "冷镜式露点传感器pcb设计_布局整理 | 嘉立创EDA(专业版)"},
        ]
    elif args[:1] == ["invoke"]:
        value = build_payload()
    elif args[:2] == ["mode", "query"]:
        value = {"mode": "ONLINE"}
    print(json.dumps({"ok": True, "value": value, "logs": [], "durationMs": 12}, ensure_ascii=False))


if __name__ == "__main__":
    main()
