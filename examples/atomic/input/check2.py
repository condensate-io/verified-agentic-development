from pathlib import Path

assert (
    Path("db.sql").read_text() == "create table t(x integer); insert into t values(42);"
)
