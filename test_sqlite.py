import sqlite3
from backend.doctor.runner import run_doctor

conn = sqlite3.connect("databases/nueva.sqlite")
conn.row_factory = sqlite3.Row

results = run_doctor(conn)

for r in results:
    print(r.check, r.ok)
