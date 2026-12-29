"""Small, read-only diagnostic views of existing test logs. Python 3.11+."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import stat
import sys

CAP = 16 * 1024 * 1024
MAX_ROWS = 200_000
SGR = re.compile(r"\x1b\[[0-9;:]*m")
# These are search hints. A matching line is not necessarily a failed test.
SIGNAL = re.compile(
    r"^\s*(?:not ok\b|[✖×❌]|--- FAIL:|FAIL(?:ED|URE)?\b|ERROR\b|FATAL\b|"
    r"panic:|Traceback \(|E\s{2,}|\[ERROR\]|AssertionError\b|"
    r"thread '[^']+' (?:\(\d+\) )?panicked at\b|"
    r"● (?:Test suite failed to run\b|.* › )|"
    r"\S+\.(?:ts|tsx)\(\d+,\d+\): error |\S+:\d+(?::\d+)?: error)"
    r"|\.\.\. (?:FAIL(?:ED)?|ERROR)\s*$|\b(?:error TS\d+|[a-z]+Error):|\b[1-9]\d* failed\b",
    re.I,
)
TOTAL = re.compile(
    r"^\s*(?:[#ℹ]\s*(?:tests|pass|fail|skipped|cancelled|todo)\s+\d+\b|"
    r"Ran \d+ tests?\b|OK(?:\s*\(|\s*$)|FAILED \(|Tests?:\s+\d+|"
    r"(?:=+\s*)?\d+ (?:passed|failed|skipped|errors?|deselected)\b|"
    r"(?:=+\s*)?no tests ran\b|1\.\.\d+\s*$)", re.I,
)


def read_log(path):
    path = Path(path)
    if not stat.S_ISREG(path.stat().st_mode):
        raise ValueError("Use a regular UTF-8 file.")
    with path.open("rb") as stream:
        raw = stream.read(CAP + 1)
    if len(raw) > CAP or raw.count(b"\n") > MAX_ROWS:
        raise ValueError("Log exceeds 16 MiB or 200,000 lines. Split it first.")
    if b"\x00" in raw:
        raise ValueError("Binary or UTF-16 input. Export as UTF-8 first.")
    text = raw.decode("utf-8-sig")
    if not text:
        raise ValueError("Empty log. Check the capture.")
    lines = text.removesuffix("\n").split("\n")
    if len(lines) > MAX_ROWS:
        raise ValueError("Log exceeds 200,000 lines.")
    return hashlib.sha256(raw).hexdigest()[:16], [s.rstrip("\r") for s in lines]


def quoted(line, width):
    value = json.dumps(line, ensure_ascii=True)
    if len(value) <= width:
        return value
    # Clip the escaped representation so control sequences cannot reach a terminal.
    return value[:width//2] + " ...[clipped]... " + value[-width//2:]


def scan(lines, after=None):
    hits = {}
    totals = []
    start = 0
    if after is not None:
        start = next((i+1 for i in range(len(lines)-1, -1, -1)
                      if after in SGR.sub("", lines[i])), 0)
        if start == 0 or start == len(lines):
            raise ValueError("Missing section marker or empty section in a log.")
    for n, raw in enumerate(lines[start:], start+1):
        s = SGR.sub("", raw)
        if TOTAL.search(s):
            totals.append(n)
        elif SIGNAL.search(s):
            group = hits.setdefault(s, [n, 0])
            group[1] += 1
    return hits, totals, start


def compact(lines, label, baseline=None, limit=8, width=190, page=1, after=None):
    hits, totals, start = scan(lines, after)
    rows = [f"Current {label} | {len(lines)} lines | status unknown; inspect runner exit separately."]
    if after is not None:
        rows.append(f"Restricted to section after C{start} (last matching marker).")
    before = {}
    if baseline is not None:
        old_label, old_lines = baseline
        before, _, old_start = scan(old_lines, after)
        if after is not None:
            rows.append(f"Previous section after P{old_start}.")
        rows.append(f"Previous {old_label} | {len(old_lines)} lines | exact signal text only; absent does not mean fixed.")
    groups = []
    if baseline is None:
        groups.append(("signals", list(hits), hits, "C"))
    else:
        groups.extend([
            ("new", [s for s in hits if s not in before], hits, "C"),
            ("repeated", [s for s in hits if s in before], hits, "C"),
            ("absent", [s for s in before if s not in hits], before, "P"),
        ])
    if page > 1 and (page-1)*limit >= max(len(g[1]) for g in groups):
        raise ValueError("No signals on that page.")
    for title, keys, table, source in groups:
        total = sum(table[s][1] for s in keys)
        shown = keys[(page-1)*limit:page*limit]
        rows.append(f"{title}: {len(keys)} distinct / {total} hits; {len(keys)-len(shown)} not shown (page {page})")
        for s in shown:
            number, count = table[s]
            qty = f" x{count}" if count>1 else ""
            if title == "repeated":
                qty = f" x{before[s][1]}->{count}"
            rows.append(f"{source}{number}{qty} {quoted(s, width)}")
    rows.append(f"Current summaries: {len(totals)}; {max(0,len(totals)-8)} not shown")
    selected = set(totals[-8:])
    selected.update(range(max(start+1,len(lines)-2),len(lines)+1))
    rows.append("Summary lines and tail:")
    for n in sorted(selected):
        rows.append(f"C{n} {quoted(lines[n-1],width)}")
    rows.append("Heuristic excerpt. C=current, P=previous. Read originals for context or missing diagnostics.")
    return "\n".join(rows)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", help="current text log")
    parser.add_argument("--since", metavar="OLD", help="previous log for comparison")
    parser.add_argument("--after", help="scan only after the last line containing this literal in each log")
    parser.add_argument("--limit", type=int, default=8, help="distinct signals per group (1 to 100)")
    parser.add_argument("--page", type=int, default=1, help="one-based signal page per group")
    parser.add_argument("--lines", metavar="A:B", help="retrieve an inclusive line range without clipping")
    parser.add_argument("--expect", metavar="ID", help="require the 16-character snapshot ID")
    opts = parser.parse_args(argv)
    if opts.after is not None and not opts.after.strip():
        parser.error("--after needs a nonblank marker")
    if not 1 <= opts.limit <= 100:
        parser.error("--limit must be 1 to 100")
    if opts.page < 1:
        parser.error("--page must be positive")
    if opts.lines is not None and (opts.after is not None or opts.since is not None or opts.page != 1 or opts.limit != 8):
        parser.error("Use one log without paging for line retrieval")
    try:
        label, lines = read_log(opts.file)
        if opts.expect is not None and opts.expect != label:
            raise ValueError("Snapshot changed. Check the new report before retrieving lines.")
        if opts.lines is not None:
            if not re.fullmatch(r"[1-9][0-9]{0,5}:[1-9][0-9]{0,5}", opts.lines):
                raise ValueError("Use --lines START:END with one-based line numbers.")
            a,b = map(int, opts.lines.split(":"))
            if not 1 <= a <= b <= len(lines) or b-a >= 200:
                raise ValueError("Select 1 to 200 existing lines in order.")
            report = "\n".join(f"{n} {json.dumps(lines[n-1],ensure_ascii=True)}" for n in range(a,b+1))
        else:
            previous = read_log(opts.since) if opts.since is not None else None
            report = compact(lines, label, previous, opts.limit, page=opts.page, after=opts.after)
    except UnicodeDecodeError:
        parser.error("Expected a UTF-8 log.")
    except OSError:
        parser.error("Cannot read log. Check path and access.")
    except ValueError as exc:
        parser.error(str(exc))
    print(report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
