# -*- coding: utf-8 -*-
import sys
import time

sys.path.insert(0, r"f:\user\文档\vscode\flet-easyeda")
sys.stdout.reconfigure(encoding="utf-8")

import easyeda_client as ec

t0 = time.time()
print("data dir:", ec.find_lceda_data_dir())
projects = ec.list_backup_projects()
print("backup projects:", [(p["project"], p["time"]) for p in projects])
if not projects:
    sys.exit(1)

board, info = ec.read_latest_project_backup()
dt = time.time() - t0
print(f"parse took {dt:.2f}s")
print("project:", board.project, "| pcb:", board.name, "| source:", board.source)
print("components:", len(board.components), "pads:", len(board.pads), "nets:", len(board.nets),
      "tracks:", len(board.tracks), "vias:", len(board.vias), "outline pts:", len(board.outline))
print("info:", info)
b = board.bounds()
print("bounds mm:", [round(v, 2) for v in b], "size:", round(b[2] - b[0], 2), "x", round(b[3] - b[1], 2))

from collections import Counter
missing_designator = sum(1 for c in board.components if c.designator == "?")
no_pads = sum(1 for c in board.components if not c.pads)
no_fp = sum(1 for c in board.components if not c.footprint)
net_pads = sum(1 for p in board.pads if p.net)
print("missing designator:", missing_designator, "| comps with 0 pads:", no_pads, "| no footprint:", no_fp,
      "| pads with net:", net_pads)

for c in board.components[:6]:
    print(f"  {c.designator:8s} {c.footprint[:28]:28s} x={c.x:7.2f} y={c.y:7.2f} rot={c.rotation:5.0f} "
          f"size={c.width:5.2f}x{c.height:5.2f} pads={len(c.pads)} layer={c.layer}")
for p in board.pads[:6]:
    print(f"  pad {p.component}.{p.number} x={p.x:6.2f} y={p.y:6.2f} {p.width:.2f}x{p.height:.2f} rot={p.rotation:.0f} net={p.net!r} shape={p.shape}")

big = sorted(board.components, key=lambda c: -(c.width * c.height))[:5]
print("largest components:", [(c.designator, round(c.width, 1), round(c.height, 1)) for c in big])
net_counts = Counter(p.net for p in board.pads if p.net)
print("top nets:", net_counts.most_common(8))
