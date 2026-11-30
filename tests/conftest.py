import socket
import subprocess
from pathlib import Path
from typing import Dict, Optional

import pytest


def git_run(cwd: Path, *args: str) -> str:
    """Run a git command in `cwd` and return stdout."""
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    ).stdout


@pytest.fixture
def free_port() -> int:
    """Return an unused localhost TCP port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture
def make_git_repo(tmp_path: Path):
    """Factory fixture creating temporary git repositories on `main` (and optional feature branch)."""

    def _create(
        files: Dict[str, str],
        *,
        feature_branch: Optional[str] = "feature",
        subdir: str = "repo",
    ) -> Path:
        root = tmp_path / subdir
        root.mkdir(parents=True, exist_ok=True)
        git_run(root, "init", "-q", "-b", "main")
        git_run(root, "config", "user.email", "test@example.local")
        git_run(root, "config", "user.name", "Test User")

        all_files = {".gitignore": ".agent_work/\n", **files}
        for rel, content in all_files.items():
            p = root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")

        git_run(root, "add", ".")
        git_run(root, "commit", "-q", "-m", "init")
        if feature_branch:
            git_run(root, "checkout", "-q", "-b", feature_branch)
        return root

    return _create
