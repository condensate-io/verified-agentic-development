import sqlite3
from pathlib import Path

from app import api

db = sqlite3.connect(":memory:")
db.executescript(Path("db.sql").read_text())
assert api(db) == 42
