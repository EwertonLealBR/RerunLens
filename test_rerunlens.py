import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import rerunlens as app


class Lens(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "current run.txt"
        self.path.write_bytes(b"ok 1\r\nERROR broken\r\nend\r\n")

    def cli(self, *args, code=0):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                status = app.main([str(self.path), *args])
            except SystemExit as e:
                status = e.code
        self.assertEqual(status, code, err.getvalue())
        if code:
            self.assertEqual(out.getvalue(), "")
            return err.getvalue()
        self.assertEqual(err.getvalue(), "")
        return out.getvalue()

    def test_snapshot_and_unchanged_file(self):
        before = self.path.read_bytes()
        label = self.cli().split()[1]
        self.assertEqual(self.cli("--lines","2:2","--expect",label), '2 "ERROR broken"\n')
        self.assertEqual(self.path.read_bytes(), before)
        self.path.write_bytes(before.replace(b"\r\n", b"\n"))
        self.assertIn("Snapshot changed", self.cli("--expect",label,code=2))

    def test_color_and_counts(self):
        old = self.path.with_name("previous.txt")
        old.write_bytes(b"ERROR old\nERROR broken\nERROR broken\n")
        self.path.write_bytes(b"\x1b[31mERROR broken\x1b[0m\nFAIL new\n")
        r = self.cli("--since",str(old))
        for item in ['C1 x2->1 "ERROR broken"', 'P1 "ERROR old"', 'C2 "FAIL new"',
                     'new: 1 distinct','repeated: 1 distinct','absent: 1 distinct','absent does not mean fixed']:
            self.assertIn(item, r)
        self.assertNotIn("\x1b",r)

    def test_unrecognized_and_zero_tests(self):
        r = app.compact(["custom output","no tests ran in 0.01s"],"123")
        self.assertIn("status unknown",r)
        self.assertIn("Current summaries: 1",r)
        self.assertIn("0 hits",r)

    def test_failure_signals(self):
        data = ["not ok 3 - parse", "--- FAIL: TestGo (0s)", "FAIL test", "✖ task",
                "x.ts(1,2): error TS2322: invalid", "E   AssertionError: value",
                "FAILED test_x.py::test_y", "test_t (T) ... ERROR", "ValueError: bad", "[ERROR] broken"]
        self.assertEqual(list(app.scan(data)[0]),data)
        self.assertEqual(app.scan(["ok 3 - error handling", "0 failed", "errorless", "test_x ... ok"])[0],{})

    def test_rust_same_count_different_failures(self):
        totals = "test result: FAILED. 9 passed; 1 failed; 0 ignored"
        current = ["test alpha ... ok", "test beta ... FAILED", totals] + ["done"]*4
        previous = ["test alpha ... FAILED", "test beta ... ok", totals]
        r = app.compact(current, "now", ("old", previous))
        self.assertIn('C2 "test beta ... FAILED"', r)
        self.assertIn('P1 "test alpha ... FAILED"', r)
        self.assertNotIn('C1 "', r)

    def test_rust_uncaptured_failure(self):
        line = "thread 'stream::test_roundtrip' (15240) panicked at src/lib.rs:12:4:"
        older = "thread 'stream::test_alpha' panicked at src/lib.rs:26:5:"
        hits, _, _ = app.scan(["test stream::test_roundtrip ... ", line, "FAILED", older])
        self.assertEqual(list(hits), [line, "FAILED", older])

    def test_jest_failure_names(self):
        names = ["  ● Test suite failed to run", "  ● Chat › keeps the final argument"]
        normal = ["  ● Console", "  ● Test suite passed", "  ● Reminder"]
        self.assertEqual(list(app.scan(names+normal)[0]), names)

    def test_check_every_signal_page(self):
        data = ["FAIL test"+str(i) for i in range(300)] + ["end"]*3
        shown = []
        for page in range(1,39):
            r = app.compact(data,"123",page=page)
            shown.extend(int(s.split()[0][1:]) for s in r.splitlines() if s.startswith("C") and '"FAIL' in s)
        self.assertEqual(shown, list(range(1,301)))
        with self.assertRaises(ValueError):
            app.compact(data,"123",page=39)

    def test_last_section_only(self):
        self.path.write_bytes(b"marker\nERROR stale\nmarker\nFAILED current\n")
        out = self.cli("--after","marker")
        self.assertNotIn("stale",out)
        self.assertIn('C4 "FAILED current"',out)
        self.assertIn("after C3",out)
        self.cli("--after","stale?",code=2)
        self.cli("--after","current",code=2)
        self.cli("--after","  ",code=2)

    def test_old_section_must_exist(self):
        old = self.path.with_name("before.txt")
        old.write_bytes(b"another test\n")
        self.cli("--since",str(old),"--after","ok",code=2)

    def test_bounds(self):
        for rows in ["0:1","3:2","1:4","-1:1","02:3","two","1:1:1",""]:
            self.cli("--lines",rows,code=2)
        self.cli("--lines","1:1","--since",str(self.path),code=2)
        self.cli("--lines","2:3","--after","ok",code=2)
        self.cli("--limit","0",code=2)
        self.cli("--limit","101",code=2)
        self.cli("--page","0",code=2)
        self.path.write_bytes(b"line\n"*201)
        self.cli("--lines","1:201",code=2)
        self.assertEqual(len(self.cli("--lines","1:200").splitlines()),200)

    def test_no_truncated_input(self):
        with patch.object(app,"CAP",5):
            self.cli(code=2)
        with patch.object(app,"MAX_ROWS",2):
            self.cli(code=2)
        for data in (b"", b"\x00", b"\xff", b"\xef\xbb\xbf"):
            self.path.write_bytes(data)
            self.cli(code=2)

    def test_escaped_full_line_roundtrip(self):
        line = "ERROR " + "ação"*300 + "\x1b[31m\u202eend"
        self.path.write_bytes(line.encode("utf8"))
        self.assertIn("[clipped]",self.cli())
        shown = self.cli("--lines","1:1")
        self.assertTrue(shown.isascii())
        self.assertEqual(json.loads(shown[2:]),line)

    def test_many_summaries(self):
        r = app.compact(["# tests 4"]*20,"abc")
        self.assertIn("20; 12 not shown",r)
        self.assertNotIn("C12 ",r)
        self.assertIn("C13 ",r)

    def test_full_demo(self):
        from demo import demo
        summary, context = demo()
        self.assertIn('C290 "not ok 290 - keep multiline note"', summary)
        self.assertIn('P309 "not ok 309 - export invoice"', summary)
        self.assertIn('C20 x1->1 "not ok 20 - price rounding"', summary)
        self.assertIn('291 "  expected two lines, received one"', context)

    def test_no_log_text_in_index(self):
        old = self.path.with_name("old.txt")
        old.write_bytes(b"private head\nERROR PRIVATE_OLD\nERROR PRIVATE_BOTH\n")
        self.path.write_bytes(b"ERROR PRIVATE_NEW\nERROR PRIVATE_BOTH\nERROR PRIVATE_BOTH\n"
                              b"# fail 1 PRIVATE_TOTAL\nPRIVATE_TAIL\n")
        report = self.cli("--index", "--since", str(old))
        for marker in ("\nC1\n", "\nC2 x1->2\n", "\nP2\n", "C4", "C5", "status unknown"):
            self.assertIn(marker, report)
        self.assertNotIn("PRIVATE", report)
        self.assertNotIn("PRIVATE", self.cli("--index"))

    def test_paged_index_no_text(self):
        self.path.write_bytes(b"PRIVATE_START\nERROR PRIVATE_FIRST\nERROR PRIVATE_SECOND\n")
        report = self.cli("--after","PRIVATE_START","--index","--limit","1","--page","2")
        self.assertIn("1 not shown (page 2)\nC3\n", report)
        self.assertNotIn("PRIVATE", report)

    def test_peek_requires_the_matching_snapshot(self):
        self.path.write_bytes(("FAIL " + "漢字"*5000 + " \x1b[0mEND\nok\n").encode())
        label = self.cli("--index").split()[1]
        preview = self.cli("--peek","1:2","--expect",label)
        self.assertIn("FAIL ", preview)
        self.assertIn("[clipped]", preview)
        self.assertIn("END", preview)
        self.assertTrue(preview.isascii())
        self.assertLess(len(preview), 280)
        self.assertNotIn("\x1b",preview)
        self.assertIn('2 "ok"',preview)
        self.cli("--peek","1:1",code=2)
        self.path.write_bytes(b"ERROR new log\n")
        self.assertIn("Snapshot changed",self.cli("--peek","1:1","--expect",label,code=2))

    def test_preview_limits_and_incompatibilities(self):
        self.path.write_bytes(b"ERROR private\n"*9)
        label = self.cli().split()[1]
        self.assertEqual(len(self.cli("--peek","1:8","--expect",label).splitlines()),8)
        for args in [("--peek","1:9"), ("--index","--lines","1:1"), ("--index","--peek","1:1"),
                     ("--peek","1:1","--since",str(self.path)), ("--peek","1:1","--page","2"),
                     ("--peek","1:1","--lines","1:1"), ("--peek","0:1"), ("--peek","1:10")]:
            self.cli(*args,"--expect",label,code=2)

    def test_go_compiler_locations_require_a_column_and_detail(self):
        data = ["cmd/app.go:9:6: undefined: cart", r".\cart.go:12:8: cannot use price"]
        unrelated = ["tests.go:32: printed by test", "cart.go:12:4", "renamed.go:1:2:  "]
        self.assertEqual(list(app.scan(data + unrelated)[0]),data)

    def test_go_paths_with_spaces_and_drive_letters(self):
        rows = [r"C:\build dir\item price.go:2:17: undefined: cost",
                "cart checkout/prices.go:2:17: undefined: cost",
                "   preços finais.go:2:17: undefined: cost",
                "/tmp/go work/main.go:2:17: undefined: cost"]
        stamp = "2026-12-29T09:00:00.0000000Z "
        self.path.write_bytes(("\r\n".join(stamp+s for s in rows)).encode())
        report = self.cli("--index")
        self.assertIn("4 distinct / 4 hits", report)
        self.assertNotIn("cost", report)
        self.assertNotIn("build dir", report)
        self.assertEqual(list(app.scan(rows)[0]), rows)

    def test_go_mentions_and_incomplete_locations(self):
        notes = ["ok 3 - prints example.go:2:17: undefined: cost",
                 "NOTICE: see cart checkout/prices.go:2:17: example",
                 "cart item.go:2: expected output", "cart item.go:2:1:  ",
                 "ok - file.go:1:2: ordinary example", " " * 100000 + "end"]
        self.assertFalse(app.scan(notes)[0])
        self.assertEqual(len(app.scan(["ok.go:2:4: undefined: a",
                                      "ok file.go:2:4: undefined: b"])[0]), 2)

    def test_first_tap_page_prioritizes_failures_over_todo_without_dropping_evidence(self):
        rows = ["not ok 1 - cost # TODO pending", "  error: |-",
                "not ok 2 - fees # todo", "not ok 3 - wrong currency",
                "not ok 4 - wrong total", "not ok 5 - later # SKIP",
                "# fail 2", "# todo 2"]
        pages = [app.compact(rows, "abc", limit=2, page=p, index=True).splitlines()[2:4]
                 for p in (1, 2, 3)]
        self.assertEqual(pages, [["C4", "C5"], ["C1", "C2"], ["C3", "C6"]])

    def test_tap_order_without_directives_is_stable(self):
        rows = ["error: build", "not ok 2 - look at TODO text", "not ok 3 - # TODOish"]
        self.assertEqual(app.compact(rows, "abc", index=True).splitlines()[2:5],
                         ["C1", "C2", "C3"])

    def test_tap_comparison_preserves_counts_and_previous_locations(self):
        now = ["not ok 1 - a # TODO", "not ok 2 - b", "not ok 2 - b"]
        old = ["not ok 1 - a # TODO", "not ok 2 - b", "not ok 3 - c"]
        report = app.compact(now, "abc", ("other", old), index=True)
        self.assertIn("C2 x1->2\nC1 x1->1", report)
        self.assertIn("absent: 1 distinct / 1 hits; 0 not shown (page 1)\nP3\n", report)

    def test_ci_timestamp_is_not_a_new_failure(self):
        today = "2026-12-29T06:24:00.1234567Z "
        yesterday = "2026-12-28T07:00:00.123Z "
        rows = ["--- FAIL: TestCart (0.00s)", "error[E0308]: mismatched types",
                "   × checkout > amount", "x.ts(5,8): error TS2322: type"]
        self.path.write_bytes(("\n".join(today+s for s in rows+["# fail 4"])).encode())
        old=self.path.with_name("previous.log")
        old.write_bytes(("\n".join(yesterday+s for s in rows)).encode())
        result=self.cli("--since",str(old))
        self.assertIn("repeated: 4 distinct / 4 hits",result)
        self.assertIn("Current summaries: 1",result)
        self.assertIn(today,self.cli("--peek","1:1","--expect",result.split()[1]))
        self.assertFalse(app.scan(["2026-12-29T06:24:00.123Znot ok 1 - fixture"])[0])

    def test_gh_keeps_jobs_and_steps_separate_across_reruns(self):
        old = self.path.with_name("old.log")
        then = "2026-12-28T12:00:00.1234567Z "
        now = "2026-12-29T12:00:01Z "
        old.write_bytes((f"linux\ttest\t{then}ERROR cart\n"
                         f"windows\ttest\t{then}ERROR cart\n").encode())
        self.path.write_bytes((f"linux\ttest\t\ufeff{now}ERROR cart\r\n"
                               f"linux\ttest\t{now}ERROR cart\r\n"
                               f"linux\tlint\t{now}ERROR cart\r\n"
                               f"FAIL job\tERROR step\t{now}ok 5 - ready\r\n"
                               f"linux\ttest\t{now}# fail 1\r\n").encode())
        report = self.cli("--gh", "--since", str(old))
        self.assertIn('C3 "linux\\tlint\\tERROR cart"', report)
        self.assertIn('C1 x1->2 "linux\\ttest\\tERROR cart"', report)
        self.assertIn('P2 "windows\\ttest\\tERROR cart"', report)
        self.assertIn("new: 1 distinct / 1 hits", report)
        self.assertIn("Current summaries: 1", report)
        self.assertIn(now, self.cli("--peek","2:2","--expect",report.split()[1]))

    def test_gh_missing_panic_location_and_unknown_step(self):
        msg = "thread 'lease::renew' (123) panicked at src/lease.rs:294:9:"
        line = "checks:tests\tUNKNOWN STEP\t2026-12-28T21:20:16.8832590Z " + msg
        self.path.write_bytes((line + "\nplain\tstep\t--- FAIL: TestGo (0.00s)\n").encode())
        report = self.cli("--gh", "--index")
        self.assertIn("C1\nC2\n", report)
        self.assertNotIn("lease", report)
        self.assertNotIn("UNKNOWN", report)
        self.assertNotIn("checks", report)

    def test_actions_error_annotation_survives_cleanup_without_inventing_a_cause(self):
        line = "##[error]Process completed with exit code 1."
        messages = ["##[warning]example", "printed ##[error] example", line] + ["cleanup"] * 10
        for gh in [False, True]:
            prefix = "unit\tUNKNOWN STEP\t" if gh else ""
            rows = [prefix + "2026-12-28T21:20:16Z " + s for s in messages]
            report = app.compact(rows, "abc", index=True, gh=gh)
            self.assertIn("signals: 1 distinct / 1 hits", report)
            self.assertIn("\nC3\n", report)
            self.assertIn("status unknown", report)
            self.assertNotIn("exit code", report)

    def test_gh_tap_priority_uses_message_only_and_preserves_tabs(self):
        self.path.write_bytes(b"unit\tstep\tnot ok 2 - idea # TODO\n"
                              b"unit\tstep\tERROR other\n"
                              b"unit\t# TODO\tnot ok 4 - price\twith tax\n")
        report = self.cli("--gh","--limit","1")
        self.assertIn('C3 "unit\\t# TODO\\tnot ok 4 - price\\twith tax"', report)
        self.assertIn("C1\n", self.cli("--gh","--index","--limit","1","--page","2"))

    def test_gh_rejects_mixed_inputs_without_disclosing_lines(self):
        old = self.path.with_name("before.txt")
        old.write_bytes(b"hidden-error-message\n")
        self.path.write_bytes(b"linux\ttest\tERROR old\n")
        self.assertNotIn("hidden", self.cli("--gh","--since",str(old),code=2))
        self.cli("--gh", "--lines","1:1",code=2)
        for row in [b"prefix", b"a\tb", b"\tname\tmessage", b"a\t\tmessage"]:
            self.path.write_bytes(b"linux\ttest\tERROR old\n" + row)
            self.assertIn("job", self.cli("--gh",code=2))

    def test_gh_after_does_not_match_step_label(self):
        self.path.write_bytes(b"unit\tbuild\tERROR old\nunit\tbuild\tBEGIN\n"
                              b"unit\tBEGIN\tERROR new\nunit\tBEGIN\t\n")
        self.assertIn("C3", self.cli("--gh","--index","--after","BEGIN"))
        self.assertIn("0 hits", self.cli("--index"))

    def node_log(self, failures, *, scope="", time="3.11", other="private cause"):
        count = len(failures)
        rows = ["✖ suite (3ms)", f"ℹ tests {count + 1}", "ℹ suites 1", "ℹ pass 1",
                f"ℹ fail {count}", "ℹ cancelled 0", "ℹ skipped 0", "ℹ todo 0", "ℹ duration_ms 10"]
        if failures:
            rows.extend(["", "✖ failing tests:"])
        for at, name in failures:
            rows.extend(["", "test at " + at, f"✖ {name} ({time}ms)", "  Error: " + other])
        return "".join(scope + s + "\n" for s in rows)

    def test_node_spec_duration_and_details_are_not_part_of_identity(self):
        cases = [("file a.js:8:3", "a (7ms)"), ("b.js:1:3", "b")]
        prev = self.path.with_name("previous.txt")
        prev.write_text(self.node_log(cases), encoding="utf8")
        self.path.write_text(self.node_log(cases[::-1], time="789", other="a new reason"), encoding="utf8")
        report = self.cli("--node-spec", "--since", str(prev))
        self.assertIn("new: 0 distinct", report)
        self.assertIn("repeated: 2 distinct / 2 hits", report)
        self.assertIn("file a.js:8:3", report)
        self.assertIn("a (7ms)", report)
        self.assertIn("C14 x1->1 (P18)", report)
        self.assertIn("cause", report)
        self.assertIn("new: ", self.cli("--since", str(prev)))
        self.assertNotIn("new: 0 distinct", self.cli("--since", str(prev)))

    def test_node_spec_location_and_name_both_matter(self):
        prev = self.path.with_name("previous.txt")
        prev.write_text(self.node_log([("a.js:1:1", "x"), ("b.js:1:1", "y")]), encoding="utf8")
        self.path.write_text(self.node_log([("a.js:2:1", "x"), ("b.js:1:1", "z")]), encoding="utf8")
        report = self.cli("--node-spec", "--since", str(prev), "--limit", "1", "--page", "2")
        self.assertIn("new: 2 distinct", report)
        self.assertIn("absent: 2 distinct", report)
        self.assertIn("C18", report)
        self.assertIn("P18", report)
        self.assertIn("repeated: 0 distinct", report)

    def test_node_spec_index_and_duplicate_counts(self):
        cases = [(r"C:\dir\hidden.spec.js:3:15", "private name")]
        prev = self.path.with_name("previous.txt")
        prev.write_text(self.node_log(cases), encoding="utf8")
        self.path.write_text(self.node_log(cases * 2).replace("✖", "\x1b[31m✖\x1b[0m"), encoding="utf8")
        report = self.cli("--node-spec", "--index", "--since", str(prev))
        self.assertIn("repeated: 1 distinct / 2 hits", report)
        self.assertIn("C14 x1->2 (P14)", report)
        for secret in ("private", "hidden", "suite (3ms)"):
            self.assertNotIn(secret, report)
        self.assertIn("private name", self.cli("--peek", "14:14", "--expect", report.split()[1]))

    def test_node_spec_rejects_invalid_incomplete_or_joined_runs(self):
        good = self.node_log([("private.js:8:4", "private")])
        for bad in ("ERROR private", good + good, good.split("test at")[0],
                    good.replace("ℹ fail 1", "ℹ fail 0"), good.replace("test at", "missing"),
                    good.replace("3.11ms", "oops"), good.replace("ℹ cancelled 0", "ℹ cancelled 1"),
                    good.replace("ℹ pass 1", "ℹ pass 2"), good.replace("✖ private", "✖ private\nnext")):
            self.path.write_text(bad, encoding="utf8")
            self.assertNotIn("private", self.cli("--node-spec", "--index", code=2))
        prev = self.path.with_name("previous.txt")
        prev.write_text("ERROR private", encoding="utf8")
        self.path.write_text(good, encoding="utf8")
        self.assertNotIn("private", self.cli("--node-spec", "--since", str(prev), code=2))
        self.cli("--node-spec", "--after", "suite", code=2)
        self.cli("--node-spec", "--lines", "1:1", code=2)

    def test_node_spec_empty_failure_list_is_not_a_status(self):
        self.path.write_text(self.node_log([]), encoding="utf8")
        result = self.cli("--node-spec", "--index")
        self.assertIn("status unknown", result)
        self.assertIn("signals: 0 distinct", result)
        self.path.write_text(self.node_log([]) + "✖ second run (4ms)\n", encoding="utf8")
        self.cli("--node-spec", code=2)

    def test_node_spec_accepts_skip_and_todo_in_totals(self):
        sample = self.node_log([]).replace("ℹ tests 1", "ℹ tests 3")
        sample = sample.replace("skipped 0", "skipped 1").replace("todo 0", "todo 1")
        self.path.write_text(sample, encoding="utf8")
        self.assertIn("signals: 0 distinct", self.cli("--node-spec"))

    def test_node_spec_signal_gh_job_is_part_of_identity(self):
        prev = self.path.with_name("previous.txt")
        failure = [("app.js:4:8", "loading")]
        prev.write_text(self.node_log(failure, scope="mac\tunit\t"), encoding="utf8")
        self.path.write_text(self.node_log(failure, scope="linux\tunit\t"), encoding="utf8")
        result = self.cli("--node-spec", "--gh", "--since", str(prev))
        self.assertIn("new: 1 distinct", result)
        self.assertIn("absent: 1 distinct", result)
        self.assertIn("repeated: 0 distinct", result)

    def test_node_spec_gh_single_step(self):
        prefix = "ubuntu\tunit\t2026-12-29T11:30:11Z "
        sample = self.node_log([("app.js:4:8", "loading")], scope=prefix)
        self.path.write_text(sample, encoding="utf8")
        self.assertIn("signals: 1 distinct", self.cli("--node-spec", "--gh"))
        self.path.write_text(sample.replace("ubuntu", "mac", 1), encoding="utf8")
        self.cli("--node-spec", "--gh", code=2)


    def test_node_spec_location_name_boundary_survives_spaces(self):
        cases = [("first.js:8:3", "second.js:1:3 example"), ("first.js:8:3 second.js:1:3", "example")]
        self.path.write_text(self.node_log(cases), encoding="utf8")
        self.assertIn("signals: 2 distinct", self.cli("--node-spec", "--index"))

    def test_nextest_compares_final_pairs_and_ignores_times(self):
        old = self.path.with_name("old.txt")
        old.write_text(
            "     Summary [ 297.081s] 16383 tests run: 16381 passed (1 slow), 2 failed, 39 skipped\n"
            "        SLOW [  34.460s] ( 7000/16383) lib slow_case\n"
            "        FAIL [   0.002s] ( 7001/16383) binary first case\n"
            "        FAIL [   0.040s] ( 7002/16383) crate::lib another_test\n")
        self.path.write_text(
            "        FAIL [   0.500s] (2/3) binary first case\n"
            "     Summary [   0.700s] 3 tests run: 1 passed, 2 failed, 0 skipped\n"
            "        FAIL [   0.020s] (1/3) other another_test\n"
            "        FAIL [   0.500s] (2/3) binary first case\n"
            "error: test run failed\n")
        report = self.cli("--nextest", "--since", str(old))
        self.assertIn('C3 "other | another_test"', report)
        self.assertIn('C4 x1->1 (P3) "binary | first case"', report)
        self.assertIn('P4 "crate::lib | another_test"', report)
        self.assertIn("new: 1 distinct", report)
        self.assertNotIn("slow_case", report)
        self.assertNotIn("another_test", self.cli("--nextest", "--index", "--since", str(old)))

    def test_nextest_empty_report_and_single_test(self):
        self.path.write_text("     Summary [   0.100s] 0 tests run: 0 passed, 0 skipped\n")
        self.assertIn("status unknown", self.cli("--nextest"))
        self.path.write_text("     Summary [   0.100s] 1 test run: 0 passed, 1 failed, 0 skipped\n"
                             "        FAIL [   1.000s] my-binary-id test1\n")
        self.assertIn("signals: 1 distinct", self.cli("--nextest"))

    def test_nextest_rejects_incomplete_and_uncertain_reports(self):
        summary = "     Summary [  12.500s] 3 tests run: 2 passed, 1 failed, 0 skipped\n"
        fail = "        FAIL [   0.010s] (2/3) lib private\n"
        for log in (fail, summary, summary + fail * 2, (summary + fail) * 2,
                    summary.replace("2 passed", "1 passed") + fail,
                    summary.replace("3 tests", "3/4 tests") + fail,
                    summary.replace("1 failed", "1 timed out") + fail,
                    summary + fail.replace("2/3", "4/3"),
                    summary + fail.replace("2/3", "2/5"),
                    summary + fail.replace("2/3", "0/3"),
                    summary + fail.replace("FAIL", "ABORT"),
                    summary + fail + "        FAIL [broken\n",
                    summary.replace("2 passed, 1 failed", "1 passed, 2 failed") + fail * 2):
            with self.subTest(log=log):
                self.path.write_text(log)
                self.assertNotIn("private", self.cli("--nextest", "--index", code=2))
        self.path.write_text(summary + fail)
        for args in (("--node-spec",), ("--lines", "1:1"), ("--after", "Summary")):
            self.cli("--nextest", *args, code=2)

    def test_nextest_gh_scope_and_ansi(self):
        header = "mac\tunit\t2026-12-29T01:02:03.000Z "
        log = header + "     Summary [ 1.020s] 2 tests run: 1 passed, 1 failed, 0 skipped\n" + header + "        \x1b[31mFAIL\x1b[0m [ 0.011s] ( 1/2) lib private\n"
        old = self.path.with_name("old.txt")
        old.write_text(log.replace("mac", "linux"))
        self.path.write_text(log)
        r = self.cli("--nextest", "--gh", "--index", "--since", str(old))
        self.assertIn("new: 1 distinct", r)
        self.assertIn("absent: 1 distinct", r)
        self.assertNotIn("private", r)
        self.path.write_text(log.replace("unit", "other", 1))
        self.cli("--nextest", "--gh", code=2)

    def test_nextest_does_not_guess_at_stress_runs_or_invalid_slow_counts(self):
        summary = "Summary [ 12.500s] 3 tests run: 2 passed (1 slow), 1 failed, 0 skipped\n"
        fail = "FAIL [ 0.010s] (2/3) lib private\n"
        for sample in (summary + "FAIL [ 0.010s] [2/3] (2/3) lib private\n",
                       summary.replace("1 slow", "7 slow") + fail,
                       summary + fail + "Starting 3 tests across 1 binary\n",
                       summary + fail + "TIMEOUT [ 60.000s] (3/3) lib timeout\n",
                       summary.replace("2 passed", "1 passed").replace("1 failed", "2 failed") +
                       fail + fail.replace("private", "other")):
            with self.subTest(sample=sample):
                self.path.write_text(sample)
                self.cli("--nextest", code=2)

    def test_missing_and_directories(self):
        self.path.unlink()
        self.assertNotIn(str(self.path),self.cli(code=2))
        self.path.mkdir()
        self.cli(code=2)

    def test_pytest_matches_by_outcome_and_full_id_without_reasons(self):
        old = self.path.with_name("before.txt")
        title = "==== short test summary info ====\n"
        old.write_text(title + "FAILED tests/a.py::test_id[01] - AssertionError: before\n"
                       "ERROR tests/a.py::test_id[02]\n1 failed, 1 error in 1.23s\n")
        self.path.write_text("E   AttributeError: noise\n" + title +
                             "FAILED tests/a.py::test_id[02]\n"
                             "FAILED tests/a.py::test_id[01] - PRIVATE (new reason)\n"
                             "2 failed, 3 passed in 0.05s\n")
        args = ("--pytest", "--since", str(old))
        view = self.cli(*args, "--index")
        self.assertIn("new: 1 distinct", view)
        self.assertIn("repeated: 1 distinct", view)
        self.assertIn("absent: 1 distinct", view)
        self.assertIn("C4 x1->1 (P2)", view)
        self.assertNotIn("test_id", view)
        self.assertIn("C3", view)
        self.assertIn("P3", view)
        self.assertNotIn("PRIVATE", view)
        self.assertIn("FAILED | tests/a.py::test_id[01]", self.cli(*args))

    def test_pytest_incomplete_delimiters_and_partial_runs(self):
        for text in ["=== 1 passed in 0.01s", "1 passed in 0.01s ==",
                     "=== 1 failed in 0.1s\n=== 1 passed in 0.1s ===",
                     "1 failed in 1s\n1 passed in 1s", "1 passed in 1s\n=== test session starts ===",
                     "== short test summary info ==\nFAILED t.py::test_one\n1 failed in 1s ===",
                     "== short test summary info ==\nERROR t.py::test_one\n1 failed in 1s"]:
            with self.subTest(text=text):
                self.path.write_text(text)
                self.cli("--pytest", code=2)

    def test_pytest_does_not_merge_call_and_teardown_or_different_parameters(self):
        self.path.write_text("== short test summary info ==\n"
                             "FAILED t.py::test_it[a] - body\nERROR t.py::test_it[a] - teardown\n"
                             "FAILED t.py::test_it[b]\n2 failed, 1 error in 1s\n")
        view = self.cli("--pytest", "--limit", "1", "--page", "2")
        self.assertIn("signals: 3 distinct / 3 hits", view)
        self.assertIn('C3 "ERROR | t.py::test_it[a]"', view)

    def test_pytest_gh_prefix_timing_and_ansi(self):
        prefix = "unit\ttest\t2026-12-21T10:10:10Z "
        lines = ["=== short test summary info ===",
                 "\x1b[31mFAILED\x1b[0m t.py::TestX::test_bad[1-2] - mismatch",
                 "=== 1 failed, 1 skipped, 2 warnings in 90.42s (0:01:30) ==="]
        self.path.write_text("\n".join(prefix + x for x in lines))
        self.assertIn("test_bad[1-2]", self.cli("--pytest", "--gh"))
        self.path.write_text(self.path.read_text().replace("unit", "other", 1))
        self.cli("--pytest", "--gh", code=2)

    def test_pytest_ci_continuations_and_passing_subtests(self):
        lines = ["=== short test summary info ===",
                 "FAILED test_a.py::test_length - AssertionError: assert 1 == 3",
                 " +  where 3 = len('abc')",
                 "FAILED test_a.py::test_list - assert [1] == [2]",
                 "", "  Full diff:", "  - [2]", "  + [1]",
                 "2 failed, 1 passed, 2 subtests passed in 0.13s"]
        self.path.write_text("\n".join(lines))
        report = self.cli("--pytest", "--index")
        self.assertIn("signals: 2 distinct / 2 hits", report)
        self.assertIn("\nC2\nC4\n", report)
        self.assertNotIn("abc", report)

    def test_pytest_github_runner_exit_follows_a_failure(self):
        prefix = "job\tstep\t2026-12-21T10:10:10.234Z "
        trailer = "##[error]Process completed with exit code 1."
        report = ["= short test summary info =", "ERROR t.py::test_db - fixture",
                  "1 error in 1.1s", trailer]
        self.path.write_text("\n".join(prefix + x for x in report))
        result = self.cli("--gh", "--pytest", "--index")
        self.assertIn("signals: 1 distinct / 1 hits", result)
        self.assertIn("\nC2\n", result)
        self.assertIn("C3 C4", result)
        for rows in (report + [trailer], report + ["new run"], report[:-1] + [trailer + " extra"],
                     report[:-1] + [trailer.replace("1.", "2.")], ["1 passed in 1.1s", trailer]):
            with self.subTest(rows=rows):
                self.path.write_text("\n".join(prefix + x for x in rows))
                self.cli("--gh", "--pytest", code=2)
        self.path.write_text("\n".join(report))
        self.cli("--pytest", code=2)

    def test_pytest_rejects_unattached_details_and_unsupported_subtests(self):
        header = "= short test summary info ="
        failed = "FAILED t.py::test_it - assert 1 == 2"
        total = "1 failed in 0.1s"
        for rows in ([header, "  details", failed, total],
                     [header, "FAILED t.py::test_it", "  details", total],
                     [header, failed, "  FAILED t.py::test_hidden - assert False", total],
                     [header, failed, "  ERROR t.py::test_hidden - assert False", total],
                     [header, failed, "SUBFAILED(i=1) t.py::test_sub - assert False", total],
                     [header, failed, "1 failed, 1 subtests failed in 0.1s"],
                     [header, failed, "1 failed, 2 subtests passed, 1 subtests passed in 0.1s"],
                     [header, failed, "  1 passed in 0.4s", total],
                     [header, failed, total, "  details"]):
            with self.subTest(rows=rows):
                self.path.write_text("\n".join(rows))
                self.cli("--pytest", code=2)

    def test_pytest_accepts_single_clean_run_and_rejects_unsupported_reports(self):
        self.path.write_text("..s\n2 passed, 1 skipped in 0.01s\n")
        self.assertIn("signals: 0 distinct", self.cli("--pytest"))
        for args in [("--after","x"), ("--node-spec",), ("--nextest",), ("--lines","1:1")]:
            self.cli("--pytest", *args, code=2)
        heading = "= short test summary info =\n"
        one = "FAILED t.py::test_it[a]\n"
        total = "1 failed in 0.42s\n"
        for report in ["", total, heading+one, heading+total, heading+one+one+total,
                       heading+one+"1 error in 0.1s", heading+one+total+"new run",
                       heading+"ERROR t.py\n1 error in 0.1s", heading+one+total+total,
                       heading+"FAILED t.py::test_it[a - b]\n"+total,
                       heading+one+"stopping after 1 failures\n"+total,
                       "no tests ran in 0.01s", "1 passed in 1.0s\n1 passed in 1.0s",
                       "1 failed in 0.4s\n1 passed in 1.1s", heading+one+"1 failed, 1 failed in 0.3s"]:
            with self.subTest(report=report):
                self.path.write_text(report)
                self.cli("--pytest",code=2)

    def test_libtest_distinguishes_failure_names_with_identical_totals(self):
        def log(name, pid):
            return (f"running 2 tests\ntest a ... ok\ntest {name} ... FAILED\n\nfailures:\n\n"
                    f"---- {name} stdout ----\nthread '{name}' ({pid}) panicked at src/main.rs:1:2:\n"
                    f"private message\n\nfailures:\n    {name}\n\n"
                    "test result: FAILED. 1 passed; 1 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.01s\n\n"
                    "error: test failed, to rerun pass `--bin demo`\n")
        old = self.path.with_name("before.txt")
        old.write_text(log("left::one", 10))
        self.path.write_text(log("right::one", 20))
        args = ["--libtest", "--since", str(old)]
        report = self.cli(*args)
        self.assertIn('C3 "FAILED | right::one"', report)
        self.assertIn('P3 "FAILED | left::one"', report)
        self.assertIn("repeated: 0 distinct", report)
        self.assertNotIn("private message", report)
        old.write_text("compiler line\n" + log("right::one", 42))
        index = self.cli(*args, "--index")
        self.assertIn("C3 x1->1 (P4)", index)
        self.assertNotIn("right", index)
        self.assertNotIn("private", index)

    def test_libtest_rejects_mixed_incomplete_or_misleading_results(self):
        good = ("running 1 test\ntest one ... FAILED\n\nfailures:\n\n"
                "failures:\n    one\n\ntest result: FAILED. 0 passed; 1 failed; 0 ignored; "
                "0 measured; 7 filtered out; finished in 1.15s\n")
        self.path.write_text(good)
        self.assertIn("signals: 1 distinct", self.cli("--libtest"))
        for log in [good + good, good.split("test result:")[0], good + "running 2 tests\n",
                    good + "private output", good.replace("failures:", "", 1),
                    good.replace("    one", "failures:\n    one"), good.replace("1 failed", "0 failed"),
                    good.replace("FAILED.", "ok."), good.replace("    one", "    other"),
                    good.replace("    one", "    one\n    one"), good.replace("    one", ""),
                    good.replace("test one ... FAILED", "test one ... ok"),
                    good.replace("1 test", "2 tests"), good.replace("1 test", "9"*5000+" tests"),
                    good.replace("test one", "test two ... FAILED\ntest one"),
                    good.replace("0 measured", "1 measured"), good.replace("1.15s", ""),
                    good.replace("test one", "test one ... ok\ntest one")]:
            with self.subTest(log=log[:32]):
                self.path.write_text(log)
                self.assertNotIn("private", self.cli("--libtest", "--index", code=2))
        for args in [("--after", "x"), ("--pytest",), ("--nextest",), ("--node-spec",), ("--lines", "1:1")]:
            self.cli("--libtest", *args, code=2)

    def test_libtest_expected_panic_that_never_happened(self):
        self.path.write_text("running 1 test\ntest expected - should panic ... FAILED\n"
                             "failures:\n---- expected stdout ----\nnote: test did not panic as expected\n"
                             "failures:\n    expected\ntest result: FAILED. 0 passed; 1 failed; 0 ignored; "
                             "0 measured; 0 filtered out; finished in 0.00s")
        self.assertIn('C2 "FAILED | expected"', self.cli("--libtest"))

    def test_libtest_clean_counts_skips_and_gh_scope(self):
        clean = ("running 2 tests\ntest a ... ok\ntest b ... ignored, windows only\n"
                 "test result: ok. 1 passed; 0 failed; 1 ignored; 0 measured; 1 filtered out; finished in 0.00s")
        self.path.write_text(clean)
        self.assertIn("signals: 0 distinct", self.cli("--libtest"))
        self.assertIn("status unknown", self.cli("--libtest"))
        tagged = "\n".join("job\tstep\t2026-09-01T12:34:56Z \x1b[32m" + line + "\x1b[0m" for line in clean.splitlines())
        self.path.write_text(tagged)
        self.assertIn("signals: 0 distinct", self.cli("--libtest", "--gh"))
        self.path.write_text(tagged.replace("job\t", "other\t", 1))
        self.cli("--libtest", "--gh", code=2)
        self.path.write_text(clean.replace("a ... ok", "b ... ok"))
        self.cli("--libtest", code=2)

if __name__ == "__main__":
    unittest.main()
