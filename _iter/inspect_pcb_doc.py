# -*- coding: utf-8 -*-
import json
import os
import sys
import zipfile
from collections import Counter, defaultdict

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
            raw_body = "||".join(parts[1:]).strip()
            raw_body = raw_body.strip("|").strip()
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
        current = {"head": body, "records": []}
        docs.append(current)
    elif current is not None:
        current["records"].append((head, body))

print("documents:", len(docs))
doc_types = Counter()
for d in docs:
    h = d["head"] if isinstance(d["head"], dict) else {}
    doc_types[h.get("docType")] += 1
print("docTypes:", doc_types)
pcb_docs = [d for d in docs if isinstance(d["head"], dict) and d["head"].get("docType") in ("PCB", "PCB2", "BOARD")]
for d in pcb_docs:
    print("  PCB doc uuid=", d["head"].get("uuid"), "records=", len(d["records"]))
print("\nPCB docs:", len(pcb_docs))
if not pcb_docs:
    sys.exit(0)

pcb = max(pcb_docs, key=lambda d: len(d["records"]))
print("chosen PCB doc:", pcb["head"].get("uuid"), "records:", len(pcb["records"]))
types = Counter(h.get("type") for h, _ in pcb["records"])
print("record types:", types)

samples = defaultdict(list)
for h, b in pcb["records"]:
    t = h.get("type")
    if len(samples[t]) < 3 and b is not None:
        samples[t].append((h.get("id"), b))

for t in types:
    if t in ("ELE_PLACEHOLDER", "PRIMITIVE"):
        continue
    print("\n=====", t)
    for rid, b in samples[t]:
        s = json.dumps(b, ensure_ascii=False)
        print(f"  id={rid} :: {s[:500]}")
