# -*- coding: utf-8 -*-
import json
import sys

sys.path.insert(0, r"f:\user\文档\vscode\flet-easyeda")
sys.stdout.reconfigure(encoding="utf-8")
import easyeda_client as ec
import zipfile

projects = ec.list_backup_projects()
latest = projects[0]["latest"]
with zipfile.ZipFile(latest) as z:
    name = next(n for n in z.namelist() if n.endswith(".epru"))
    text = z.read(name).decode("utf-8", errors="replace")

docs = []
cur = None
for head, body in ec._split_epru(text):
    if head.get("type") == "DOCHEAD":
        cur = {"head": body if isinstance(body, dict) else {}, "records": []}
        docs.append(cur)
    elif cur is not None:
        cur["records"].append((head, body))

fps = [d for d in docs if d["head"].get("docType") == "FOOTPRINT"]
for d in fps:
    recs = d["records"]
    meta = next((b for h, b in recs if h.get("type") == "META" and isinstance(b, dict)), {})
    title = meta.get("title", "")
    if title in ("C0603", "CAP-SMD_BD8.0-L8.3-W8.3-FD") or title.startswith("SOT-23") or title.startswith("LQFP"):
        pads = []
        silk_pts = []
        for h, b in recs:
            if not isinstance(b, dict):
                continue
            if h.get("type") == "PAD":
                dp = b.get("defaultPad") or {}
                pads.append((b.get("num"), round(b.get("centerX", 0), 1), round(b.get("centerY", 0), 1),
                             round(dp.get("width", 0), 1), round(dp.get("height", 0), 1),
                             b.get("relativeAngle"), b.get("padAngle")))
            elif h.get("type") == "POLY" and str(b.get("layerId")) in ("3", "4"):
                for line in ec._paths_to_polylines(b.get("path") or []):
                    silk_pts.extend(line)
        if silk_pts:
            xs = [p[0] for p in silk_pts]
            ys = [p[1] for p in silk_pts]
            sb = (round(min(xs), 1), round(max(xs), 1), round(min(ys), 1), round(max(ys), 1))
        else:
            sb = None
        print(f"\n{title} uuid={d['head'].get('uuid')} silk bbox x[{sb[0] if sb else None},{sb[1] if sb else None}] y[{sb[2] if sb else None},{sb[3] if sb else None}]")
        for p in pads[:6]:
            print("   pad", p)
