import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from diff_api_agent.sandbox import CmdResult, CommandRunner, GitWorktree
from tests.conftest import git_run


def test_cmd_result_tail_truncates_long_output():
    short = CmdResult("echo", 0, "hello", "world", 0.1)
    assert short.ok is True
    assert short.tail(100) == "hello\nworld"

    long = CmdResult("echo", 0, "a" * 50, "b" * 50, 0.1)
    tailed = long.tail(20)
    assert tailed.startswith("...[earlier output omitted]...\n")
    assert tailed.endswith("b" * 20)


def test_command_runner_run_success_failure_and_timeout(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("COV_CORE_SOURCE", "outer")
    monkeypatch.setenv("COVERAGE_FILE", "/tmp/outer.cov")

    runner = CommandRunner(tmp_path, env={"CUSTOM_AGENT_ENV": "yes"})
    assert "COV_CORE_SOURCE" not in runner.env
    assert "COVERAGE_FILE" not in runner.env
    assert runner.env["PYTHONUTF8"] == "1"
    assert runner.env["NO_COLOR"] == "1"

    ok_res = runner.run([
        sys.executable, "-c",
        "import os; print(os.environ.get('CUSTOM_AGENT_ENV')); print(os.environ.get('COV_CORE_SOURCE', 'NONE'))",
    ])
    assert ok_res.ok is True
    assert ok_res.returncode == 0
    assert "yes" in ok_res.stdout
    assert "NONE" in ok_res.stdout

    fail_res = runner.run([sys.executable, "-c", "import sys; sys.stderr.write('oops'); sys.exit(3)"])
    assert fail_res.ok is False
    assert fail_res.returncode == 3
    assert "oops" in fail_res.stderr

    to_res = runner.run([sys.executable, "-c", "import time; time.sleep(10)"], timeout=1)
    assert to_res.ok is False
    assert to_res.timed_out is True
    assert to_res.returncode == -1
    assert "[timeout after 1s]" in to_res.stderr


def test_command_runner_wrap_docker_str_and_list(tmp_path: Path):
    plain = CommandRunner(tmp_path)
    assert plain._wrap(["pytest", "-q"]) == ["pytest", "-q"]
    assert plain._wrap("pytest -q") == "pytest -q"

    docker = CommandRunner(tmp_path, docker_image="python:3.12-slim")
    wrapped_list = docker._wrap(["pytest", "-q", "tests/a b.py"])
    assert wrapped_list[:6] == ["docker", "run", "--rm", "--network", "host", "-v"]
    assert wrapped_list[6] == f"{tmp_path}:/work"
    assert wrapped_list[7:11] == ["-w", "/work", "python:3.12-slim", "sh"]
    assert wrapped_list[11] == "-c"
    assert "pytest -q" in wrapped_list[12]

    wrapped_str = docker._wrap("uvicorn app.main:app")
    assert wrapped_str[-1] == "uvicorn app.main:app"


def test_background_process_lifecycle_and_log(tmp_path: Path):
    runner = CommandRunner(tmp_path)
    log_path = tmp_path / "bg.log"
    proc = runner.spawn(
        [sys.executable, "-c", "import time; print('READY', flush=True); time.sleep(30)"],
        log_path=log_path,
    )
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if "READY" in proc.read_log():
                break
            time.sleep(0.05)
        assert "READY" in proc.read_log()
        assert proc.alive() is True
    finally:
        proc.stop()

    assert proc.alive() is False
    # idempotent second stop when already dead
    proc.stop()

    # read_log when log_path is absent
    proc_no_log = runner.spawn([sys.executable, "-c", "pass"], log_path=None)
    try:
        proc_no_log.proc.wait(timeout=5)
        assert proc_no_log.read_log() == ""
    finally:
        proc_no_log.stop()


def test_git_worktree_isolation_and_cleanup(make_git_repo):
    repo = make_git_repo({"app.py": "x = 1\n"}, feature_branch=None)

    with GitWorktree(repo, enabled=False) as wt_off:
        assert wt_off.path == repo

    wt_path = None
    with GitWorktree(repo, enabled=True) as wt:
        wt_path = wt.path
        assert wt.path != repo
        assert (wt.path / "app.py").exists()
        (wt.path / "scratch.txt").write_text("temp", encoding="utf-8")
        assert not (repo / "scratch.txt").exists()

    assert wt_path is not None and not wt_path.exists()
    wt_list = git_run(repo, "worktree", "list", "--porcelain")
    assert str(wt_path) not in wt_list

    # cleanup also happens on exception
    wt_err_path = None
    with pytest.raises(RuntimeError, match="boom"):
        with GitWorktree(repo, enabled=True) as wt:
            wt_err_path = wt.path
            raise RuntimeError("boom")

    assert wt_err_path is not None and not wt_err_path.exists()


def test_background_process_posix_stop_sigterm_sigkill_and_race(monkeypatch):
    import signal as sig_mod
    import diff_api_agent.sandbox as sb

    monkeypatch.setattr(sb, "IS_WINDOWS", False)
    kill_calls = []

    class _FakeProc:
        def __init__(self, pid: int, *, wait_raises_first: bool = False):
            self.pid = pid
            self._alive = True
            self._wait_raises_first = wait_raises_first

        def poll(self):
            return None if self._alive else 0

        def wait(self, timeout=None):
            if self._wait_raises_first:
                self._wait_raises_first = False
                raise subprocess.TimeoutExpired("cmd", timeout or 1)
            self._alive = False
            return 0

    def _make_bg(proc):
        bg = object.__new__(sb.BackgroundProcess)
        bg.proc = proc
        bg._log = subprocess.DEVNULL
        bg.log_path = None
        return bg

    monkeypatch.setattr(os, "getpgid", lambda pid: pid, raising=False)
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: kill_calls.append((pgid, sig)), raising=False)

    # Normal SIGTERM -> exits cleanly
    _make_bg(_FakeProc(101)).stop()
    assert kill_calls == [(101, sig_mod.SIGTERM)]

    # Timeout on wait -> escalates to SIGKILL
    kill_calls.clear()
    sigkill = getattr(sig_mod, "SIGKILL", sig_mod.SIGTERM)
    monkeypatch.setattr(sig_mod, "SIGKILL", sigkill, raising=False)
    _make_bg(_FakeProc(202, wait_raises_first=True)).stop()
    assert kill_calls == [(202, sig_mod.SIGTERM), (202, sigkill)]

    # ProcessLookupError race during getpgid/killpg does not raise
    monkeypatch.setattr(
        os, "killpg", lambda pgid, sig: (_ for _ in ()).throw(ProcessLookupError("gone")), raising=False
    )
    _make_bg(_FakeProc(303)).stop()


def test_git_worktree_resolves_non_canonical_temp_and_repo_paths(tmp_path: Path, monkeypatch):
    import tempfile
    import diff_api_agent.sandbox as sb

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    git_run(repo, "init", "-b", "main")
    git_run(repo, "add", ".")
    git_run(repo, "commit", "-m", "init")

    raw_tmp = tmp_path / "sub" / ".." / "wt_base"
    raw_tmp.parent.mkdir(parents=True, exist_ok=True)

    def fake_mkdtemp(prefix="agent-wt-"):
        raw_tmp.mkdir(parents=True, exist_ok=True)
        return str(raw_tmp)

    monkeypatch.setattr(tempfile, "mkdtemp", fake_mkdtemp)
    non_canonical_repo = tmp_path / "sub" / ".." / "repo"
    with sb.GitWorktree(non_canonical_repo, enabled=True) as wt:
        assert wt.repo_root == repo.resolve()
        assert wt.path == wt.path.resolve()
        assert ".." not in str(wt.path)
        assert (wt.path / "app.py").exists()
