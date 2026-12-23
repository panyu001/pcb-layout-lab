# -*- coding: utf-8 -*-
import sys

sys.path.insert(0, r"f:\user\文档\vscode\flet-easyeda")
sys.stdout.reconfigure(encoding="utf-8")

import easyeda_client as ec
import pcb_render as pr

board, info = ec.read_latest_project_backup()
print("board:", board.project, "|", board.name, "|", board.source)
print("components", len(board.components), "pads", len(board.pads), "nets", len(board.nets), "tracks", len(board.tracks))
print("outline bounds:", [round(v, 2) for v in board.bounds()])

outside = [c for c in board.components if c.y > 0.5]
print("components above outline (y>0.5):", [(c.designator, round(c.x, 1), round(c.y, 1)) for c in outside][:10])

vp = pr.fit_viewport(board, 1200, 800)
res = pr.render_board(board, 1200, 800, vp, pr.RenderOptions(show_net_names=False))
open(r"f:\user\文档\vscode\flet-easyeda\_iter\real_board.png", "wb").write(res.png)
print("rendered", len(res.png), "bytes")
