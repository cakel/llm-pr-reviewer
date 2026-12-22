"""Unit tests for engine adapters."""

import unittest
from unittest.mock import patch, MagicMock
from review_harness.adapters.claude import ClaudeAdapter
from review_harness.adapters.kiro import KiroAdapter
from review_harness.adapters.codex import CodexAdapter
from review_harness.adapters.agy import AgyAdapter
from review_harness.adapters.base import cli_output

_windows_off = patch("review_harness.adapters.base.WINDOWS", False)


def setUpModule():
    # These tests mock subprocess.run; the Windows path (PATHEXT lookup, tree kill via Popen) is tested in
    # test_platform.py, so it is switched off here on every OS
    _windows_off.start()


def tearDownModule():
    _windows_off.stop()


class TestAdapters(unittest.TestCase):
    def test_adapter_names(self):
        self.assertEqual(KiroAdapter().name, "kiro")
        self.assertEqual(CodexAdapter().name, "codex")
        self.assertEqual(AgyAdapter().name, "agy")
        self.assertEqual(ClaudeAdapter().name, "claude")

    def test_claude_detect_mocked(self):
        claude = ClaudeAdapter()
        # When claude binary is missing
        with patch("shutil.which", return_value=None):
            self.assertFalse(claude.detect())

        # When claude binary is present and --version succeeds
        mock_result = MagicMock()
        mock_result.returncode = 0
        with patch("shutil.which", return_value="/usr/bin/claude"):
            with patch("subprocess.run", return_value=mock_result):
                self.assertTrue(claude.detect())

    def run_detect(self, status_stdout, env=None, status_exc=None):
        import os
        version = MagicMock(returncode=0)
        status = MagicMock(returncode=0 if '"loggedIn": true' in status_stdout else 1, stdout=status_stdout)
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if cmd[:2] == ["claude", "--version"]:
                return version
            if status_exc:
                raise status_exc
            return status

        clean = {k: v for k, v in os.environ.items() if k not in ClaudeAdapter.NON_OAUTH_ENV}
        with patch("shutil.which", return_value="/usr/bin/claude"), \
             patch("subprocess.run", side_effect=fake_run), \
             patch.dict("os.environ", {**clean, **(env or {})}, clear=True):
            return ClaudeAdapter().detect(), calls

    def test_claude_detect_requires_login(self):
        ok, calls = self.run_detect('{"loggedIn": true, "authMethod": "claude.ai"}')
        self.assertTrue(ok)
        self.assertIn(["claude", "auth", "status", "--json"], calls)
        ok, _ = self.run_detect('{"loggedIn": false, "authMethod": "none"}')   # expired OAuth session
        self.assertFalse(ok)

    def test_claude_detect_trusts_api_key_and_old_cli(self):
        ok, calls = self.run_detect('{"loggedIn": false}', env={"ANTHROPIC_API_KEY": "k"})
        self.assertTrue(ok)
        self.assertNotIn(["claude", "auth", "status", "--json"], calls)  # status describes claude.ai login only
        ok, _ = self.run_detect("error: unknown command 'auth'")        # CLI without the subcommand
        self.assertTrue(ok)
        ok, _ = self.run_detect("", status_exc=OSError("boom"))
        self.assertTrue(ok)

    def test_claude_run_sends_prompt_on_stdin_with_model(self):
        res = MagicMock(returncode=0, stdout="out", stderr="")
        with patch("subprocess.run", return_value=res) as run:
            ClaudeAdapter().run("PROMPT" * 30000, "/tmp", model="sonnet", effort="medium")
        cmd, kwargs = run.call_args.args[0], run.call_args.kwargs
        self.assertEqual(kwargs["input"], "PROMPT" * 30000)          # not argv: E2BIG above 128 KiB
        self.assertNotIn("PROMPT" * 30000, cmd)
        self.assertEqual(cmd[cmd.index("--model") + 1], "sonnet")
        self.assertEqual(cmd[cmd.index("--output-format") + 1], "json")

    def run_claude(self, stdout, stderr="", returncode=0, model="sonnet"):
        import contextlib, io
        claude, log = ClaudeAdapter(), io.StringIO()
        res = MagicMock(returncode=returncode, stdout=stdout, stderr=stderr)
        with patch("subprocess.run", return_value=res), contextlib.redirect_stdout(log):
            out, rc = claude.run("P", "/tmp", model=model)
        return claude, out, rc, log.getvalue()

    def test_claude_json_result_and_resolved_model(self):
        import json
        body = json.dumps({"type": "result", "is_error": False, "result": "review\nKEY={}\n",
                           "modelUsage": {"claude-haiku-5-5": {"outputTokens": 12},
                                          "claude-sonnet-5-6": {"outputTokens": 900}}})
        claude, out, rc, log = self.run_claude(body)
        self.assertEqual((out, rc), ("review\nKEY={}\n", 0))         # the review text, not the JSON
        self.assertEqual(claude.resolved_models(), ["claude-sonnet-5-6", "claude-haiku-5-5"])  # most output first
        self.assertIn("ran on model claude-sonnet-5-6, claude-haiku-5-5 (requested: sonnet)", log)

    def test_claude_json_error_keeps_message_and_stderr(self):
        import json
        body = json.dumps({"type": "result", "is_error": True, "modelUsage": {},
                           "result": "Failed to authenticate: run `claude auth login`"})
        claude, out, rc, _ = self.run_claude(body, stderr="boom", returncode=1)
        self.assertEqual(rc, 1)
        self.assertEqual(out, "Failed to authenticate: run `claude auth login`\nboom")
        self.assertEqual(claude.classify_error(out, rc), "auth_failed")
        self.assertEqual(claude.resolved_models(), [])

    def test_claude_non_json_output_is_kept(self):
        for stdout in ("plain review\nKEY={}\n", "[1, 2]", '{"no_result": 1}', ""):
            claude, out, _, _ = self.run_claude(stdout, stderr="err" if not stdout else "")
            self.assertEqual(out, stdout or "err")
            self.assertEqual(claude.resolved_models(), [])

    def test_classify_error(self):
        claude = ClaudeAdapter()
        self.assertEqual(claude.classify_error("Rate limit exceeded 429", 1), "rate_limited")
        self.assertEqual(claude.classify_error("Insufficient quota for current plan", 1), "quota_exceeded")
        self.assertEqual(claude.classify_error("Unauthorized 401 token invalid", 1), "auth_failed")


    def test_cli_output_keeps_stderr_on_failure_only(self):
        self.assertEqual(cli_output("review\nKEY={}\n", "warning: noise\n", 0), "review\nKEY={}\n")
        self.assertEqual(cli_output("", "only stderr", 0), "only stderr")
        self.assertEqual(cli_output("partial\n", "Error: token expired\n", 1), "partial\nError: token expired\n")
        self.assertEqual(cli_output(None, "boom", 2), "boom")
        self.assertEqual(cli_output("out", "", 1), "out")
        self.assertEqual(cli_output("\n", "Error: not logged in", 1), "Error: not logged in")   # blank stdout
        self.assertEqual(cli_output("\n", "", 0), "\n")
        self.assertEqual(cli_output("\n", "echoed prompt KEY={}", 0), "\n")   # success: never parse stderr

    def kiro_with_models(self, listing):
        """KiroAdapter whose `--list-models` returns `listing` (rc, stdout); records the chat command."""
        kiro, chats = KiroAdapter(), []

        def fake_run(cmd, **kwargs):
            if "--list-models" in cmd:
                if isinstance(listing, Exception):
                    raise listing
                return MagicMock(returncode=listing[0], stdout=listing[1], stderr="")
            chats.append(cmd)
            return MagicMock(returncode=0, stdout="ok", stderr="")

        return kiro, chats, fake_run

    def test_kiro_drops_a_model_the_account_does_not_offer(self):
        import contextlib, io, json
        listing = (0, json.dumps({"models": [{"model_id": "auto"}, {"model_id": "claude-sonnet-4.5"}]}))
        kiro, chats, fake_run = self.kiro_with_models(listing)
        out = io.StringIO()
        with patch("subprocess.run", side_effect=fake_run) as run, contextlib.redirect_stdout(out):
            kiro.run("P", "/tmp", model="claude-sonnet-4.6")
            kiro.run("P", "/tmp", model="claude-sonnet-4.6")
            kiro.run("P", "/tmp", model="claude-sonnet-4.5")
        self.assertNotIn("--model", chats[0])
        self.assertNotIn("--model", chats[1])
        self.assertEqual(chats[2][chats[2].index("--model") + 1], "claude-sonnet-4.5")
        self.assertEqual(out.getvalue().count("::warning::kiro model 'claude-sonnet-4.6' is not offered"), 1)
        self.assertEqual(sum("--list-models" in c.args[0] for c in run.call_args_list), 1)   # listed once

    def test_kiro_auto_is_never_dropped(self):
        import json
        kiro, chats, fake_run = self.kiro_with_models((0, json.dumps({"models": [{"model_id": "claude-sonnet-4.6"}]})))
        with patch("subprocess.run", side_effect=fake_run):
            kiro.run("P", "/tmp", model="auto")
        self.assertEqual(chats[0][chats[0].index("--model") + 1], "auto")

    def test_kiro_detect_lists_the_models_up_front(self):
        kiro = KiroAdapter()
        res = MagicMock(returncode=0, stdout='{"models": [{"model_id": "auto"}]}', stderr="")
        with patch("shutil.which", return_value="/usr/bin/kiro-cli"), patch("subprocess.run", return_value=res):
            self.assertTrue(kiro.detect())
        self.assertEqual(kiro._models, {"auto"})

    def test_kiro_keeps_the_model_when_the_list_is_unreadable(self):
        for listing in ((1, ""), (0, "not json"), OSError("boom")):
            kiro, chats, fake_run = self.kiro_with_models(listing)
            with patch("subprocess.run", side_effect=fake_run):
                kiro.run("P", "/tmp", model="claude-sonnet-4.6")
            self.assertEqual(chats[0][chats[0].index("--model") + 1], "claude-sonnet-4.6", repr(listing))

    def test_codex_keeps_stderr_after_last_message_on_failure(self):
        import tempfile
        from pathlib import Path

        def fake_run(cmd, **kwargs):
            Path(cmd[cmd.index("-o") + 1]).write_text("partial", encoding="utf-8")
            return MagicMock(returncode=fail, stdout="", stderr="Error: 401 Unauthorized")

        for fail, expected in ((1, "partial\nError: 401 Unauthorized"), (0, "partial")):
            with tempfile.TemporaryDirectory() as tmp, patch("subprocess.run", side_effect=fake_run):
                out, _ = CodexAdapter().run("PROMPT", tmp)
            self.assertEqual(out, expected)

    def test_kiro_run_passes_model_and_keeps_stderr_on_failure(self):
        res = MagicMock(returncode=1, stdout="some text", stderr="Error: not logged in")
        with patch("subprocess.run", return_value=res) as run:
            out, code = KiroAdapter().run("PROMPT", "/tmp", model="claude-sonnet-4.6", effort="medium")
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[cmd.index("--model") + 1], "claude-sonnet-4.6")
        self.assertEqual((out, code), ("some text\nError: not logged in", 1))


if __name__ == "__main__":
    unittest.main()
