"""Exercise the same boundaries across all built-in range modules, offline."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

from vad.specialists.templates import RangeRule


def verify() -> dict[str, str]:
    versions = {}
    rule = RangeRule(minimum=-1, maximum=2)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)

        def run(*args: str) -> str:
            proc = subprocess.run(
                args, cwd=root, check=True, text=True, capture_output=True, timeout=90
            )
            return proc.stdout.strip()

        for lang, tool, args in [
            ("python", sys.executable, ["--version"]),
            ("javascript", "node", ["--version"]),
            ("typescript", "node", ["--version"]),
            ("php", "php", ["-n", "-v"]),
            ("go", "go", ["version"]),
            ("rust", "rustc", ["--version"]),
        ]:
            versions[lang] = run(tool, *args).splitlines()[0]
            code = rule.render(lang)
            if lang == "python":
                (root / "rule.py").write_text(
                    code + "\nfor i in range(-4,5): assert in_range(i)==(-1<=i<=2)\n"
                )
                run(tool, "rule.py")
            elif lang in {"javascript", "typescript"}:
                name = "rule.mts" if lang == "typescript" else "rule.mjs"
                (root / name).write_text(
                    code
                    + "\nfor(let i=-4;i<=4;i++) if(inRange(i)!==(i>=-1 && i<=2)) throw Error(String(i));\nfor(const v of [1.1,NaN,null]) if(inRange(v)) throw Error('invalid');"
                )
                run(tool, name)
            elif lang == "php":
                (root / "rule.php").write_text(
                    code
                    + "\nfor ($i=-4;$i<=4;$i++) if(inRange($i)!==($i>=-1 && $i<=2)) exit(1);"
                )
                run(tool, "-n", "rule.php")
            elif lang == "go":
                (root / "rule.go").write_text(code)
                (root / "rule_test.go").write_text(
                    'package validation\nimport "testing"\nfunc TestRange(t *testing.T){for i:=-4;i<=4;i++{if InRange(i)!=(i>=-1&&i<=2){t.Fatal(i)}}}'
                )
                run(tool, "test", "rule.go", "rule_test.go")
            else:
                checks = "".join(
                    f"const _: () = assert!(in_range({i}) == {str(-1 <= i <= 2).lower()});\n"
                    for i in range(-4, 5)
                )
                (root / "rule.rs").write_text(code + checks)
                run(tool, "--crate-type=lib", "--emit=metadata", "rule.rs")
        with sqlite3.connect(":memory:") as db:
            for i in range(-4, 5):
                assert db.execute(rule.render("sql"), {"value": i}).fetchone()[0] == (
                    -1 <= i <= 2
                )
        versions["sql"] = sqlite3.sqlite_version
    return versions


if __name__ == "__main__":
    print(json.dumps(verify(), indent=2))
