"""Base adapter interface for LLM CLI engines."""

from abc import ABC, abstractmethod
import os
import re
import subprocess

# Windows only: subprocess.run kills just the direct child at a timeout and then waits, with no limit, for
# every grandchild still holding the output pipes (an npm .cmd shim is cmd.exe -> node -> the CLI), so the
# timeout never ends the run. There the whole tree is killed. Linux/macOS keep subprocess.run as is.
WINDOWS = os.name == "nt"


def windows_exe(cmd: list[str]) -> list[str]:
    """`cmd` with argv[0] resolved to a .cmd/.bat shim on PATH when Windows has no .exe of that name.

    CreateProcess finds only `<name>.exe` by bare name, so an npm-installed CLI (codex.cmd) was never run.
    An .exe anywhere on PATH keeps the bare name, so the binary that ran before still runs; only absolute
    PATH entries other than the current directory are searched, so a shim checked into the reviewed
    workspace is never picked up.
    """
    if not (WINDOWS and cmd) or os.path.dirname(cmd[0]) or os.path.splitext(cmd[0])[1]:
        return cmd
    cwd = os.path.normcase(os.path.realpath(os.getcwd()))
    dirs = [d for d in os.environ.get("PATH", "").split(os.pathsep)
            if d and os.path.isabs(d) and os.path.normcase(os.path.realpath(d)) != cwd]
    if any(os.path.isfile(os.path.join(d, cmd[0] + ".exe")) for d in dirs):
        return cmd
    exts = [e for e in os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(";") if e and e.lower() != ".exe"]
    for d in dirs:
        for ext in exts:
            path = os.path.join(d, cmd[0] + ext)
            if os.path.isfile(path):
                return [path, *cmd[1:]]
    return cmd


# cmd.exe reads these even inside quotes (%, !) or splits the line on them; a batch shim gets argv through it
CMD_METACHARS = set('&|<>^%!"\r\n')


def is_batch(path: str) -> bool:
    return path.lower().endswith((".cmd", ".bat"))


def _kill_tree(proc: subprocess.Popen) -> None:
    try:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
    except (OSError, subprocess.SubprocessError):
        pass                                        # no taskkill: at least the direct child goes below
    proc.kill()


def run_cli(cmd: list[str], *, timeout: float | None = None, input: str | None = None,
            **kwargs) -> subprocess.CompletedProcess:
    """subprocess.run for a CLI engine; on Windows argv[0] goes through PATHEXT and a timeout kills the tree.

    Linux/macOS: exactly subprocess.run. Windows: an argument a batch shim would hand to cmd.exe with a
    metacharacter in it raises ValueError (the adapters report it as a failed run and the next engine goes).
    """
    cmd = windows_exe(cmd)
    if WINDOWS and is_batch(cmd[0]):
        bad = [a for a in cmd[1:] if CMD_METACHARS & set(a)]
        if bad:
            raise ValueError(f"{os.path.basename(cmd[0])} runs through cmd.exe, which would misread "
                             f"argument {bad[0][:60]!r}; set TEMP/TMP to a plain path or install the .exe")
    if not WINDOWS or timeout is None:
        return subprocess.run(cmd, timeout=timeout, input=input, **kwargs)
    if kwargs.pop("capture_output", False):
        kwargs["stdout"] = kwargs["stderr"] = subprocess.PIPE
    if input is not None:
        kwargs["stdin"] = subprocess.PIPE
    proc = subprocess.Popen(cmd, **kwargs)
    try:
        out, err = proc.communicate(input=input, timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        try:
            proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            # A survivor still holds the pipes: drop its output. The pipes are not closed here: close() waits
            # for the (daemon) reader thread blocked on them, which is the hang this function avoids.
            pass
        raise
    except BaseException:
        _kill_tree(proc)                            # Ctrl+C and the like: subprocess.run kills the child too
        raise
    return subprocess.CompletedProcess(proc.args, proc.returncode, out, err)


def cli_output(stdout: str | None, stderr: str | None, returncode: int) -> str:
    """Text a CLI run returns for parsing: stdout, or stderr when stdout is empty.

    On a non-zero exit stderr is added after stdout, so the error (auth, quota, bad flag) reaches the log
    even when the CLI also wrote something to stdout. A successful run keeps stdout alone: the summary
    line must be the last line, and stderr carries only CLI noise then.
    """
    stdout, stderr = stdout or "", stderr or ""
    if returncode != 0 and stdout.strip() and stderr.strip():
        return f"{stdout.rstrip()}\n{stderr}"
    if returncode == 0:
        return stdout if stdout else stderr          # as before: a success's stderr may echo the prompt
    return stdout if stdout.strip() else stderr or stdout


class EngineAdapter(ABC):
    """Abstract base class for all CLI review engines."""

    name: str
    # Largest prompt (UTF-8 bytes) the CLI can take, or None. A CLI that only accepts the prompt as one argv
    # string is capped by Linux MAX_ARG_STRLEN (128 KiB); a bigger prompt fails with E2BIG before it starts.
    max_prompt_bytes: int | None = None

    @abstractmethod
    def detect(self) -> bool:
        """Check if the CLI executable is available and authenticated."""
        pass

    @abstractmethod
    def run(
        self,
        prompt: str,
        work_dir: str,
        model: str | None = None,
        effort: str | None = None,
        timeout_sec: int = 300,
    ) -> tuple[str, int]:
        """Execute the CLI engine with the provided prompt.

        Returns:
            tuple[output_text, returncode]
        """
        pass

    def classify_error(self, output: str, returncode: int) -> str:
        """Heuristically classify the failure reason."""
        lowered = output.lower()
        if any(term in lowered for term in ["quota", "insufficient_quota", "credit limit", "billing"]):
            return "quota_exceeded"
        if any(term in lowered for term in ["rate limit", "too many requests", "429", "throttl"]):
            return "rate_limited"
        if any(term in lowered for term in ["auth", "unauthorized", "login", "expired", "token invalid"]):
            return "auth_failed"
        return "execution_failed"
