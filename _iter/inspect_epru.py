# -*- coding: utf-8 -*-
import json
import os
import sys
import zipfile
from collections import Counter

sys.stdout.reconfigure(encoding="utf-8")

backup_root = r"F:\user\文档\LCEDA-Pro\online-projects-backup"
folder = os.path.join(backup_root, "冷镜式露点传感器pcb设计_布局整理")
latest = max((os.path.join(folder, f) for f in os.listdir(folder) if f.endswith(".zip")), key=os.path.getmtime)

with zipfile.ZipFile(latest) as z:
    epru_name = next(n for n in z.namelist() if n.endswith(".epru"))
    raw = z.read(epru_name).decode("utf-8")

lines = raw.splitlines()
print("lines:", len(lines))
print("first line:", lines[0][:400])
types = Counter()
records = []
for i, line in enumerate(lines):
    line = line.strip()
    if not line:
        continue
    try:
        obj = json.loads(line)
    except json.JSONDecodeError as exc:
        print("line", i, "not json:", line[:120], "->", exc)
        continue
    records.append(obj)
    types[obj.get("type")] += 1
print("types:", types)
for i, obj in enumerate(records[:10]):
    s = json.dumps(obj, ensure_ascii=False)
    print(f"--- record {i}: len={len(s)} :: {s[:300]}")
