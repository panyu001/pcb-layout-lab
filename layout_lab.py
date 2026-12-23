# -*- coding: utf-8 -*-
"""布局算法实验台（CLI）。

读取统一项目数据集（或直接从嘉立创EDA 实时导出），运行布局算法，
校验提案合法性，计算原始 vs 提案指标，并输出提案与评估报告。

示例：
    python layout_lab.py --algorithm force_directed --out proposal.json --report metrics.json
    python layout_lab.py --input project_data.json --algorithm noop
    python layout_lab.py --input project_data.json --algorithm ./my_algo.py
"""

from __future__ import annotations

import argparse
import json
import os
from typing import Any

from constraints import LayoutConstraints, load_constraints
from easyeda_client import EasyEDACli, EasyEDAError
from layout_algorithms import list_algorithms, run_algorithm
from metrics import compute_metrics
from middleware import board_from_dict, export_project, load_dataset
from proposal import Proposal, validate_proposal


def _improvement(before: float, after: float) -> float:
    if abs(before) < 1e-9:
        return 0.0
    return round((before - after) / before * 100.0, 2)


def _issues_summary(issues: list[dict[str, Any]]) -> dict[str, int]:
    summary: dict[str, int] = {}
    for item in issues:
        key = str(item.get("type") or "unknown")
        summary[key] = summary.get(key, 0) + 1
    return summary


def evaluate_dataset(
    dataset: dict[str, Any],
    algorithm: str,
    params: dict[str, Any] | None = None,
    timeout: float = 120.0,
) -> tuple[Proposal, dict[str, Any]]:
    board = board_from_dict(dataset.get("pcb") or {})
    constraints = LayoutConstraints.from_dict(dataset.get("constraints"))
    prop = run_algorithm(algorithm, board, constraints, dataset=dataset, params=params or {}, timeout=timeout)
    validation = validate_proposal(board, prop, constraints)
    base_metrics = compute_metrics(board, None, constraints)
    new_metrics = compute_metrics(board, prop, constraints, validation=validation)
    report = {
        "board": {"name": board.name, "uuid": board.uuid},
        "algorithm": prop.algorithm or algorithm,
        "params": params or {},
        "validation": validation.to_dict(),
        "issues_by_type": _issues_summary(validation.issues),
        "metrics_original": base_metrics,
        "metrics_proposal": new_metrics,
        "improvement": {
            "hpwl_signal_pct": _improvement(base_metrics["hpwl_signal_mm"], new_metrics["hpwl_signal_mm"]),
            "wirelength_signal_pct": _improvement(
                base_metrics["wirelength_signal_mm"], new_metrics["wirelength_signal_mm"]
            ),
            "weighted_cost_pct": _improvement(
                base_metrics["weighted_cost"], new_metrics["weighted_cost"]
            ),
            "crossings_delta": new_metrics["crossings_signal"] - base_metrics["crossings_signal"],
            "overlap_area_delta": round(
                new_metrics["overlap_area_mm2"] - base_metrics["overlap_area_mm2"], 3
            ),
        },
    }
    return prop, report


def format_report(report: dict[str, Any]) -> str:
    m0 = report["metrics_original"]
    m1 = report["metrics_proposal"]
    imp = report["improvement"]
    v = report["validation"]
    lines = [
        f"PCB：{report['board']['name']}",
        f"算法：{report['algorithm']}  参数：{report.get('params') or {}}",
        f"校验：{'通过' if v['ok'] else '未通过'} · 问题 {v['issue_count']} 项"
        + (f"（{report['issues_by_type']}）" if report["issues_by_type"] else ""),
        "",
        "指标对比（原始 → 提案）：",
        f"  信号网络 HPWL：{m0['hpwl_signal_mm']:.2f} → {m1['hpwl_signal_mm']:.2f} mm（{imp['hpwl_signal_pct']:+.2f}%）",
        f"  信号网络 MST 线长：{m0['wirelength_signal_mm']:.2f} → {m1['wirelength_signal_mm']:.2f} mm（{imp['wirelength_signal_pct']:+.2f}%）",
        f"  飞线交叉数：{m0['crossings_signal']} → {m1['crossings_signal']}（{imp['crossings_delta']:+d}）",
        f"  重叠面积：{m0['overlap_area_mm2']:.3f} → {m1['overlap_area_mm2']:.3f} mm²",
        f"  约束违反：{m0['constraint_violations']} → {m1['constraint_violations']}",
        f"  移动元件：{m1['moved_count']} 个，累计位移 {m1['moved_distance_mm']:.2f} mm",
        f"  综合代价：{m0['weighted_cost']:.2f} → {m1['weighted_cost']:.2f}（{imp['weighted_cost_pct']:+.2f}%）",
    ]
    if v["issues"]:
        lines.append("")
        lines.append("主要问题：")
        for item in v["issues"][:8]:
            lines.append("  - " + str(item.get("message") or item))
        if len(v["issues"]) > 8:
            lines.append(f"  ... 其余 {len(v['issues']) - 8} 项见报告 JSON")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="嘉立创EDA 布局算法实验台")
    parser.add_argument("--list-algorithms", action="store_true", help="列出内置算法")
    parser.add_argument("--input", default=None, help="中间件数据包 project_data.json；不传则实时从 EDA 导出")
    parser.add_argument("--pcb", default=None, help="实时导出时指定 PCB 名称或 uuid")
    parser.add_argument("--session", default=None, help="编辑器会话 ID")
    parser.add_argument("--no-schematic", action="store_true", help="实时导出时不读取原理图分组")
    parser.add_argument("--algorithm", default="force_directed", help="内置算法名或外部 Python 脚本路径")
    parser.add_argument("--params", default="{}", help='算法参数 JSON，例如 \'{"iterations": 80}\'')
    parser.add_argument("--constraints", default=None, help="外部约束 JSON 文件（覆盖数据集中的 constraints）")
    parser.add_argument("--out", default="proposal.json", help="提案输出路径")
    parser.add_argument("--report", default="metrics.json", help="评估报告输出路径")
    parser.add_argument("--timeout", type=float, default=120.0, help="外部算法超时时间（秒）")
    args = parser.parse_args()

    if args.list_algorithms:
        print("内置算法：" + "、".join(list_algorithms()))
        return

    try:
        params = json.loads(args.params or "{}")
        if not isinstance(params, dict):
            raise ValueError("--params 必须是 JSON 对象")
    except Exception as exc:  # noqa: BLE001
        raise SystemExit(f"参数解析失败：{exc}")

    if args.input:
        try:
            dataset = load_dataset(args.input)
        except Exception as exc:  # noqa: BLE001
            raise SystemExit(f"读取数据集失败：{exc}")
    else:
        cli = EasyEDACli.detect()
        if cli is None:
            raise SystemExit("未检测到嘉立创EDA 专业版 CLI，请使用 --input 指定已有数据包")
        try:
            dataset = export_project(
                cli,
                session_id=args.session,
                pcb_name=args.pcb,
                include_schematic=not args.no_schematic,
            )
        except EasyEDAError as exc:
            raise SystemExit(f"实时导出失败：{exc}")

    if args.constraints:
        try:
            dataset["constraints"] = load_constraints(args.constraints).to_dict()
        except Exception as exc:  # noqa: BLE001
            raise SystemExit(f"读取约束文件失败：{exc}")

    try:
        prop, report = evaluate_dataset(dataset, args.algorithm, params=params, timeout=args.timeout)
    except Exception as exc:  # noqa: BLE001
        raise SystemExit(f"算法运行失败：{exc}")

    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(prop.to_dict(), f, ensure_ascii=False, indent=2)
    with open(args.report, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    print(format_report(report))
    print("")
    print(f"已保存提案：{os.path.abspath(args.out)}")
    print(f"已保存报告：{os.path.abspath(args.report)}")


if __name__ == "__main__":
    main()
