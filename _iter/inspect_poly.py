# -*- coding: utf-8 -*-
import json
import os
import sys
import zipfile
from collections import Counter

sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, r"f:\user\文档\vscode\flet-easyeda")

import easyeda_client as ec

projects = ec.list_backup_projects()
latest = projects[0]["latest"]
with zipfile.ZipFile(latest) as z:
    name = next(n for n in z.namelist() if n.endswith(".epru"))
    text = z.read(name).decode("utf-8", errors="replace")

kinds = Counter()
samples = {}
for head, body in ec._split_epru(text):
    if head.get("type") in ("POLY", "FILL", "POURED") and isinstance(body, dict):
        path = body.get("path")
        if isinstance(path, list) and path:
            if isinstance(path[0], list) and path[0]:
                first = path[0][0]
            else:
                first = path[0]
            key = (head.get("type"), str(first)[:12] if isinstance(first, str) else type(first).__name__)
            kinds[key] += 1
            samples.setdefault(key, json.dumps(path, ensure_ascii=False)[:260])
for k, v in kinds.most_common():
    print(k, v)
    print("   ", samples[k])
