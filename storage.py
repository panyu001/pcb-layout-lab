# -*- coding: utf-8 -*-
"""布局版本存储系统。

使用 SQLite 保存版本索引，使用 JSON 快照保存每个版本的完整数据：
PCB、布局提案、约束、指标与评分。支持列表、加载、版本差异对比。

默认目录：~/.jlc-eda-layout/history
可通过环境变量 JLC_EDA_HISTORY_DIR 或构造函数参数指定其他目录。
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
import shutil
import sqlite3
from typing import Any

from constraints import LayoutConstraints
from middleware import board_from_dict, board_to_dict
from pcb_model import PcbBoard
from proposal import Proposal, target_state


def default_history_dir() -> Path:
    env = os.environ.get("JLC_EDA_HISTORY_DIR")
    if env:
        return Path(env)
    return Path.home() / ".jlc-eda-layout" / "history"


def _now() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def _sha256(data: Any) -> str:
    payload = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _safe_name(text: str) -> str:
    cleaned = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in (text or "board"))
    return cleaned.strip("._") or "board"


@dataclass
class VersionRecord:
    id: int
    created_at: str
    parent_id: int | None
    board_uuid: str
    board_name: str
    kind: str
    algorithm: str
    params: dict[str, Any] = field(default_factory=dict)
    note: str = ""
    tags: list[str] = field(default_factory=list)
    board_hash: str = ""
    proposal_hash: str = ""
    metrics: dict[str, Any] = field(default_factory=dict)
    score: dict[str, Any] = field(default_factory=dict)
    snapshot_dir: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "created_at": self.created_at,
            "parent_id": self.parent_id,
            "board_uuid": self.board_uuid,
            "board_name": self.board_name,
            "kind": self.kind,
            "algorithm": self.algorithm,
            "params": self.params,
            "note": self.note,
            "tags": self.tags,
            "board_hash": self.board_hash,
            "proposal_hash": self.proposal_hash,
            "metrics": self.metrics,
            "score": self.score,
            "snapshot_dir": self.snapshot_dir,
        }

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "VersionRecord":
        return cls(
            id=int(row["id"]),
            created_at=str(row["created_at"]),
            parent_id=int(row["parent_id"]) if row["parent_id"] is not None else None,
            board_uuid=str(row["board_uuid"] or ""),
            board_name=str(row["board_name"] or ""),
            kind=str(row["kind"] or "manual"),
            algorithm=str(row["algorithm"] or ""),
            params=json.loads(row["params_json"] or "{}"),
            note=str(row["note"] or ""),
            tags=json.loads(row["tags_json"] or "[]"),
            board_hash=str(row["board_hash"] or ""),
            proposal_hash=str(row["proposal_hash"] or ""),
            metrics=json.loads(row["metrics_json"] or "{}"),
            score=json.loads(row["score_json"] or "{}"),
            snapshot_dir=str(row["snapshot_dir"] or ""),
        )


class VersionStore:
    def __init__(self, base_dir: str | Path | None = None):
        self.base_dir = Path(base_dir) if base_dir else default_history_dir()
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.base_dir / "layout_history.db"
        self.snapshots_dir = self.base_dir / "snapshots"
        self.snapshots_dir.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS versions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    parent_id INTEGER,
                    board_uuid TEXT,
                    board_name TEXT,
                    kind TEXT,
                    algorithm TEXT,
                    params_json TEXT,
                    note TEXT,
                    tags_json TEXT,
                    board_hash TEXT,
                    proposal_hash TEXT,
                    metrics_json TEXT,
                    score_json TEXT,
                    snapshot_dir TEXT
                )
                """
            )
            conn.commit()

    def save_version(
        self,
        board: PcbBoard,
        proposal: Proposal | dict | None = None,
        constraints: LayoutConstraints | dict | None = None,
        metrics: dict[str, Any] | None = None,
        score: dict[str, Any] | None = None,
        kind: str = "manual",
        algorithm: str = "",
        params: dict[str, Any] | None = None,
        note: str = "",
        tags: list[str] | None = None,
        parent_id: int | None = None,
        preview_png: bytes | None = None,
    ) -> VersionRecord:
        board_json = board_to_dict(board)
        prop = Proposal.from_dict(proposal) if proposal is not None else None
        proposal_json = prop.to_dict() if prop is not None else None
        if isinstance(constraints, LayoutConstraints):
            constraints_json = constraints.to_dict()
        elif isinstance(constraints, dict):
            constraints_json = LayoutConstraints.from_dict(constraints).to_dict()
        else:
            constraints_json = LayoutConstraints().to_dict()
        metrics = dict(metrics or {})
        score = dict(score or {})
        params = dict(params or {})
        tags = [str(t) for t in (tags or [])]
        board_hash = _sha256(board_json)
        proposal_hash = _sha256(proposal_json) if proposal_json is not None else ""
        algorithm = algorithm or (prop.algorithm if prop is not None else "")

        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO versions (
                    created_at, parent_id, board_uuid, board_name, kind, algorithm,
                    params_json, note, tags_json, board_hash, proposal_hash,
                    metrics_json, score_json, snapshot_dir
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    _now(), parent_id, board.uuid, board.name, kind, algorithm,
                    json.dumps(params, ensure_ascii=False),
                    note,
                    json.dumps(tags, ensure_ascii=False),
                    board_hash, proposal_hash,
                    json.dumps(metrics, ensure_ascii=False),
                    json.dumps(score, ensure_ascii=False),
                    "",
                ),
            )
            version_id = int(cur.lastrowid)
            conn.commit()

        snap_dir = self.snapshots_dir / _safe_name(board.uuid or board.name) / f"{version_id:06d}"
        snap_dir.mkdir(parents=True, exist_ok=True)
        self._write_json(snap_dir / "board.json", board_json)
        if proposal_json is not None:
            self._write_json(snap_dir / "proposal.json", proposal_json)
        self._write_json(snap_dir / "constraints.json", constraints_json)
        self._write_json(snap_dir / "metrics.json", metrics)
        self._write_json(snap_dir / "score.json", score)
        self._write_json(
            snap_dir / "meta.json",
            {
                "id": version_id,
                "kind": kind,
                "algorithm": algorithm,
                "params": params,
                "note": note,
                "tags": tags,
                "parent_id": parent_id,
                "board_uuid": board.uuid,
                "board_name": board.name,
            },
        )
        if preview_png:
            (snap_dir / "preview.png").write_bytes(preview_png)

        with self._connect() as conn:
            conn.execute("UPDATE versions SET snapshot_dir = ? WHERE id = ?", (str(snap_dir), version_id))
            conn.commit()
            row = conn.execute("SELECT * FROM versions WHERE id = ?", (version_id,)).fetchone()
        return VersionRecord.from_row(row)

    @staticmethod
    def _write_json(path: Path, data: Any) -> None:
        with path.open("w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)

    @staticmethod
    def _read_json(path: Path, default: Any = None) -> Any:
        if not path.is_file():
            return default
        with path.open("r", encoding="utf-8") as f:
            return json.load(f)

    def list_versions(self, board_uuid: str | None = None, limit: int = 200) -> list[VersionRecord]:
        with self._connect() as conn:
            if board_uuid:
                rows = conn.execute(
                    "SELECT * FROM versions WHERE board_uuid = ? ORDER BY id DESC LIMIT ?",
                    (board_uuid, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM versions ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
        return [VersionRecord.from_row(r) for r in rows]

    def get_version(self, version_id: int) -> VersionRecord:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM versions WHERE id = ?", (version_id,)).fetchone()
        if row is None:
            raise KeyError(f"版本不存在：{version_id}")
        return VersionRecord.from_row(row)

    def load_version(self, version_id: int) -> dict[str, Any]:
        record = self.get_version(version_id)
        snap = Path(record.snapshot_dir)
        board_json = self._read_json(snap / "board.json", {}) or {}
        proposal_json = self._read_json(snap / "proposal.json")
        constraints_json = self._read_json(snap / "constraints.json", {}) or {}
        metrics_json = self._read_json(snap / "metrics.json", {}) or {}
        score_json = self._read_json(snap / "score.json", {}) or {}
        return {
            "record": record,
            "board": board_from_dict(board_json),
            "proposal": Proposal.from_dict(proposal_json) if proposal_json else None,
            "constraints": LayoutConstraints.from_dict(constraints_json),
            "metrics": metrics_json,
            "score": score_json,
        }

    def delete_version(self, version_id: int) -> None:
        record = self.get_version(version_id)
        with self._connect() as conn:
            conn.execute("DELETE FROM versions WHERE id = ?", (version_id,))
            conn.commit()
        if record.snapshot_dir:
            shutil.rmtree(record.snapshot_dir, ignore_errors=True)

    def diff_versions(self, a_id: int, b_id: int) -> dict[str, Any]:
        a = self.load_version(a_id)
        b = self.load_version(b_id)

        def positions(item: dict[str, Any]) -> dict[str, tuple[float, float]]:
            board: PcbBoard = item["board"]
            prop: Proposal | None = item["proposal"]
            state = target_state(board, prop) if prop is not None else {}
            result: dict[str, tuple[float, float]] = {}
            for comp in board.components:
                if comp.designator in state:
                    tx, ty, _ = state[comp.designator]
                    result[comp.designator] = (round(tx, 3), round(ty, 3))
                else:
                    result[comp.designator] = (round(comp.x, 3), round(comp.y, 3))
            return result

        pa, pb = positions(a), positions(b)
        added = sorted(set(pb) - set(pa))
        removed = sorted(set(pa) - set(pb))
        changed: list[dict[str, Any]] = []
        for des in sorted(set(pa) & set(pb)):
            ax, ay = pa[des]
            bx, by = pb[des]
            dist = ((ax - bx) ** 2 + (ay - by) ** 2) ** 0.5
            if dist > 1e-3:
                changed.append({
                    "designator": des,
                    "from": [ax, ay],
                    "to": [bx, by],
                    "distance_mm": round(dist, 3),
                })

        metrics_a = a["metrics"] or {}
        metrics_b = b["metrics"] or {}
        metric_keys = (
            "hpwl_signal_mm", "wirelength_signal_mm", "crossings_signal",
            "overlap_area_mm2", "constraint_violations", "weighted_cost",
        )
        metrics_delta = {
            k: round(float(metrics_b.get(k, 0) or 0) - float(metrics_a.get(k, 0) or 0), 3)
            for k in metric_keys
            if k in metrics_a or k in metrics_b
        }
        score_a = float((a["score"] or {}).get("total_score", 0) or 0)
        score_b = float((b["score"] or {}).get("total_score", 0) or 0)
        return {
            "a": a["record"].to_dict(),
            "b": b["record"].to_dict(),
            "added_designators": added,
            "removed_designators": removed,
            "changed_positions": changed,
            "changed_count": len(changed),
            "metrics_delta": metrics_delta,
            "score_delta": round(score_b - score_a, 2),
        }

    def export_version(self, version_id: int, out_dir: str | Path) -> Path:
        record = self.get_version(version_id)
        target = Path(out_dir)
        target.mkdir(parents=True, exist_ok=True)
        if record.snapshot_dir and Path(record.snapshot_dir).is_dir():
            for src in Path(record.snapshot_dir).iterdir():
                if src.is_file():
                    shutil.copy2(src, target / src.name)
        self._write_json(target / "version.json", record.to_dict())
        return target


def main() -> None:
    parser = argparse.ArgumentParser(description="布局版本历史存储")
    parser.add_argument("--history-dir", default=None, help="历史目录（默认 ~/.jlc-eda-layout/history）")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_list = sub.add_parser("list", help="列出历史版本")
    p_list.add_argument("--board", default=None, help="按 PCB uuid 过滤")
    p_show = sub.add_parser("show", help="查看版本详情")
    p_show.add_argument("id", type=int)
    p_diff = sub.add_parser("diff", help="对比两个版本")
    p_diff.add_argument("a", type=int)
    p_diff.add_argument("b", type=int)
    args = parser.parse_args()

    store = VersionStore(args.history_dir)
    if args.cmd == "list":
        for rec in store.list_versions(args.board):
            score = rec.score.get("total_score", "-")
            print(f"#{rec.id} {rec.created_at} [{rec.kind}] {rec.board_name} "
                  f"algo={rec.algorithm or '-'} score={score} note={rec.note}")
    elif args.cmd == "show":
        print(json.dumps(store.load_version(args.id)["record"].to_dict(), ensure_ascii=False, indent=2))
    elif args.cmd == "diff":
        print(json.dumps(store.diff_versions(args.a, args.b), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
