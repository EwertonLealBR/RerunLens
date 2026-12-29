"""Generate two disposable logs and inspect the delta. Never reads your project."""
from pathlib import Path
import subprocess
import sys
import tempfile

SCRIPT = Path(__file__).with_name("rerunlens.py")


def build(previous):
    rows = [f"ok {i} - render item {i}" for i in range(1, 401)]
    rows[19] = "not ok 20 - price rounding"
    if previous:
        rows[308] = "not ok 309 - export invoice"
    else:
        rows[289] = "not ok 290 - keep multiline note"
        rows.insert(290, "  expected two lines, received one")
    return "\n".join(rows + ["1..400", "# tests 400", "# pass 398", "# fail 2"]) + "\n"


def demo():
    with tempfile.TemporaryDirectory() as path:
        old, new = [Path(path)/name for name in ("before.txt","after.txt")]
        old.write_bytes(build(True).encode())
        new.write_bytes(build(False).encode())
        cmd = [sys.executable, "-I", "-B", SCRIPT, new]
        report = subprocess.check_output([*cmd, "--since", old], text=True)
        label = report.split()[1]
        detail = subprocess.check_output([*cmd, "--expect", label, "--lines", "289:292"], text=True)
        return report, detail


if __name__ == "__main__":
    summary, context = demo()
    print(summary, end="")
    print(context, end="")
