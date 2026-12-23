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
from metrics import compute_metrics, normalize_weights
from middleware import board_from_dict, export_project, load_dataset
from proposal import Proposal, validate_proposal
from scoring import score_layout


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
    weights: dict[str, Any] | None = None,
    simulate: bool = False,
) -> tuple[Proposal, dict[str, Any]]:
    board = board_from_dict(dataset.get("pcb") or {})
    constraints = LayoutConstraints.from_dict(dataset.get("constraints"))
    weights = normalize_weights(weights)
    prop = run_algorithm(algorithm, board, constraints, dataset=dataset, params=params or {}, timeout=timeout)
    validation = validate_proposal(board, prop, constraints)
    base_metrics = compute_metrics(board, None, constraints, weights=weights)
    new_metrics = compute_metrics(board, prop, constraints, validation=validation, weights=weights)
    base_validation = validate_proposal(board, Proposal(), constraints)
    route_original = route_proposal = None
    if simulate:
        from routing_preview import simulate_routing

        route_original = simulate_routing(board, Proposal(), constraints).summary()
        route_proposal = simulate_routing(board, prop, constraints).summary()
    score_original = score_layout(
        board, None, constraints, metrics=base_metrics, validation=base_validation,
        route_summary=route_original,
    )
    score_proposal = score_layout(
        board, prop, constraints, metrics=new_metrics, validation=validation,
        route_summary=route_proposal,
    )
    report = {
        "board": {"name": board.name, "uuid": board.uuid},
        "algorithm": prop.algorithm or algorithm,
        "params": params or {},
        "weights": weights,
        "validation": validation.to_dict(),
        "score_original": score_original,
        "score_proposal": score_proposal,
        "routing_original": route_original or {},
        "routing_proposal": route_proposal or {},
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


def compare_dataset(
    dataset: dict[str, Any],
    algorithms: list[str],
    params: dict[str, Any] | None = None,
    timeout: float = 120.0,
    weights: dict[str, Any] | None = None,
    simulate: bool = False,
) -> list[tuple[str, Proposal, dict[str, Any]]]:
    """依次运行多个算法，返回 (算法名, 提案, 报告) 列表。"""
    results: list[tuple[str, Proposal, dict[str, Any]]] = []
    for name in algorithms:
        algo = name.strip()
        if not algo:
            continue
        try:
            prop, report = evaluate_dataset(
                dataset, algo, params=params, timeout=timeout, weights=weights, simulate=simulate
            )
            results.append((algo, prop, report))
        except Exception as exc:  # noqa: BLE001
            report = {
                "board": {"name": str((dataset.get("pcb") or {}).get("name") or "")},
                "algorithm": algo,
                "params": params or {},
                "weights": normalize_weights(weights),
                "error": str(exc),
            }
            results.append((algo, Proposal(algorithm=algo), report))
    return results


def format_comparison(rows: list[dict[str, Any]]) -> str:
    lines = [
        "多算法对比（按综合代价从低到高）：",
        f"{'排名':<4} {'算法':<18} {'校验':<8} {'HPWL(mm)':>10} {'MST(mm)':>10} {'交叉':>6} {'综合代价':>10} {'改善%':>8}",
    ]
    for idx, row in enumerate(rows, 1):
        if row.get("error"):
            lines.append(f"{idx:<4} {row['algorithm']:<18} 运行失败：{row['error']}")
            continue
        lines.append(
            f"{idx:<4} {row['algorithm']:<18} {'通过' if row['validation_ok'] else '未通过':<8} "
            f"{row['hpwl_signal_mm']:>10.2f} {row['wirelength_signal_mm']:>10.2f} "
            f"{row['crossings_signal']:>6} {row['weighted_cost']:>10.2f} {row['weighted_cost_pct']:>+8.2f}"
        )
    return "\n".join(lines)


def format_report(report: dict[str, Any]) -> str:
    m0 = report["metrics_original"]
    m1 = report["metrics_proposal"]
    imp = report["improvement"]
    v = report["validation"]
    lines = [
        f"PCB：{report['board']['name']}",
        f"算法：{report['algorithm']}  参数：{report.get('params') or {}}",
        f"权重：{report.get('weights') or {}}",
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
    if report.get("score_original") and report.get("score_proposal"):
        s0 = report["score_original"]
        s1 = report["score_proposal"]
        lines.append(
            f"  布局评分：{s0['total_score']:.2f}（{s0['grade']}） → "
            f"{s1['total_score']:.2f}（{s1['grade']}）"
        )
    rp = report.get("routing_proposal") or {}
    if rp:
        lines.append(
            f"  模拟走线：完成 {rp.get('completion_rate', 0) * 100:.0f}% · "
            f"总长 {rp.get('total_length_mm', 0):.1f} mm · 过孔 {rp.get('via_count', 0)} · "
            f"拥塞 {rp.get('congestion', 0):.2f}"
        )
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
    parser.add_argument(
        "--weights", default="{}",
        help='综合代价权重 JSON，例如 \'{"crossing": 30, "move_distance": 0.5}\'',
    )
    parser.add_argument("--out", default="proposal.json", help="提案输出路径")
    parser.add_argument("--report", default="metrics.json", help="评估报告输出路径")
    parser.add_argument("--compare", action="store_true", help="运行多个算法并按综合代价排序")
    parser.add_argument("--simulate-routing", action="store_true", help="使用快速模拟走线计算可布线性评分")
    parser.add_argument(
        "--algorithms", default="noop,greedy_swap,force_directed",
        help="--compare 时运行的算法列表，逗号分隔",
    )
    parser.add_argument("--out-dir", default=".", help="--compare 时各算法提案/报告的输出目录")
    parser.add_argument("--timeout", type=float, default=120.0, help="外部算法超时时间（秒）")
    args = parser.parse_args()

    if args.list_algorithms:
        print("内置算法：" + "、".join(list_algorithms()))
        return

    try:
        params = json.loads(args.params or "{}")
        if not isinstance(params, dict):
            raise ValueError("--params 必须是 JSON 对象")
        weights = json.loads(args.weights or "{}")
        if not isinstance(weights, dict):
            raise ValueError("--weights 必须是 JSON 对象")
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

    if args.compare:
        os.makedirs(args.out_dir, exist_ok=True)
        results = compare_dataset(
            dataset, args.algorithms.split(","), params=params, timeout=args.timeout, weights=weights,
            simulate=args.simulate_routing,
        )
        rows: list[dict[str, Any]] = []
        for name, prop, report in results:
            safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in name)
            if not report.get("error"):
                prop_path = os.path.join(args.out_dir, f"proposal_{safe}.json")
                rep_path = os.path.join(args.out_dir, f"metrics_{safe}.json")
                with open(prop_path, "w", encoding="utf-8") as f:
                    json.dump(prop.to_dict(), f, ensure_ascii=False, indent=2)
                with open(rep_path, "w", encoding="utf-8") as f:
                    json.dump(report, f, ensure_ascii=False, indent=2)
                m = report["metrics_proposal"]
                rows.append({
                    "algorithm": name,
                    "validation_ok": report["validation"]["ok"],
                    "issue_count": report["validation"]["issue_count"],
                    "hpwl_signal_mm": m["hpwl_signal_mm"],
                    "wirelength_signal_mm": m["wirelength_signal_mm"],
                    "crossings_signal": m["crossings_signal"],
                    "overlap_area_mm2": m["overlap_area_mm2"],
                    "weighted_cost": m["weighted_cost"],
                    "weighted_cost_pct": report["improvement"]["weighted_cost_pct"],
                    "proposal_path": prop_path,
                    "report_path": rep_path,
                })
            else:
                rows.append({"algorithm": name, "error": report["error"]})
        rows.sort(key=lambda r: (r.get("error") is not None, r.get("weighted_cost", float("inf"))))
        with open(args.report, "w", encoding="utf-8") as f:
            json.dump({"board": dataset.get("pcb", {}).get("name"), "weights": normalize_weights(weights), "ranking": rows}, f, ensure_ascii=False, indent=2)
        print(format_comparison(rows))
        print("")
        print(f"已保存对比报告：{os.path.abspath(args.report)}")
        print(f"各算法输出目录：{os.path.abspath(args.out_dir)}")
        return

    try:
        prop, report = evaluate_dataset(
            dataset, args.algorithm, params=params, timeout=args.timeout, weights=weights,
            simulate=args.simulate_routing,
        )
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
