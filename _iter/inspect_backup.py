# -*- coding: utf-8 -*-
import io
import json
import os
import sys
import zipfile

sys.stdout.reconfigure(encoding="utf-8")

backup_root = r"F:\user\文档\LCEDA-Pro\online-projects-backup"
folders = []
for name in os.listdir(backup_root):
    path = os.path.join(backup_root, name)
    if os.path.isdir(path):
        zips = [os.path.join(path, f) for f in os.listdir(path) if f.endswith(".zip")]
        if zips:
            latest = max(zips, key=os.path.getmtime)
            folders.append((os.path.getmtime(latest), name, latest))
folders.sort(reverse=True)
for mtime, name, latest in folders:
    print("project:", name, "| latest:", os.path.basename(latest), "| mtime:", int(mtime))

_, name, latest = folders[0]
with zipfile.ZipFile(latest) as z:
    print("\nzip entries (non-IMAGE):")
    for n in z.namelist():
        if not n.startswith("IMAGE/"):
            print("  ", n, z.getinfo(n).file_size)
    pj = json.loads(z.read("project2.json").decode("utf-8"))
    print("\nproject2.json:", json.dumps(pj, ensure_ascii=False))
    epru_name = next(n for n in z.namelist() if n.endswith(".epru"))
    data = z.read(epru_name)
    print("\nepru size:", len(data), "magic:", data[:24])
    print("is zip:", zipfile.is_zipfile(io.BytesIO(data)))
    if zipfile.is_zipfile(io.BytesIO(data)):
        with zipfile.ZipFile(io.BytesIO(data)) as ez:
            for n in ez.namelist():
                print("  epru>", n, ez.getinfo(n).file_size)
