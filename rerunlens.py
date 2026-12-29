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
# Strip just the UTC prefix for comparison. Keep indentation and original line references.
CI_TIME = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?Z ")
# These are search hints. A matching line is not necessarily a failed test.
SIGNAL = re.compile(
    r"^\s*(?:not ok\b|[✖×❌]|--- FAIL:|FAIL(?:ED|URE)?\b|ERROR\b|FATAL\b|"
    r"panic:|Traceback \(|E\s{2,}|(?:##)?\[ERROR\]|AssertionError\b|"
    r"thread '[^']+' (?:\(\d+\) )?panicked at\b|"
    r"● (?:Test suite failed to run\b|.* › )|"
    r"\S+\.(?:ts|tsx)\(\d+,\d+\): error |\S+:\d+(?::\d+)?: error)"
    r"|\.\.\. (?:FAIL(?:ED)?|ERROR)\s*$|\b(?:error TS\d+|[a-z]+Error):|\b[1-9]\d* failed\b",
    re.I,
)
# A drive letter is the only colon permitted before a Go source location.
# Match once after stripping indentation, even on very wide whitespace runs.
GO_LOCATION = re.compile(
    r"(?!ok(?: +\d+)? +-(?: |$))(?:[a-z]:[\\/])?[^:\r\n\t]+\.go:\d+:\d+:[ \t]+\S", re.I)
TAP_HEADER = re.compile(r"^\s*not ok\b", re.I)
TAP_DIRECTIVE = re.compile(r"\s#\s*(?:todo|skip)\b", re.I)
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


def columns(raw, gh):
    line = SGR.sub("", raw)
    if not gh:
        return "", line
    # gh run view prefixes each line with job and step, separated by tabs.
    # Keep the scope in comparison keys, never in diagnostic matching.
    parts = line.split("\t", 2)
    if len(parts) != 3 or not parts[0].strip() or not parts[1].strip():
        raise ValueError("--gh requires job, step and log text separated by tabs on each line.")
    job, step, message = parts
    return job + "\t" + step + "\t", message.removeprefix("\ufeff")


def scan(lines, after=None, *, gh=False):
    hits = {}
    totals = []
    start = 0
    if after is not None:
        start = next((i+1 for i in range(len(lines)-1, -1, -1)
                      if after in columns(lines[i], gh)[1]), 0)
        if start == 0 or start == len(lines):
            raise ValueError("Missing section marker or empty section in a log.")
    for n, raw in enumerate(lines[start:], start+1):
        prefix, message = columns(raw, gh)
        s = CI_TIME.sub("", message)
        if TOTAL.search(s):
            totals.append(n)
        elif SIGNAL.search(s) or GO_LOCATION.match(s.lstrip()):
            group = hits.setdefault(prefix + s, [n, 0])
            group[1] += 1
    # Node reports a failed TODO as "not ok" too. Keep it and its details
    # available, but surface the actionable TAP headers before pagination.
    def body(key):
        return key.split("\t", 2)[2] if gh else key
    headers = [s for s in hits if TAP_HEADER.match(body(s))]
    if any(TAP_DIRECTIVE.search(body(s)) for s in headers):
        priority = {s: hits[s] for s in headers if not TAP_DIRECTIVE.search(body(s))}
        hits = priority | hits
    return hits, totals, start


def node_failures(lines, gh):
    """Index the final failure list of one complete Node spec report."""
    error = "Expected one Node spec summary and matching failure locations. Try without --node-spec."
    summary = ("tests", "suites", "pass", "fail", "cancelled", "skipped", "todo", "duration_ms")
    counts = {}
    totals = []
    hits = {}
    scope = None
    footer = False
    location = None
    for n, raw in enumerate(lines, 1):
        prefix, message = columns(raw, gh)
        if scope is None:
            scope = prefix
        if prefix != scope:
            raise ValueError("--node-spec requires one job and step per log.")
        text = CI_TIME.sub("", message)
        if text.startswith("ℹ tests ") or 0 < len(totals) < len(summary):
            if len(totals) == len(summary):
                raise ValueError(error)
            field = summary[len(totals)]
            key = "ℹ " + field + " "
            value = text[len(key):]
            pattern = r"[0-9]+(?:\.[0-9]+)?" if field == "duration_ms" else r"[0-9]{1,12}"
            if not text.startswith(key) or not re.fullmatch(pattern, value):
                raise ValueError(error)
            if field != "duration_ms":
                counts[field] = int(value)
            totals.append(n)
        elif text == "✖ failing tests:":
            if footer or len(totals) != len(summary):
                raise ValueError(error)
            footer = True
        elif footer:
            if location is not None:
                name, _, elapsed = text.rpartition(" (")
                if not name.startswith("✖ ") or len(name) <= 2 or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?ms\)", elapsed):
                    raise ValueError(error)
                group = hits.setdefault((prefix, location, name[2:]), [n, 0])
                group[1] += 1
                location = None
            elif text.startswith("test at "):
                location = text[8:]
                if not re.fullmatch(r".+:[0-9]+:[0-9]+", location):
                    raise ValueError(error)
            elif text.startswith("✖ "):
                raise ValueError(error)
        elif len(totals) == len(summary) and text.startswith(("✖ ", "✔ ", "▶ ")):
            raise ValueError(error)
    if (len(totals) != len(summary) or location is not None or counts["cancelled"]
            or sum(counts[k] for k in ("pass", "fail", "skipped", "todo")) != counts["tests"]
            or footer != bool(counts["fail"]) or sum(row[1] for row in hits.values()) != counts["fail"]):
        raise ValueError(error)
    return hits, totals, 0


# Only plain Python node IDs. A space-dash-space can belong to a
# parameter, so reject a bracket that is still open at that separator.
PY_ITEM = re.compile(r"(FAILED|ERROR) ([^\s:]+\.py(?:::[^\s:\[\]]+)+(?:\[[^\[\]\s]*\])?)(?: - .+)?")
PY_COUNT = re.compile(r"([0-9]{1,12}) (failed|passed|errors?|skipped|xfailed|xpassed|warnings?|deselected|subtests passed)")
PY_TIME = re.compile(r"[0-9]+(?:\.[0-9]+)?s(?: \([0-9]+:[0-9]{2}:[0-9]{2}\))?")


def pytest_failures(lines, gh):
    """Use one English pytest short summary, checked against its final counts."""
    error = "Expected one pytest run with a complete FAILED/ERROR summary. Try without --pytest."
    scope = None
    heading = False
    details = False
    hits = {}
    totals = []
    observed = {"failed": 0, "error": 0}
    for n, raw in enumerate(lines, 1):
        prefix, message = columns(raw, gh)
        if scope is None:
            scope = prefix
        if prefix != scope:
            raise ValueError("--pytest requires one job and step per log.")
        text = CI_TIME.sub("", message).rstrip()
        if not text:
            continue
        if totals:
            if (gh and hits and n == totals[0] + 1 == len(lines) and CI_TIME.match(message)
                    and text == "##[error]Process completed with exit code 1."):
                continue
            raise ValueError(error)
        if re.fullmatch(r"=+ short test summary info =+", text):
            if heading:
                raise ValueError(error)
            heading = True
            continue
        counts, _, duration = text.strip("= ").rpartition(" in ")
        if PY_TIME.fullmatch(duration) and PY_COUNT.match(counts):
            if (text.startswith("=") or text.endswith("=")) and not re.fullmatch(r"=+ .+ =+", text):
                raise ValueError(error)
            parsed = {}
            for field in counts.split(", "):
                part = PY_COUNT.fullmatch(field)
                if not part:
                    raise ValueError(error)
                key = part[2].removesuffix("s")
                if key in parsed:
                    raise ValueError(error)
                parsed[key] = int(part[1])
            if not any(parsed.get(k) for k in ("failed", "passed", "error", "skipped", "xfailed", "xpassed")):
                raise ValueError(error)
            if any(parsed.get(k, 0) != v for k, v in observed.items()):
                raise ValueError(error)
            totals.append(n)
        elif heading:
            # In CI pytest can include multiline assertions in its final list.
            # Never count an indented report or a second result as a detail.
            if details and text.startswith(("  ", " +  ")):
                stripped = text.lstrip()
                if (stripped.startswith(("FAILED ", "ERROR ", "SUBFAILED", "==="))
                        or PY_COUNT.match(stripped)):
                    raise ValueError(error)
                continue
            match = PY_ITEM.fullmatch(text)
            if not match:
                raise ValueError(error)
            details = text.partition(" - ")[2].startswith(("assert ", "AssertionError: assert "))
            observed[match[1].lower()] += 1
            group = hits.setdefault((prefix, match[1], match[2]), [n, 0])
            group[1] += 1
    if not totals or heading != bool(hits):
        raise ValueError(error)
    return hits, totals, 0


# The final list is optional in nextest. Refuse a missing or incomplete
# failure list rather than treating a shorter log as an improvement.
NX_SUMMARY = re.compile(
    r"Summary \[ *[0-9]+\.[0-9]+s\] +([0-9]{1,12}) tests? run: "
    r"([0-9]{1,12}) passed(?: \(([0-9]{1,12}) slow\))?"
    r"(?:, ([0-9]{1,12}) failed)?, [0-9]{1,12} skipped"
)
NX_FAIL = re.compile(
    r"FAIL \[ *[0-9]+\.[0-9]+s\] +"
    r"(?:\( *([0-9]{1,12})/([0-9]{1,12})\) +)?"
    r"([^(\[\s]\S*) +(\S.*)"
)


def nextest_failures(lines, gh):
    """Compare ordinary FAIL entries after a single cargo-nextest Summary."""
    error = "Expected one nextest summary with a matching final FAIL list. Try without --nextest."
    hits = {}
    totals = []
    scope = None
    ordinals = set()
    for n, raw in enumerate(lines, 1):
        prefix, message = columns(raw, gh)
        if scope is None:
            scope = prefix
        if prefix != scope:
            raise ValueError("--nextest requires one job and step per log.")
        text = CI_TIME.sub("", message).lstrip()
        if text.startswith("Summary ["):
            match = NX_SUMMARY.fullmatch(text)
            if totals or not match:
                raise ValueError(error)
            tests, passed, slow, failed = map(int, match.groups("0"))
            if passed + failed != tests or slow > passed:
                raise ValueError(error)
            totals.append(n)
        elif totals and text.startswith("FAIL "):
            match = NX_FAIL.fullmatch(text)
            if not match:
                raise ValueError(error)
            index, count, binary, name = match.groups()
            if count:
                ordinal = int(index)
                if int(count) != tests or not 1 <= ordinal <= tests or ordinal in ordinals:
                    raise ValueError(error)
                ordinals.add(ordinal)
            key = (prefix, binary, name)
            if key in hits:
                raise ValueError(error)
            hits[key] = [n, 1]
        elif totals and (text.startswith(("Starting ", "Nextest run ID "))
                         or re.match(r"(?!SLOW )[A-Z][A-Z0-9 +_-]{0,24} \[", text)):
            raise ValueError(error)
    if not totals or len(hits) != failed:
        raise ValueError(error)
    return hits, totals, 0


LIB_SUMMARY = re.compile(
    r"test result: (ok|FAILED)\. (\d{1,6}) passed; (\d{1,6}) failed; (\d{1,6}) ignored; "
    r"0 measured; \d{1,9} filtered out; finished in \d{1,9}(?:\.\d+)?s"
)
LIB_LINE = re.compile(r"test (\S+) (?:- should panic )?\.\.\. (ok|FAILED|ignored(?:, .*)?)")


def libtest_failures(lines, gh):
    """Match the status rows and the final list of one Rust libtest pretty run."""
    error = "Expected one complete Rust pretty report with matching cases and counts. Try without --libtest."
    scope = count = None
    totals, names, hits = [], set(), {}
    diagnostics = False
    listed = None
    passed = ignored = 0
    trailer = False
    for n, raw in enumerate(lines, 1):
        prefix, message = columns(raw, gh)
        if scope is None:
            scope = prefix
        if prefix != scope:
            raise ValueError("--libtest requires one job and step per log.")
        text = CI_TIME.sub("", message).rstrip()
        if not text:
            continue
        if totals:
            if hits and not trailer and text.startswith("error: test failed, to rerun pass "):
                trailer = True
                continue
            raise ValueError(error)
        header = re.fullmatch(r"running (\d{1,6}) tests?", text)
        if header:
            if count is not None:
                raise ValueError(error)
            count = int(header[1])
        elif text.startswith("test result:"):
            end = LIB_SUMMARY.fullmatch(text)
            if not end or count != len(names) or (end[1] == "FAILED") != bool(hits):
                raise ValueError(error)
            if (passed, len(hits), ignored) != tuple(map(int, end.groups()[1:])):
                raise ValueError(error)
            if listed != ({key[2] for key in hits} if hits else None):
                raise ValueError(error)
            totals.append(n)
        elif count is None:
            if text.startswith(("test ", "failures:")):
                raise ValueError(error)
        elif text == "failures:":
            if not hits or len(names) != count:
                raise ValueError(error)
            # Captured diagnostics come before the second "failures:" heading.
            if listed is not None:
                raise ValueError(error)
            if diagnostics:
                listed = set()
            diagnostics = True
        elif listed is not None:
            name = text.removeprefix("    ")
            if name == text or name in listed or (prefix, "FAILED", name) not in hits:
                raise ValueError(error)
            listed.add(name)
        elif diagnostics:
            if text.startswith("test "):
                raise ValueError(error)
        else:
            case = LIB_LINE.fullmatch(text)
            if not case or case[1] in names or len(names) >= count:
                raise ValueError(error)
            name, outcome = case.groups()
            names.add(name)
            if outcome == "FAILED":
                hits[prefix, outcome, name] = [n, 1]
            elif outcome == "ok":
                passed += 1
            else:
                ignored += 1
    if not totals:
        raise ValueError(error)
    return hits, totals, 0


def compact(lines, label, baseline=None, limit=8, width=190, page=1, after=None, *, index=False, gh=False, node_spec=False, nextest=False, pytest=False, libtest=False):
    if libtest and (node_spec or pytest or nextest or after is not None):
        raise ValueError("Use --libtest alone without --after.")
    if pytest and (nextest or node_spec or after is not None):
        raise ValueError("Use --pytest without --after, --node-spec or --nextest.")
    if nextest and (node_spec or after is not None):
        raise ValueError("Use --nextest without --after or --node-spec.")
    if node_spec and after is not None:
        raise ValueError("--node-spec requires a complete log without --after.")

    def select(source):
        if libtest:
            return libtest_failures(source, gh)
        if pytest:
            return pytest_failures(source, gh)
        if nextest:
            return nextest_failures(source, gh)
        return node_failures(source, gh) if node_spec else scan(source, after, gh=gh)

    hits, totals, start = select(lines)
    rows = [f"Current {label} | {len(lines)} lines | status unknown; inspect runner exit separately."]
    if gh:
        rows.append("GitHub CLI: grouped by job, step and signal.")
    if libtest:
        rows.append("Rust libtest: compare names for the same target only. Cause ignored.")
    if pytest:
        rows.append("pytest: final FAILED/ERROR by outcome and node ID only. Cause ignored.")
    if nextest:
        rows.append("Nextest: final FAIL by binary and test name only. Timing, order and cause ignored.")
    if node_spec:
        rows.append("Node spec: final failures by location and name only. Duration and cause ignored.")
    if after is not None:
        rows.append(f"Restricted to section after C{start} (last matching marker).")
    before = {}
    if baseline is not None:
        old_label, old_lines = baseline
        before, _, old_start = select(old_lines)
        if after is not None:
            rows.append(f"Previous section after P{old_start}.")
        key = "location and name only" if node_spec else "exact signal text only"
        if pytest:
            key = "outcome and node ID only"
        if libtest:
            key = "test name only"
        if nextest:
            key = "binary and test name only"
        rows.append(f"Previous {old_label} | {len(old_lines)} lines | {key}; absent does not mean fixed.")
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
            ref = f"{source}{number}{qty}"
            if (node_spec or nextest or pytest or libtest) and title == "repeated":
                ref += f" (P{before[s][0]})"
            if (node_spec or nextest or pytest or libtest) and not index:
                scope, location, name = s
                s = scope + location + " | " + name
            rows.append(ref if index else f"{ref} {quoted(s, width)}")
    rows.append(f"Current summaries: {len(totals)}; {max(0,len(totals)-8)} not shown")
    selected = set(totals[-8:])
    selected.update(range(max(start+1,len(lines)-2),len(lines)+1))
    if index:
        rows.append("Summary lines and tail: " + " ".join(f"C{n}" for n in sorted(selected)))
    else:
        rows.append("Summary lines and tail:")
        for n in sorted(selected):
            rows.append(f"C{n} {quoted(lines[n-1],width)}")
    rows.append("Heuristic excerpt. C=current, P=previous. Read originals for context or missing diagnostics.")
    return "\n".join(rows)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", help="current text log")
    parser.add_argument("--since", metavar="OLD", help="previous log for comparison")
    parser.add_argument("--gh", action="store_true", help="read saved gh run view logs with tab-separated job and step labels")
    formats = parser.add_mutually_exclusive_group()
    formats.add_argument("--pytest", action="store_true", help="compare final pytest FAILED/ERROR entries by outcome and node ID")
    formats.add_argument("--libtest", action="store_true", help="compare Rust pretty results from one test binary by name")
    formats.add_argument("--nextest", action="store_true", help="compare final cargo-nextest FAIL entries by binary and test name")
    formats.add_argument("--node-spec", action="store_true", help="compare final Node spec failures by location and name")
    parser.add_argument("--after", help="scan only after the last line containing this literal in each log")
    parser.add_argument("--limit", type=int, default=8, help="distinct signals per group (1 to 100)")
    parser.add_argument("--page", type=int, default=1, help="one-based signal page per group")
    view = parser.add_mutually_exclusive_group()
    view.add_argument("--index", action="store_true", help="omit log text, including summaries and tail")
    view.add_argument("--peek", metavar="A:B", help="preview up to 8 lines with clipping (requires --expect)")
    view.add_argument("--lines", metavar="A:B", help="retrieve an inclusive line range without clipping")
    parser.add_argument("--expect", metavar="ID", help="require the 16-character snapshot ID")
    opts = parser.parse_args(argv)
    if opts.after is not None and not opts.after.strip():
        parser.error("--after needs a nonblank marker")
    if not 1 <= opts.limit <= 100:
        parser.error("--limit must be 1 to 100")
    if opts.page < 1:
        parser.error("--page must be positive")
    preview = opts.peek is not None
    if preview and not opts.expect:
        parser.error("--peek needs --expect ID from the report")
    span = opts.peek if preview else opts.lines
    if span is not None and (opts.libtest or opts.pytest or opts.nextest or opts.node_spec or opts.gh or opts.after is not None or opts.since is not None or opts.page != 1 or opts.limit != 8):
        parser.error("Use one log without paging for line retrieval")
    try:
        label, lines = read_log(opts.file)
        if opts.expect is not None and opts.expect != label:
            raise ValueError("Snapshot changed. Check the new report before retrieving lines.")
        if span is not None:
            if not re.fullmatch(r"[1-9][0-9]{0,5}:[1-9][0-9]{0,5}", span):
                raise ValueError("Use START:END with one-based line numbers.")
            a, b = map(int, span.split(":"))
            maximum = 8 if preview else 200
            if not 1 <= a <= b <= len(lines) or b-a >= maximum:
                raise ValueError(f"Select 1 to {maximum} existing lines in order.")
            def render(line):
                return quoted(line, 190) if preview else json.dumps(line, ensure_ascii=True)
            report = "\n".join(f"{n} {render(lines[n-1])}" for n in range(a,b+1))
        else:
            previous = read_log(opts.since) if opts.since is not None else None
            report = compact(lines, label, previous, opts.limit, page=opts.page, after=opts.after, index=opts.index, gh=opts.gh, node_spec=opts.node_spec, nextest=opts.nextest, pytest=opts.pytest, libtest=opts.libtest)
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
