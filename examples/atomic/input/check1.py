from pathlib import Path

assert (
    Path("app.py").read_text()
    == "def api(db): return db.execute('select x from t').fetchone()[0]"
)
