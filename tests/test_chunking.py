"""Tests for splitting oversized diffs and merging per-part reviews."""

import re
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from review_harness.adapters.base import EngineAdapter
from review_harness.chunking import drop_section, files_in, merge_reviews, split_diff
from review_harness import runner
from review_harness.runner import plan_workers, review_diff


def file_diff(path: str, hunks: int = 1, lines: int = 5, width: int = 20) -> str:
    out = [f"diff --git a/{path} b/{path}\n", "index 111..222 100644\n", f"--- a/{path}\n", f"+++ b/{path}\n"]
    for h in range(hunks):
        out.append(f"@@ -{h * 100 + 1},{lines} +{h * 100 + 1},{lines} @@\n")
        out.extend(f"+{path}:{h}:{i}:" + "q" * width + "\n" for i in range(lines))
    return "".join(out)


def size(text: str) -> int:
    return len(text.encode("utf-8"))


class TestSplitDiff(unittest.TestCase):
    def test_small_diff_is_one_part(self):
        diff = file_diff("a.py")
        self.assertEqual(split_diff(diff, 10_000), [diff])

    def test_whole_files_are_packed_in_order(self):
        diff = "".join(file_diff(f"f{i}.py") for i in range(10))
        parts = split_diff(diff, size(file_diff("f0.py")) * 3 + 10)
        self.assertGreater(len(parts), 1)
        self.assertEqual("".join(parts), diff)                  # nothing lost, nothing reordered
        for part in parts:
            self.assertTrue(part.startswith("diff --git "))       # every part starts at a file boundary
            self.assertLessEqual(size(part), size(file_diff("f0.py")) * 3 + 10)

    def test_large_file_splits_at_hunks_with_header_repeated(self):
        big = file_diff("big.py", hunks=8, lines=10)
        parts = split_diff(file_diff("a.py") + big, size(big) // 3)
        big_parts = [p for p in parts if "big.py" in p]
        self.assertGreater(len(big_parts), 1)
        for part in big_parts:
            self.assertTrue(part.startswith("diff --git a/big.py b/big.py\n"))
            self.assertIn("+++ b/big.py\n", part)
            self.assertTrue(re.search(r"(?m)^\+\+\+ b/big\.py\n@@ ", part))   # header then a whole hunk
            self.assertLessEqual(size(part), size(big) // 3)
        # Every added line survives exactly once
        added = [ln for p in parts for ln in p.splitlines() if ln.startswith("+big.py")]
        self.assertEqual(added, [ln for ln in big.splitlines() if ln.startswith("+big.py")])

    def test_oversized_hunk_and_line_still_fit(self):
        diff = file_diff("h.py", hunks=1, lines=200) + file_diff("min.js", lines=1, width=5000)
        parts = split_diff(diff, 1000)
        self.assertTrue(all(size(p) <= 1000 for p in parts))
        self.assertEqual(sum(p.count("q") for p in parts), diff.count("q"))

    def test_multibyte_budget(self):
        diff = file_diff("k.py", lines=1, width=0).replace(":\n", ":" + "가" * 500 + "\n")
        parts = split_diff(diff, 300)
        self.assertTrue(all(size(p) <= 300 for p in parts))
        self.assertEqual(sum(p.count("가") for p in parts), 500)

    def test_files_in(self):
        diff = file_diff("a.py") + file_diff("dir/b c.py") + (
            "diff --git a/gone.py b/gone.py\ndeleted file mode 100644\n--- a/gone.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-x\n")
        self.assertEqual(files_in(diff), ["a.py", "dir/b c.py", "gone.py"])


def review(summary: str, findings: str, previous: str | None = None) -> str:
    text = f"### Summary\n{summary}\n\n### Strengths\n- good {summary}\n\n### Findings\n{findings}"
    if previous is not None:
        text += f"\n\n### Previous findings\n{previous}"
    return text


class TestMergeReviews(unittest.TestCase):
    def test_counts_sum_and_sections_merge(self):
        parts = [
            (review("one", "[MAJOR]\n- `a.py:1` bad"), {"critical": 0, "major": 1, "minor": 0, "nit": 0}),
            (review("two", "No findings."), {"critical": 0, "major": 0, "minor": 0, "nit": 0}),
            (review("three", "[NIT]\n- `c.py:2` typo"), {"critical": 0, "major": 0, "minor": 0, "nit": 1}),
        ]
        text, counts = merge_reviews(parts, [["a.py"], ["b.py"], ["c.py"]], 500_000)
        self.assertEqual(counts, {"critical": 0, "major": 1, "minor": 0, "nit": 1})
        self.assertEqual([m for m in re.findall(r"(?m)^### .+$", text)], ["### Summary", "### Strengths", "### Findings"])
        self.assertIn("3개 묶음", text)
        self.assertIn("500,000 bytes", text)
        self.assertIn("**묶음 2/3 (`b.py`)** — two", text)
        self.assertIn("`a.py:1` bad", text)
        self.assertIn("`c.py:2` typo", text)
        self.assertNotIn("No findings.", text)          # one part's "No findings." must not hide others
        self.assertIn("- good one\n- good two", text)

    def test_all_parts_clean(self):
        zero = {"critical": 0, "major": 0, "minor": 0, "nit": 0}
        text, counts = merge_reviews([(review("a", "No findings."), zero)] * 2, [["a"], ["b"]], 1)
        self.assertIn("### Findings\nNo findings.", text)
        self.assertEqual(counts, zero)

    def test_heading_variants_and_unparseable_parts_keep_findings(self):
        major = {"critical": 0, "major": 1, "minor": 0, "nit": 0}
        parts = [
            ("## Summary\nvariant\n\n**Findings:**\n[MAJOR]\n- `a.py:1` variant bad", major),
            ("free-form text only: `b.py:2` broken", major),
            ("### Summary\nempty\n\n### Findings\nNo findings.", major),
        ]
        text, counts = merge_reviews(parts, [["a.py"], ["b.py"], ["c.py"]], 1)
        self.assertEqual(counts["major"], 3)
        self.assertIn("— variant", text)
        self.assertIn("`a.py:1` variant bad", text)
        self.assertIn("`b.py:2` broken", text)                     # kept verbatim, not dropped
        self.assertIn("묶음 3/3 (`c.py`) (개수는 있지만", text)    # counted but no body: raw text kept

    def test_previous_section_only_when_previous_findings_were_given(self):
        zero = {"critical": 0, "major": 0, "minor": 0, "nit": 0}
        stray = [(review("a", "No findings."), zero),
                 (review("b", "No findings.", "이전 findings 블록이 제공되지 않았습니다."), zero)]
        text, _ = merge_reviews(stray, [["a.py"], ["b.py"]], 1)
        self.assertNotIn("Previous findings", text)
        self.assertNotIn("제공되지 않았습니다", text)
        text, _ = merge_reviews([(review("a", "No findings."), zero)] * 2, [["a.py"], ["b.py"]], 1, has_previous=True)
        self.assertIn("### Previous findings\n- ➖ 어느 묶음도", text)

    def test_drop_section(self):
        text = review("s", "[NIT]\n- `x` y", "이전 findings 블록이 제공되지 않았습니다.")
        dropped = drop_section(text, "Previous findings")
        self.assertNotIn("Previous findings", dropped)
        self.assertNotIn("제공되지", dropped)
        self.assertTrue(dropped.endswith("- `x` y"))
        middle = "### Summary\ns\n\n## Previous findings\nstray\n\n### Findings\nNo findings."
        self.assertEqual(drop_section(middle, "Previous findings"), "### Summary\ns\n\n### Findings\nNo findings.")
        self.assertEqual(drop_section("### Summary\ns", "Previous findings"), "### Summary\ns")

    def test_previous_findings_drop_undecidable(self):
        zero = {"critical": 0, "major": 0, "minor": 0, "nit": 0}
        parts = [
            (review("a", "No findings.", "- `a.py` 문제: ✅ 해결됨 (수정됨)\n- `b.py` 문제: ➖ 판단불가 (없음)"), zero),
            (review("b", "No findings.", "- `a.py` 문제: ➖ 판단불가 (없음)\n- `b.py` 문제: ❌ 미해결"
                                          "\n- `c.py` 문제: ✅ 해결됨 (이전엔 ➖였음)"), zero),
        ]
        text, _ = merge_reviews(parts, [["a.py"], ["b.py"]], 1, has_previous=True)
        prev = text.split("### Previous findings", 1)[1]
        self.assertIn("✅ 해결됨", prev)
        self.assertIn("❌ 미해결", prev)
        self.assertNotIn("➖ 판단불가 (없음)", prev)
        self.assertIn("✅ 해결됨 (이전엔 ➖였음)", prev)            # ➖ in the evidence does not drop a ✅ line
        self.assertIn("#### 묶음 1/2", prev)


class FakeAdapter(EngineAdapter):
    def __init__(self, name, fail_on=(), max_prompt_bytes=None, delay=0.0):
        self.name, self.fail_on, self.max_prompt_bytes, self.calls = name, set(fail_on), max_prompt_bytes, []
        self.delay, self.running, self.peak, self.lock, self.dirs = delay, 0, 0, threading.Lock(), set()

    def detect(self):
        return True

    def run(self, prompt, work_dir, model=None, effort=None, timeout_sec=300):
        part = re.search(r"You see only part (\d+) of", prompt)
        n = int(part.group(1)) if part else 1
        with self.lock:
            self.calls.append(n)
            self.dirs.add(work_dir)
            self.running += 1
            self.peak = max(self.peak, self.running)
        time.sleep(self.delay)
        with self.lock:
            self.running -= 1
        if n in self.fail_on:
            return "quota exceeded", 1
        key = re.search(r"(REVIEW_SUMMARY_\w+)=", prompt).group(1)
        return review(f"{self.name} part {n}", "[MINOR]\n- `x` y") + f'\n{key}={{"critical":0,"major":0,"minor":1,"nit":0}}\n', 0


class TestReviewDiff(unittest.TestCase):
    DIFF = "".join(file_diff(f"f{i}.py", lines=20) for i in range(6))

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def run_review(self, adapters, part_bytes, max_parallel=1):
        return review_diff(self.DIFF, part_bytes, list(adapters), adapters, "DELIM", "REVIEW_SUMMARY_k",
                           self.tmp.name, None, None, previous_findings="- old", max_parallel=max_parallel)

    def test_single_call_drops_stray_previous_section(self):
        class Stray(FakeAdapter):
            def run(self, prompt, *a, **k):
                out, code = super().run(prompt, *a, **k)
                body, summary = out.rsplit("\n", 2)[0], out.rsplit("\n", 2)[1]
                return body + "\n\n### Previous findings\n이전 findings 블록이 제공되지 않았습니다.\n" + summary + "\n", code

        for prev, expected in ((None, False), ("- old", True)):
            result = review_diff(self.DIFF, size(self.DIFF), ["a"], {"a": Stray("a")}, "D", "REVIEW_SUMMARY_k",
                                 self.tmp.name, None, None, previous_findings=prev)
            self.assertEqual("### Previous findings" in result.review, expected, prev)

    def test_single_call_when_within_limit(self):
        a = FakeAdapter("a")
        result = self.run_review({"a": a}, size(self.DIFF))
        self.assertEqual((result.parts, a.calls, result.counts["minor"]), (1, [1], 1))
        self.assertNotIn("묶음", result.review)

    def test_parts_merge_and_stick_to_working_engine(self):
        a, b = FakeAdapter("a", fail_on={2}), FakeAdapter("b")
        result = self.run_review({"a": a, "b": b}, size(self.DIFF) // 3)
        self.assertGreaterEqual(result.parts, 3)
        self.assertEqual(result.counts["minor"], result.parts)
        self.assertEqual(result.engines, ["a", "b"])
        self.assertEqual(a.calls, [1, 2])                        # after the fallback, b keeps the remaining parts
        self.assertEqual(b.calls, list(range(2, result.parts + 1)))

    def test_parts_run_in_parallel_and_merge_in_order(self):
        a = FakeAdapter("a", delay=0.2)
        with patch.object(runner, "available_cpus", return_value=8), \
             patch.object(runner, "available_memory_bytes", return_value=8 * 2**30):
            started = time.monotonic()
            result = self.run_review({"a": a}, size(self.DIFF) // 3, max_parallel=0)
            elapsed = time.monotonic() - started
        self.assertGreaterEqual(result.parts, 3)
        self.assertGreater(a.peak, 1)                               # really concurrent
        self.assertLessEqual(a.peak, runner.DEFAULT_PARALLEL_CAP)
        self.assertLess(elapsed, 0.2 * result.parts)                # faster than one after another
        self.assertEqual(len(a.dirs), result.parts)                 # each CLI session has its own cwd
        order = [int(m) for m in re.findall(r"\*\*묶음 (\d+)/", result.review)]
        self.assertEqual(order, list(range(1, result.parts + 1)))  # merged in part order, not finish order

    def test_sensitive_alert_only_in_the_part_with_the_file(self):
        prompts = []

        class Capture(FakeAdapter):
            def run(self, prompt, *a, **k):
                prompts.append(prompt)
                return super().run(prompt, *a, **k)

        review_diff(self.DIFF, size(self.DIFF) // 3, ["a"], {"a": Capture("a")}, "DELIM", "REVIEW_SUMMARY_k",
                    self.tmp.name, None, None, sensitive_paths=["f0.py"], max_parallel=1)
        alerts = ["SECURITY SENSITIVE FILES ALERT" in p for p in prompts]
        self.assertEqual(alerts, [True] + [False] * (len(prompts) - 1))

    def test_unmatched_sensitive_path_alerts_every_part(self):
        prompts = []

        class Capture(FakeAdapter):
            def run(self, prompt, *a, **k):
                prompts.append(prompt)
                return super().run(prompt, *a, **k)

        quoted = '"\\355\\225\\234.env"'      # how git prints a non-ASCII path; no part header names it
        review_diff(self.DIFF, size(self.DIFF) // 3, ["a"], {"a": Capture("a")}, "DELIM", "REVIEW_SUMMARY_k",
                    self.tmp.name, None, None, sensitive_paths=[quoted], max_parallel=1)
        self.assertGreater(len(prompts), 1)
        self.assertTrue(all("SECURITY SENSITIVE FILES ALERT" in p for p in prompts))

    def test_failed_part_logs_parts_not_started(self):
        import contextlib, io
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertIsNone(self.run_review({"a": FakeAdapter("a", fail_on={1})}, size(self.DIFF) // 3))
        self.assertIn("Part 2/", out.getvalue())
        self.assertIn("not started: another part failed on every engine", out.getvalue())

    def test_part_stopped_by_another_is_not_blamed(self):
        import contextlib, io
        both_running = threading.Barrier(2, timeout=5)

        class Parts(FakeAdapter):
            def run(self, prompt, *a, **k):
                n = int(re.search(r"You see only part (\d+) of", prompt).group(1))
                both_running.wait()
                if n == 1:
                    return "quota exceeded", 1            # part 1 fails on the only engine
                time.sleep(0.3)                           # part 2 is mid-run while part 1's worker marks the failure
                return "### Summary\nno summary line", 0  # would be retried, but the stop wins

        class Open:                                       # admit both parts at once
            def __init__(self, *a):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        out = io.StringIO()
        with contextlib.redirect_stdout(out), patch.object(runner, "plan_workers", return_value=2), \
             patch.object(runner, "Admission", Open):
            result = review_diff(self.DIFF, size(self.DIFF) // 2 + 1, ["a"], {"a": Parts("a")}, "D",
                                 "REVIEW_SUMMARY_k", self.tmp.name, None, None, max_parallel=2)
        log = out.getvalue()
        self.assertIsNone(result)
        self.assertIn("Every engine failed on part 1/2", log)
        self.assertNotIn("Every engine failed on part 2/2", log)
        self.assertIn("Part 2/2 ended early: another part failed on every engine.", log)

    def test_any_failed_part_fails_the_review(self):
        a = FakeAdapter("a", fail_on={2})
        self.assertIsNone(self.run_review({"a": a}, size(self.DIFF) // 3))

    def test_engine_models_override_shared_model_per_engine(self):
        seen = {}

        class Record(FakeAdapter):
            def run(self, prompt, work_dir, model=None, effort=None, timeout_sec=300):
                seen[self.name] = model
                if self.name == "kiro":
                    return "quota exceeded", 1
                return super().run(prompt, work_dir, model, effort, timeout_sec)

        adapters = {"kiro": Record("kiro"), "claude": Record("claude")}
        review_diff(self.DIFF, size(self.DIFF), ["kiro", "claude"], adapters, "D", "REVIEW_SUMMARY_k",
                    self.tmp.name, "shared-model", None, engine_models={"claude": "sonnet"})
        self.assertEqual(seen, {"kiro": "shared-model", "claude": "sonnet"})

    def test_prompt_cap_skips_engine(self):
        small, big = FakeAdapter("small", max_prompt_bytes=100), FakeAdapter("big")
        result = self.run_review({"small": small, "big": big}, size(self.DIFF))
        self.assertEqual((small.calls, result.engines), ([], ["big"]))


class TestRunWithFallback(unittest.TestCase):
    KEY = "REVIEW_SUMMARY_secret"
    PROMPT = f"review this; end with {KEY}={{...}}"
    GOOD = f'### Summary\nok\n\n### Findings\nNo findings.\n{KEY}={{"critical":0,"major":0,"minor":0,"nit":0}}\n'
    NO_SUMMARY = "### Summary\nok\n\n### Findings\nNo findings.\n"

    class Scripted(EngineAdapter):
        def __init__(self, name, outputs):
            self.name, self.outputs, self.calls = name, list(outputs), 0

        def detect(self):
            return True

        def run(self, prompt, work_dir, model=None, effort=None, timeout_sec=300):
            self.calls += 1
            return self.outputs.pop(0)

    def setUp(self):
        env = patch.dict("os.environ", {"GITHUB_ACTIONS": "true"})
        env.start()
        self.addCleanup(env.stop)

    def run_engines(self, *adapters, stop=None):
        import contextlib, io
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            got = runner.run_with_fallback(self.PROMPT, [a.name for a in adapters], {a.name: a for a in adapters},
                                           self.KEY, ".", None, None, stop=stop)
        return got, out.getvalue()

    def test_only_one_retry_per_call(self):
        kiro = self.Scripted("kiro", [(self.NO_SUMMARY, 0), (self.NO_SUMMARY, 0)])
        codex = self.Scripted("codex", [(self.NO_SUMMARY, 0)])
        claude = self.Scripted("claude", [(self.GOOD, 0)])
        got, _ = self.run_engines(kiro, codex, claude)
        self.assertEqual((got[0], kiro.calls, codex.calls, claude.calls), ("claude", 2, 1, 1))

    def test_stop_event_ends_before_retry_and_next_engine(self):
        stop = threading.Event()

        class SetsStop(self.Scripted):
            def run(self, *a, **k):
                stop.set()                        # another part fails meanwhile
                return super().run(*a, **k)

        kiro, codex = SetsStop("kiro", [(self.NO_SUMMARY, 0)]), self.Scripted("codex", [(self.GOOD, 0)])
        got, log = self.run_engines(kiro, codex, stop=stop)
        self.assertEqual((got, kiro.calls, codex.calls), (None, 1, 0))
        self.assertIn("Stopped before engine 'codex': another part failed on every engine.", log)

    def test_slow_run_is_not_retried(self):
        kiro = self.Scripted("kiro", [(self.NO_SUMMARY, 0)])
        codex = self.Scripted("codex", [(self.GOOD, 0)])
        with patch.object(runner, "RETRY_MAX_RUN_SEC", -1):
            got, log = self.run_engines(kiro, codex)
        self.assertEqual((got[0], kiro.calls), ("codex", 1))
        self.assertNotIn("Retrying", log)

    def test_no_retry_announced_once_stopped(self):
        stop = threading.Event()

        class SetsStop(self.Scripted):
            def run(self, *a, **k):
                stop.set()
                return super().run(*a, **k)

        _, log = self.run_engines(SetsStop("kiro", [(self.NO_SUMMARY, 0)]), stop=stop)
        self.assertNotIn("Retrying", log)

    def test_error_class_comes_from_the_end_of_the_output(self):
        echoed = "PROMPT: look for auth bypass and login flaws\n" + "x" * runner.CLASSIFY_TAIL_CHARS
        _, log = self.run_engines(self.Scripted("codex", [(echoed + "\nError: connection reset", 1)]))
        self.assertIn("(exit code 1, execution_failed;", log)

    def test_key_split_by_line_and_zero_width_separators_stays_masked(self):
        for sep in ("\x1e", " ", "​", "\x0b", "\r"):
            _, log = self.run_engines(self.Scripted("kiro", [(f"leak {sep.join(self.KEY)}\n", 1)]))
            self.assertIn("leak REVIEW_SUMMARY_<key>", log, repr(sep))
            self.assertNotIn(self.KEY[:-1], log.replace("\n", "").replace(sep, ""), repr(sep))

    def test_local_run_prints_plain_tail(self):
        with patch.dict("os.environ", {"GITHUB_ACTIONS": ""}):
            _, log = self.run_engines(self.Scripted("kiro", [("Error: not logged in", 1)]))
        self.assertIn("--- Engine 'kiro' output (last 1 of 1 lines) ---\nError: not logged in\n--- end ---", log)
        self.assertNotIn("::group::", log)
        self.assertNotIn("::stop-commands::", log)

    def test_missing_summary_retries_same_engine_once(self):
        kiro = self.Scripted("kiro", [(self.NO_SUMMARY, 0), (self.GOOD, 0)])
        codex = self.Scripted("codex", [(self.GOOD, 0)])
        got, log = self.run_engines(kiro, codex)
        self.assertEqual((got[0], kiro.calls, codex.calls), ("kiro", 2, 0))
        self.assertIn("Engine 'kiro' failed (exit code 0; Review output did not contain", log)
        self.assertIn("Retrying the same engine once", log)
        self.assertIn("Engine 'kiro' completed review (retry) successfully.", log)

    def test_second_format_failure_falls_back(self):
        kiro = self.Scripted("kiro", [(self.NO_SUMMARY, 0), (self.NO_SUMMARY, 0)])
        codex = self.Scripted("codex", [(self.GOOD, 0)])
        got, log = self.run_engines(kiro, codex)
        self.assertEqual((got[0], kiro.calls, codex.calls), ("codex", 2, 1))
        self.assertIn("Engine 'kiro' failed (retry) (exit code 0;", log)

    def test_nonzero_exit_is_not_retried_and_reports_exit_code(self):
        kiro = self.Scripted("kiro", [("Error: rate limit exceeded", 1)])
        codex = self.Scripted("codex", [(self.GOOD, 0)])
        got, log = self.run_engines(kiro, codex)
        self.assertEqual((got[0], kiro.calls), ("codex", 1))
        self.assertIn("(exit code 1, rate_limited; Review output did not contain", log)
        self.assertNotIn("Retrying", log)

    def test_failed_output_tail_is_inert_and_masks_the_key(self):
        evil = "\n".join(f"line {i}" for i in range(30)) + f"\n::error::injected\n\x1b[31m{self.KEY}=oops\x1b[0m\n\n"
        kiro = self.Scripted("kiro", [(evil, 1)])
        got, log = self.run_engines(kiro)
        self.assertIsNone(got)
        self.assertIn("::group::Engine 'kiro' output (last 20 of 32 lines)", log)
        token = re.search(r"^::stop-commands::(\w+)$", log, re.M).group(1)
        lines = log.splitlines()
        start, end = lines.index(f"::stop-commands::{token}"), lines.index(f"::{token}::")
        self.assertLess(start, lines.index("::error::injected"))          # printed only while commands are off
        self.assertLess(lines.index("::error::injected"), end)
        self.assertEqual(lines[end + 1], "::endgroup::")
        self.assertNotIn("line 11\n", log)                                 # only the tail
        self.assertNotIn(self.KEY, log)
        self.assertIn("REVIEW_SUMMARY_<key>=oops", log)
        self.assertNotIn("\x1b", log)

    def test_key_split_by_control_characters_stays_masked(self):
        spliced = "\x01".join(self.KEY)
        _, log = self.run_engines(self.Scripted("kiro", [(f"leak {spliced}\n", 1)]))
        self.assertNotIn(self.KEY, log)
        self.assertIn("leak REVIEW_SUMMARY_<key>", log)

    def test_tail_block_is_one_write(self):
        writes = []

        class Recorder:
            def write(self, s):
                writes.append(s)

            def flush(self):
                pass

        with patch.object(runner.sys, "stdout", Recorder()):
            runner.print_output_tail("kiro", "a\n::error::x\nb", self.KEY)
        self.assertEqual(len(writes), 1)           # nothing another thread prints can land inside the window
        block = writes[0].splitlines()
        self.assertTrue(block[0].startswith("::group::") and block[1].startswith("::stop-commands::"))
        self.assertEqual(block[-2:], [f"::{block[1].split('::')[2]}::", "::endgroup::"])

    def test_kiro_gets_its_own_model(self):
        seen = {}

        class Record(self.Scripted):
            def run(self, prompt, work_dir, model=None, effort=None, timeout_sec=300):
                seen[self.name] = model
                return super().run(prompt, work_dir, model, effort, timeout_sec)

        kiro, codex = Record("kiro", [("quota exceeded", 1)]), Record("codex", [(self.GOOD, 0)])
        import contextlib, io
        with contextlib.redirect_stdout(io.StringIO()):
            runner.run_with_fallback(self.PROMPT, ["kiro", "codex"], {"kiro": kiro, "codex": codex}, self.KEY, ".",
                                     "shared", None, engine_models={"kiro": "claude-sonnet-4.6"})
        self.assertEqual(seen, {"kiro": "claude-sonnet-4.6", "codex": "shared"})


class TestPlanWorkers(unittest.TestCase):
    def plan(self, parts, cpus, mem, max_parallel=0):
        with patch.object(runner, "available_cpus", return_value=cpus), \
             patch.object(runner, "available_memory_bytes", return_value=mem):
            return plan_workers(parts, max_parallel)

    def test_bounded_by_parts_cpus_memory_and_cap(self):
        gib = 2**30
        self.assertEqual(self.plan(3, 16, 64 * gib), 3)            # no more workers than parts
        self.assertEqual(self.plan(10, 16, 64 * gib), 4)           # default cap (rate limits)
        self.assertEqual(self.plan(10, 16, 64 * gib, 8), 8)        # explicit cap
        self.assertEqual(self.plan(10, 2, 64 * gib, 8), 2)         # CPUs
        self.assertEqual(self.plan(10, 16, int(1.5 * gib), 8), 3)  # memory / 512 MiB
        self.assertEqual(self.plan(10, 16, 100, 8), 1)             # always at least one
        self.assertEqual(self.plan(10, 16, None, 8), 8)            # memory unknown

    def run_admitted(self, mem, busy):
        a = FakeAdapter("a", delay=0.1)
        diff = "".join(file_diff(f"f{i}.py", lines=20) for i in range(6))
        with patch.object(runner, "plan_workers", return_value=3), \
             patch.object(runner, "available_memory_bytes", return_value=mem), \
             patch.object(runner, "cpu_busy", return_value=busy), \
             patch.object(runner, "ADMIT_POLL_SEC", 0.01), \
             tempfile.TemporaryDirectory() as tmp:
            result = review_diff(diff, size(diff) // 3, ["a"], {"a": a}, "D", "REVIEW_SUMMARY_k", tmp, None, None)
        return a, result

    def test_admission_waits_when_memory_runs_low(self):
        a, result = self.run_admitted(mem=100 * 2**20, busy=False)   # below one worker's 512 MiB
        self.assertIsNotNone(result)                                   # first part always starts: no stall
        self.assertEqual(a.peak, 1)

    def test_admission_waits_when_cpus_saturated(self):
        a, result = self.run_admitted(mem=None, busy=True)
        self.assertIsNotNone(result)
        self.assertEqual(a.peak, 1)

    def test_admission_lets_parts_overlap_with_room(self):
        a, _ = self.run_admitted(mem=8 * 2**30, busy=False)
        self.assertGreater(a.peak, 1)

    def test_cgroup_of_this_process_and_ancestors(self):
        files = {"/proc/self/cgroup": "0::/system.slice/runner.service",
                 "/proc/meminfo": "MemAvailable:    8388608 kB",
                 "/sys/fs/cgroup/system.slice/runner.service/memory.max": str(2 * 2**30),
                 "/sys/fs/cgroup/system.slice/runner.service/memory.current": str(2**30),
                 "/sys/fs/cgroup/system.slice/runner.service/cpu.max": "max 100000",
                 "/sys/fs/cgroup/system.slice/cpu.max": "300000 100000"}
        with patch.object(runner, "_read", side_effect=files.get), \
             patch("os.sched_getaffinity", return_value=set(range(16)), create=True):
            self.assertEqual(runner.available_memory_bytes(), 2**30)   # service MemoryMax, not host RAM
            self.assertEqual(runner.available_cpus(), 3)              # parent slice CPUQuota=300%

    def test_cgroup_limits(self):
        files = {"/proc/meminfo": "MemTotal: 1 kB\nMemAvailable:    8388608 kB",
                 "/sys/fs/cgroup/memory.max": str(3 * 2**30), "/sys/fs/cgroup/memory.current": str(2**30),
                 "/sys/fs/cgroup/cpu.max": "200000 100000"}
        with patch.object(runner, "_read", side_effect=files.get), \
             patch("os.sched_getaffinity", return_value=set(range(16)), create=True):
            self.assertEqual(runner.available_memory_bytes(), 2 * 2**30)
            self.assertEqual(runner.available_cpus(), 2)

    def test_no_proc_or_cgroup_falls_back_to_cpu_count(self):
        # Windows (and macOS): no /proc, no cgroup files, no os.sched_getaffinity, no os.getloadavg.
        # The intended result there is a working fallback, not an error.
        with patch.object(runner, "_read", return_value=None), \
             patch("os.sched_getaffinity", side_effect=AttributeError, create=True), \
             patch("os.getloadavg", side_effect=AttributeError, create=True), \
             patch("os.cpu_count", return_value=6):
            self.assertEqual(runner.available_cpus(), 6)
            self.assertIsNone(runner.available_memory_bytes())    # memory unknown: not a limit
            self.assertFalse(runner.cpu_busy(6))
            self.assertEqual(runner.plan_workers(10), 4)           # default cap; memory does not lower it
            self.assertEqual(runner.plan_workers(10, max_parallel=8), 6)


if __name__ == "__main__":
    unittest.main()
