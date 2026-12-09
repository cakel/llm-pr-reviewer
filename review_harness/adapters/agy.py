"""Antigravity (agy) CLI adapter."""

import os
import shutil
import subprocess
from . import base
from .base import EngineAdapter, cli_output, run_cli


class AgyAdapter(EngineAdapter):
    name = "agy"
    # agy reads the prompt only from argv (stdin is ignored). Linux caps one argv string at 128 KiB
    # (MAX_ARG_STRLEN: 131,071 bytes run, 131,072 fail with E2BIG); the rest is margin. Windows caps the whole
    # command line at 32,767 UTF-16 units, and a UTF-8 byte count is never below that unit count.
    max_prompt_bytes = 30_000 if os.name == "nt" else 128_000
    WINDOWS_CMDLINE_MAX = 32_000

    def detect(self) -> bool:
        exe = shutil.which("agy")
        if not exe:
            return False
        if base.WINDOWS:
            exe = base.windows_exe(["agy"])[0]        # what will run: an agy.exe anywhere on PATH wins
        if base.WINDOWS and base.is_batch(exe):
            # cmd.exe ends the command line at the first newline: agy would get only the prompt's first line
            print(f"::warning::agy at {exe} is a batch shim; the multi-line prompt cannot pass through cmd.exe.")
            return False
        try:
            res = run_cli(
                ["agy", "--version"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
            )
            return res.returncode == 0
        except Exception:
            return False

    def run(
        self,
        prompt: str,
        work_dir: str,
        model: str | None = None,
        effort: str | None = None,
        timeout_sec: int = 300,
    ) -> tuple[str, int]:
        cmd = [
            "agy",
            "-p", prompt,
            "--output-format", "text",
            "--disable-slash-commands",
        ]
        if model:
            cmd.extend(["--model", model])
        if effort:
            cmd.extend(["--effort", effort])

        if base.WINDOWS and len(subprocess.list2cmdline(cmd)) > self.WINDOWS_CMDLINE_MAX:
            return "Agy prompt too long for the Windows command line (quotes in the diff are escaped)", 1
        try:
            res = run_cli(
                cmd,
                cwd=work_dir,
                capture_output=True,
                text=True, encoding="utf-8", errors="replace",
                timeout=timeout_sec,
            )
            output = cli_output(res.stdout, res.stderr, res.returncode)
            return output, res.returncode
        except subprocess.TimeoutExpired:
            return "Agy execution timed out", 124
        except Exception as exc:
            return f"Agy execution failed: {exc}", 1
