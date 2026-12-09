"""Checks for text encoding (a Korean Windows PC decodes with cp949 by default) and Windows processes."""

import ast
import io
import pathlib
import sys
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parent.parent


class TestSubprocessEncoding(unittest.TestCase):
    def test_every_text_mode_subprocess_call_names_utf8(self):
        # git, gh and the AI CLIs speak UTF-8; text=True alone uses the locale codec (cp949 on Korean Windows):
        # a Korean diff decoded to None, and the review prompt (it always carries ✅/❌/➖) failed to encode,
        # so the CLI waited on stdin until the timeout.
        missing = []
        for path in sorted([*ROOT.glob("review_harness/**/*.py"), *ROOT.glob("scripts/*.py")]):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                f = node.func
                is_subprocess = (isinstance(f, ast.Attribute) and f.attr in ("run", "Popen", "check_output")
                                 and isinstance(f.value, ast.Name) and f.value.id == "subprocess")
                is_run_cli = isinstance(f, ast.Name) and f.id == "run_cli"      # the adapters' wrapper
                if not (is_subprocess or is_run_cli):
                    continue
                kw = {k.arg: k.value for k in node.keywords if k.arg}
                text = kw.get("text") or kw.get("universal_newlines")
                if isinstance(text, ast.Constant) and text.value is True:
                    enc = kw.get("encoding")
                    if not (isinstance(enc, ast.Constant) and str(enc.value).lower().replace("-", "") == "utf8"):
                        missing.append(f"{path.relative_to(ROOT)}:{node.lineno}")
        self.assertEqual(missing, [])

    def test_utf8_stdio_writes_utf8_on_a_cp949_stream(self):
        from review_harness.utils import utf8_stdio   # imported here: the other test runs without it

        raw = io.BytesIO()
        stream = io.TextIOWrapper(raw, encoding="cp949", errors="strict")
        with patch.object(sys, "stdout", stream), patch.object(sys, "stderr", io.StringIO()):
            utf8_stdio()
            print("🔍 리뷰 ✅")                  # raised UnicodeEncodeError on cp949 before
            sys.stdout.flush()
        self.assertEqual(raw.getvalue().decode("utf-8").strip(), "🔍 리뷰 ✅")


class TestWindowsProcesses(unittest.TestCase):
    def test_argv0_goes_to_a_shim_only_when_no_exe_exists(self):
        import os
        import tempfile
        from review_harness.adapters import base
        with tempfile.TemporaryDirectory() as npm, tempfile.TemporaryDirectory() as native, \
             tempfile.TemporaryDirectory() as workspace:
            workspace = os.path.realpath(workspace)          # macOS: /var -> /private/var, as getcwd reports
            os.mkdir(os.path.join(workspace, "sub"))
            for path in (os.path.join(npm, "tool.cmd"), os.path.join(native, "tool.exe"),
                         os.path.join(workspace, "evil.cmd"), os.path.join(workspace, "sub", "evil.cmd")):
                open(path, "w").close()
            env = {"PATHEXT": ".com;.exe;.bat;.cmd"}       # lower case: file names match on Linux too
            old_cwd = os.getcwd()
            os.chdir(workspace)
            try:
                with patch.object(base, "WINDOWS", True):
                    with patch.dict(os.environ, {**env, "PATH": os.pathsep.join([npm, native])}):
                        # an .exe on PATH: the bare name stays, so CreateProcess runs the binary it ran before
                        self.assertEqual(base.windows_exe(["tool", "x"]), ["tool", "x"])
                    with patch.dict(os.environ, {**env, "PATH": npm}):
                        self.assertEqual(base.windows_exe(["tool", "x"]), [os.path.join(npm, "tool.cmd"), "x"])
                    with patch.dict(os.environ, {**env, "PATH": os.pathsep.join([".", "", "sub", workspace])}):
                        # a shim in the reviewed workspace (cwd, relative or absolute) is never run
                        self.assertEqual(base.windows_exe(["evil"]), ["evil"])
                with patch.object(base, "WINDOWS", False), patch.dict(os.environ, {**env, "PATH": npm}):
                    self.assertEqual(base.windows_exe(["tool", "x"]), ["tool", "x"])
            finally:
                os.chdir(old_cwd)                     # before the temp dirs go: Windows can't remove the cwd

    def test_agy_refuses_a_batch_shim_on_windows(self):
        from review_harness.adapters import base
        from review_harness.adapters.agy import AgyAdapter
        from unittest.mock import MagicMock
        ok = MagicMock(returncode=0)
        with patch.object(base, "WINDOWS", True), patch("shutil.which", return_value="C:/npm/agy.cmd"), \
             patch.object(base, "windows_exe", return_value=["C:/npm/agy.cmd"]), \
             patch("review_harness.adapters.agy.run_cli", return_value=ok) as run, \
             patch("sys.stdout", io.StringIO()) as out:
            self.assertFalse(AgyAdapter().detect())        # cmd.exe would cut the prompt at its first newline
            run.assert_not_called()
            self.assertIn("batch shim", out.getvalue())
        # shutil.which may pick an earlier agy.cmd, but an agy.exe on PATH is what runs (bare name kept)
        with patch.object(base, "WINDOWS", True), patch("shutil.which", return_value="C:/npm/agy.cmd"), \
             patch.object(base, "windows_exe", return_value=["agy"]), \
             patch("review_harness.adapters.agy.run_cli", return_value=ok):
            self.assertTrue(AgyAdapter().detect())

    def test_agy_refuses_a_windows_command_line_over_the_limit(self):
        from review_harness.adapters import base
        from review_harness.adapters.agy import AgyAdapter
        with patch.object(base, "WINDOWS", True), patch("review_harness.adapters.agy.run_cli") as run:
            out, rc = AgyAdapter().run('"' * 20_000, work_dir=".")     # every quote is escaped: 40K chars
            self.assertEqual(rc, 1)
            self.assertIn("too long for the Windows command line", out)
            run.assert_not_called()

    @unittest.skipUnless(sys.platform.startswith("linux"), "MAX_ARG_STRLEN is a Linux limit")
    def test_agy_prompt_limit_fits_one_linux_argv_string(self):
        import subprocess
        from review_harness.adapters.agy import AgyAdapter
        self.assertGreaterEqual(AgyAdapter.max_prompt_bytes, 128_000)   # room for the closing reminder
        self.assertEqual(subprocess.run(["true", "x" * AgyAdapter.max_prompt_bytes]).returncode, 0)

    @unittest.skipUnless(sys.platform == "win32", "taskkill and the grandchild pipe hang are Windows-only")
    def test_timeout_kills_the_whole_tree_on_windows(self):
        import subprocess
        import time
        from review_harness.adapters import base
        import os
        import tempfile
        # A child that starts a grandchild holding the same pipes, as an npm .cmd shim does
        pid_file = os.path.join(tempfile.mkdtemp(), "grandchild.pid")
        child = ("import subprocess, sys, time; "
                 "g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
                 f"open({pid_file!r}, 'w').write(str(g.pid)); time.sleep(60)")
        started = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            base.run_cli([sys.executable, "-c", child], timeout=3, capture_output=True,
                         text=True, encoding="utf-8", errors="replace")
        self.assertLess(time.monotonic() - started, 20)    # subprocess.run alone waited the grandchild's 60 s
        with open(pid_file, encoding="utf-8") as f:
            pid = f.read().strip()
        listing = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True,
                                 text=True, encoding="utf-8", errors="replace").stdout
        self.assertNotIn(pid, listing)                      # the grandchild itself is gone (taskkill /T)

    @unittest.skipUnless(sys.platform == "win32", "taskkill and the grandchild pipe hang are Windows-only")
    def test_timeout_stays_bounded_when_taskkill_fails(self):
        import subprocess
        import time
        from review_harness.adapters import base
        child = ("import subprocess, sys, time; "
                 "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); time.sleep(60)")
        started = time.monotonic()
        with patch("subprocess.run", side_effect=OSError("no taskkill")), \
             self.assertRaises(subprocess.TimeoutExpired):
            base.run_cli([sys.executable, "-c", child], timeout=2, capture_output=True,
                         text=True, encoding="utf-8", errors="replace")
        self.assertLess(time.monotonic() - started, 20)    # the grandchild survives, but the run does not wait


    def test_batch_shim_refuses_arguments_cmd_exe_would_misread(self):
        from review_harness.adapters import base
        with patch.object(base, "WINDOWS", True), \
             patch.object(base, "windows_exe", side_effect=lambda cmd: ["C:/npm/codex.cmd", *cmd[1:]]), \
             patch("subprocess.run") as run:
            for arg in ("C:/Users/a&b/Temp", "50%done", "x|y", "a\nb"):
                with self.assertRaises(ValueError):
                    base.run_cli(["codex", "-C", arg])
            run.assert_not_called()
            base.run_cli(["codex", "-C", "C:/Users/ab/Temp", "-m", "gpt-5"])
            run.assert_called_once()
        with patch.object(base, "WINDOWS", False), patch("subprocess.run") as run:
            base.run_cli(["codex", "-C", "/tmp/a&b"])                    # no cmd.exe off Windows
            run.assert_called_once()

    @unittest.skipUnless(sys.platform == "win32", "taskkill is Windows-only")
    def test_ctrl_c_kills_the_tree_on_windows(self):
        import subprocess
        from review_harness.adapters import base
        with patch.object(subprocess.Popen, "communicate", side_effect=KeyboardInterrupt), \
             patch.object(base, "_kill_tree") as kill, self.assertRaises(KeyboardInterrupt):
            base.run_cli([sys.executable, "-c", "import time; time.sleep(30)"], timeout=10,
                         capture_output=True, text=True, encoding="utf-8", errors="replace")
        kill.assert_called_once()
        kill.call_args[0][0].kill()                        # the mock did not kill it; do it here


if __name__ == "__main__":
    unittest.main()
