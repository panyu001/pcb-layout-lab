# -*- coding: utf-8 -*-
import os
import sqlite3
import sys
import time

sys.stdout.reconfigure(encoding="utf-8")

db = r"F:\user\文档\LCEDA-Pro\database\web.db"
print("size:", os.path.getsize(db), "mtime:", time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(os.path.getmtime(db))))
con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
cur = con.cursor()
tables = [r[0] for r in cur.execute("select name from sqlite_master where type='table'")]
print("tables:", tables)
for t in tables:
    try:
        n = cur.execute(f'select count(*) from "{t}"').fetchone()[0]
        cols = [c[1] for c in cur.execute(f'PRAGMA table_info("{t}")')]
        print(f"  {t}: {n} rows; cols={cols[:14]}")
    except Exception as e:
        print("  err", t, e)
