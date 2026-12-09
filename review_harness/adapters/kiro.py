"""Kiro CLI adapter."""

import json
import os
import shutil
import subprocess
import threading
from .base import EngineAdapter, cli_output


class KiroAdapter(EngineAdapter):
    name = "kiro"

    def __init__(self) -> None:
        self._models: set[str] | None = None    # model ids this account offers; None = not known
        self._models_checked = False
        self._warned: set[str] = set()
        self._models_lock = threading.Lock()     # parts run on several threads; list the models once

    def detect(self) -> bool:
        if not shutil.which("kiro-cli"):
            return False
        try:
            res = subprocess.run(
                ["kiro-cli", "whoami"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
            )
            if res.returncode != 0:
                return False
        except Exception:
            return False
        # List the models now, once, so the first review run's time (which decides a retry) leaves it out
        self.available_models()
        return True

    def available_models(self) -> set[str] | None:
        """Model ids `kiro-cli chat --list-models` offers this account, or None when the list can't be read."""
        with self._models_lock:
            if not self._models_checked:
                self._models_checked = True
                try:
                    res = subprocess.run(
                        ["kiro-cli", "chat", "--list-models", "--format", "json"],
                        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
                    )
                    if res.returncode == 0:
                        models = json.loads(res.stdout).get("models", [])
                        ids = {m.get("model_id") for m in models if isinstance(m, dict) and m.get("model_id")}
                        self._models = ids or None
                except Exception:
                    self._models = None
            return self._models

    def usable_model(self, model: str | None) -> str | None:
        """`model`, or None (kiro-cli's own default) when the account's model list does not offer it.

        The action pins a model id; an account, region or kiro-cli version without it would otherwise fail
        every kiro run ("The model '...' is not available") and always fall back. An unreadable list keeps `model`.
        """
        if not model or model == "auto":        # 'auto' is kiro-cli's own default, whether listed or not
            return model or None
        offered = self.available_models()
        if offered is not None and model not in offered:
            with self._models_lock:
                first = model not in self._warned
                self._warned.add(model)
            if first:
                print(f"::warning::kiro model '{model}' is not offered to this kiro-cli account "
                      f"({', '.join(sorted(offered))}); running with kiro-cli's default model instead.")
            return None
        return model

    def run(
        self,
        prompt: str,
        work_dir: str,
        model: str | None = None,
        effort: str | None = None,
        timeout_sec: int = 300,
    ) -> tuple[str, int]:
        env = os.environ.copy()
        env["KIRO_LOG_NO_COLOR"] = "1"
        cmd = [
            "kiro-cli", "chat", "--no-interactive",
            "--agent-engine", "v1",
            "--trust-tools=",
        ]
        model = self.usable_model(model)
        if model:
            cmd.extend(["--model", model])
        if effort:
            cmd.extend(["--effort", effort])

        try:
            res = subprocess.run(
                cmd,
                input=prompt,
                cwd=work_dir,
                env=env,
                capture_output=True,
                text=True, encoding="utf-8", errors="replace",
                timeout=timeout_sec,
            )
            output = cli_output(res.stdout, res.stderr, res.returncode)
            return output, res.returncode
        except subprocess.TimeoutExpired:
            return "Kiro execution timed out", 124
        except Exception as exc:
            return f"Kiro execution failed: {exc}", 1
