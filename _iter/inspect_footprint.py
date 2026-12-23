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

footprints = [d for d in docs if d["head"].get("docType") == "FOOTPRINT"]
print("footprints:", len(footprints))
for d in footprints[:1]:
    print("uuid:", d["head"].get("uuid"), "records:", len(d["records"]))
    types = Counter(h.get("type") for h, _ in d["records"])
    print("types:", types)
    for h, b in d["records"]:
        if h.get("type") in ("META", "ATTR", "PAD", "PAD_NET", "CANVAS"):
            s = json.dumps(b, ensure_ascii=False)
            print(" ", h.get("type"), "id=", h.get("id"), "::", s[:420])

# find the footprint doc referenced by C2 (e8d16b2ce5cfd0df)
target = next((d for d in footprints if d["head"].get("uuid") == "e8d16b2ce5cfd0df"), None)
print("\nreferenced footprint e8d16b2ce5cfd0df:", bool(target))
if target:
    types = Counter(h.get("type") for h, _ in target["records"])
    print("types:", types)
    for h, b in target["records"]:
        if h.get("type") in ("META", "PAD", "ATTR"):
            print(" ", h.get("type"), "id=", h.get("id"), "::", json.dumps(b, ensure_ascii=False)[:400])
