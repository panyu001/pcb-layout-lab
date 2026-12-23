# -*- coding: utf-8 -*-
import json
import os
import re
import sys
import zipfile
from collections import Counter

sys.stdout.reconfigure(encoding="utf-8")

folder = r"F:\user\文档\LCEDA-Pro\online-projects-backup\冷镜式露点传感器pcb设计_布局整理"
latest = max((os.path.join(folder, f) for f in os.listdir(folder) if f.endswith(".zip")), key=os.path.getmtime)
with zipfile.ZipFile(latest) as z:
    epru_name = next(n for n in z.namelist() if n.endswith(".epru"))
    raw = z.read(epru_name).decode("utf-8")

for m in list(re.finditer('"VIA"', raw))[:8]:
    i = m.start()
    print("VIA ctx:", repr(raw[max(0, i - 160):i + 200]))

print()
# 看一个 footprint 的 POLY 结构
lines = raw.splitlines()
# 找第一个 FOOTPRINT doc 中带 POLY 的
cur_type = None
for ln in lines[:6000]:
    if '"DOCHEAD"' in ln and "FOOTPRINT" in ln:
        cur_type = "FOOTPRINT"
    elif '"DOCHEAD"' in ln:
        cur_type = "OTHER"
    if cur_type == "FOOTPRINT" and '"type":"POLY"' in ln:
        print("FP POLY:", ln[:500])
        break

# 板框 POLY
for ln in lines:
    if '"type":"POLY"' in ln and '"layerId":11' in ln and '"ARC"' in ln:
        print("\nBOARD POLY:", ln[:900])
        break
