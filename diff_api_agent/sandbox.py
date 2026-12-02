"""Isolated command execution: timeouts, git worktree isolation, optional Docker.

The agent runs shell commands autonomously (pytest, schemathesis, uvicorn...).
Everything goes through `CommandRunner` so a single place enforces timeouts,
captures output and can wrap the command in a Docker container.
"""
from __future__ import annotations

import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Sequence, Union

IS_WINDOWS = sys.platform.startswith("win")
Command = Union[str, Sequence[str]]


@dataclass
class CmdResult:
    cmd: str
    returncode: int
    stdout: str
    stderr: str
    duration_sec: float
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out

    def tail(self, limit: int = 6000) -> str:
        """Last `limit` chars of combined output. Used for LLM feedback only."""
        text = (self.stdout + "\n" + self.stderr).strip()
        if len(text) <= limit:
            return text
        return "...[earlier output omitted]...\n" + text[-limit:]


class CommandRunner:
    def __init__(self, cwd: Path, docker_image: Optional[str] = None, env: Optional[dict] = None):
        self.cwd = Path(cwd).resolve()
        self.docker_image = docker_image
        base_env = {
            k: v for k, v in os.environ.items()
            if not k.startswith("COV_CORE_") and k != "COVERAGE_FILE"
        }
        self.env = {**base_env, **(env or {})}
        # make `python`, `pytest`, `uvicorn`, `schemathesis` resolve to the agent's venv
        bindir = str(Path(sys.executable).parent)
        self.env["PATH"] = bindir + os.pathsep + self.env.get("PATH", "")
        # child processes write to pipes, never a TTY: force UTF-8 and plain output
        # (rich/schemathesis crash on Windows cp949 consoles otherwise)
        self.env.setdefault("PYTHONUTF8", "1")
        self.env.setdefault("PYTHONIOENCODING", "utf-8")
        self.env.setdefault("NO_COLOR", "1")
        self.env.setdefault("TERM", "dumb")
        self.env.setdefault("COLUMNS", "200")

    def _wrap(self, cmd: Command) -> Command:
        if not self.docker_image:
            return cmd
        inner = cmd if isinstance(cmd, str) else " ".join(shlex.quote(str(c)) for c in cmd)
        return [
            "docker", "run", "--rm", "--network", "host",
            "-v", f"{self.cwd}:/work", "-w", "/work",
            self.docker_image, "sh", "-c", inner,
        ]

    def run(self, cmd: Command, timeout: int = 300, cwd: Optional[Path] = None) -> CmdResult:
        wrapped = self._wrap(cmd)
        shell = isinstance(wrapped, str)
        printable = wrapped if shell else " ".join(map(str, wrapped))
        start = time.monotonic()
        try:
            proc = subprocess.run(
                wrapped, shell=shell, cwd=str(cwd or self.cwd), env=self.env,
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=timeout,
            )
            return CmdResult(printable, proc.returncode, proc.stdout, proc.stderr,
                             time.monotonic() - start)
        except subprocess.TimeoutExpired as exc:
            out = exc.stdout or ""
            err = exc.stderr or ""
            if isinstance(out, bytes):
                out = out.decode("utf-8", "replace")
            if isinstance(err, bytes):
                err = err.decode("utf-8", "replace")
            return CmdResult(printable, -1, out, err + f"\n[timeout after {timeout}s]",
                             time.monotonic() - start, timed_out=True)

    def spawn(self, cmd: Command, cwd: Optional[Path] = None,
              log_path: Optional[Path] = None) -> "BackgroundProcess":
        """Start a long-running process (e.g. the API server under test)."""
        wrapped = self._wrap(cmd)
        return BackgroundProcess(wrapped, Path(cwd or self.cwd), self.env, log_path)


class BackgroundProcess:
    def __init__(self, cmd: Command, cwd: Path, env: dict, log_path: Optional[Path]):
        self.cmd = cmd
        self.log_path = log_path
        self._log = open(log_path, "w", encoding="utf-8") if log_path else subprocess.DEVNULL
        kwargs: dict = dict(cwd=str(cwd), env=env, stdout=self._log, stderr=subprocess.STDOUT,
                            shell=isinstance(cmd, str))
        if IS_WINDOWS:
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
        self.proc = subprocess.Popen(cmd, **kwargs)

    def alive(self) -> bool:
        return self.proc.poll() is None

    def stop(self) -> None:
        if not self.alive():
            self._close()
            return
        try:
            if IS_WINDOWS:
                # kill the whole tree; servers often spawn worker children
                try:
                    subprocess.run(
                        ["taskkill", "/PID", str(self.proc.pid), "/T", "/F"],
                        capture_output=True,
                        timeout=5,
                    )
                except (subprocess.TimeoutExpired, OSError):
                    pass
                if self.alive():
                    self.proc.kill()
            else:
                try:
                    os.killpg(os.getpgid(self.proc.pid), signal.SIGTERM)
                except ProcessLookupError:
                    pass
                else:
                    try:
                        self.proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        try:
                            os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
                        except ProcessLookupError:
                            pass
        finally:
            try:
                self.proc.wait(timeout=10)
            except Exception:
                pass
            self._close()

    def _close(self) -> None:
        if self._log not in (None, subprocess.DEVNULL):
            try:
                self._log.close()
            except Exception:
                pass

    def read_log(self, limit: int = 6000) -> str:
        if not self.log_path or not Path(self.log_path).exists():
            return ""
        text = Path(self.log_path).read_text(encoding="utf-8", errors="replace")
        return text[-limit:]


class GitWorktree:
    """Context manager that checks the current HEAD out into a throwaway worktree.

    The agent writes test files and spec changes there, so a failing or runaway
    iteration never touches the developer's working copy. On success the git bot
    commits from the worktree and the orchestrator copies the approved files back.
    """

    def __init__(self, repo_root: Path, enabled: bool = True):
        self.repo_root = Path(repo_root).resolve()
        self.enabled = enabled
        self.path: Path = self.repo_root
        self._tmp: Optional[Path] = None

    def __enter__(self) -> "GitWorktree":
        if not self.enabled:
            return self
        self._tmp = Path(tempfile.mkdtemp(prefix="agent-wt-")).resolve()
        self.path = (self._tmp / "repo").resolve()
        subprocess.run(["git", "worktree", "add", "--detach", str(self.path), "HEAD"],
                       cwd=self.repo_root, check=True, capture_output=True)
        self.path = self.path.resolve()
        return self

    def __exit__(self, *exc) -> None:
        if not self.enabled or self._tmp is None:
            return
        subprocess.run(["git", "worktree", "remove", "--force", str(self.path)],
                       cwd=self.repo_root, capture_output=True)
        shutil.rmtree(self._tmp, ignore_errors=True)
