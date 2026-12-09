"""Platform-independent checks for text encoding (a Korean Windows PC decodes with cp949 by default)."""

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
                if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and node.func.attr in ("run", "Popen", "check_output")
                        and isinstance(node.func.value, ast.Name) and node.func.value.id == "subprocess"):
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


if __name__ == "__main__":
    unittest.main()
