# -*- coding: utf-8 -*-
import json
import os
import sys
import zipfile
from collections import Counter

sys.stdout.reconfigure(encoding="utf-8")

root = r"F:\user\文档\LCEDA-Pro"
print("projects-recovery:", os.listdir(os.path.join(root, "projects-recovery"))[:10] if os.path.isdir(os.path.join(root, "projects-recovery")) else "none")

backup_root = os.path.join(root, "online-projects-backup")
folder = os.path.join(backup_root, "冷镜式露点传感器pcb设计_布局整理")
latest = max((os.path.join(folder, f) for f in os.listdir(folder) if f.endswith(".zip")), key=os.path.getmtime)

with zipfile.ZipFile(latest) as z:
    epru_name = next(n for n in z.namelist() if n.endswith(".epru"))
    raw = z.read(epru_name).decode("utf-8")


def split_records(text):
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split("||")
        head = json.loads(parts[0])
        body = None
        if len(parts) > 1:
            raw_body = "||".join(parts[1:]).strip().strip("|").strip()
            if raw_body:
                try:
                    body = json.loads(raw_body)
                except json.JSONDecodeError:
                    body = raw_body
        yield head, body


docs = []
current = None
for head, body in split_records(raw):
    if head.get("type") == "DOCHEAD":
        current = {"head": body if isinstance(body, dict) else {}, "records": []}
        docs.append(current)
    elif current is not None:
        current["records"].append((head, body))

for d in docs:
    if d["head"].get("docType") == "PCB":
        meta = next((b for h, b in d["records"] if h.get("type") == "META"), None)
        types = Counter(h.get("type") for h, _ in d["records"])
        print("PCB", d["head"].get("uuid"), "records", len(d["records"]), "META:", meta)
        print("   types:", dict(types))
    if d["head"].get("docType") == "BOARD":
        print("BOARD", d["head"].get("uuid"), "records", len(d["records"]))
        for h, b in d["records"]:
            print("   ", h.get("type"), h.get("id"), json.dumps(b, ensure_ascii=False)[:200] if b else "")

print("contains '\"VIA\"':", raw.count('"VIA"'), "panelized:", raw.count('"PANELIZE"'))
