"""Module 5b - Git Bot: one atomic commit + push + PR comment/creation.

Only the files the pipeline produced (spec + generated tests + fix_plan) are
staged, so the developer's other uncommitted work is never swept in.
PR handling prefers the `gh` CLI; without it, the GitHub REST API is used with
`GITHUB_TOKEN`. Both are optional: `--no-pr` / `--dry-run` skip them.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional

from .config import Settings

log = logging.getLogger(__name__)


@dataclass
class GitResult:
    status: str                 # "committed" | "pushed" | "pr_created" | "pr_updated" | "nothing" | "dry_run" | "error"
    commit_sha: Optional[str] = None
    branch: Optional[str] = None
    pr_url: Optional[str] = None
    detail: str = ""


class GitBot:
    def __init__(self, settings: Settings, repo_root: Path, branch: Optional[str] = None):
        """`repo_root` may be a detached worktree; `branch` is the PR branch to update."""
        self.settings = settings
        self.repo_root = Path(repo_root).resolve()
        self._branch = branch

    def _git(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        proc = subprocess.run(["git", *args], cwd=self.repo_root, capture_output=True,
                              text=True, encoding="utf-8", errors="replace")
        if check and proc.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)}: {proc.stderr.strip()}")
        return proc

    def current_branch(self) -> str:
        return self._branch or self._git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()

    def changed_paths(self, candidates: List[Path]) -> List[str]:
        rels = []
        for p in candidates:
            p = Path(p)
            rel = p.resolve().relative_to(self.repo_root).as_posix() if p.is_absolute() else p.as_posix()
            status = self._git("status", "--porcelain", "--", rel, check=False).stdout.strip()
            if status:
                rels.append(rel)
        return rels

    def commit_and_push(self, files: List[Path], title: str, body: str) -> GitResult:
        s = self.settings
        rels = self.changed_paths(files)
        if not rels:
            return GitResult("nothing", detail="no file changes to commit")
        if s.dry_run:
            return GitResult("dry_run", detail="would commit: " + ", ".join(rels))

        branch = self.current_branch()
        if branch == "HEAD":
            return GitResult("error", detail="detached HEAD; check out the PR branch first")
        if branch == s.base_branch:
            return GitResult("error", detail=f"refusing to commit directly to {s.base_branch}")

        self._git("add", "--", *rels)
        message = f"{title}\n\n{body}\n\nCo-Authored-By: diff-api-agent <noreply@example.com>"
        self._git("-c", "user.name=diff-api-agent", "-c", "user.email=diff-api-agent@noreply.local",
                  "commit", "-m", message)
        sha = self._git("rev-parse", "--short", "HEAD").stdout.strip()
        result = GitResult("committed", sha, branch)
        if not s.push:
            return result

        # works from a detached worktree too: push this commit onto the PR branch
        push = self._git("push", "origin", f"HEAD:refs/heads/{branch}", check=False)
        if push.returncode != 0:
            result.detail = f"commit ok, push failed: {push.stderr.strip()}"
            return result
        result.status = "pushed"
        if s.create_pr:
            self._ensure_pr(result, title, body)
        return result

    # -------------------------------------------------------------------- PR
    def _ensure_pr(self, result: GitResult, title: str, body: str) -> None:
        s = self.settings
        if shutil.which("gh"):
            view = subprocess.run(["gh", "pr", "view", "--json", "url", "-q", ".url"],
                                  cwd=self.repo_root, capture_output=True, text=True)
            if view.returncode == 0 and view.stdout.strip():
                result.pr_url = view.stdout.strip()
                subprocess.run(["gh", "pr", "comment", "--body", body], cwd=self.repo_root,
                               capture_output=True, text=True)
                result.status = "pr_updated"
                return
            create = subprocess.run(["gh", "pr", "create", "--base", s.base_branch, "--head",
                                     result.branch or "", "--title", title, "--body", body],
                                    cwd=self.repo_root, capture_output=True, text=True)
            if create.returncode == 0:
                result.pr_url = create.stdout.strip().splitlines()[-1]
                result.status = "pr_created"
            else:
                result.detail = f"gh pr create failed: {create.stderr.strip()}"
            return

        token = os.environ.get("GITHUB_TOKEN")
        repo = self._github_repo()
        if not token or not repo:
            result.detail = "pushed; no gh CLI and no GITHUB_TOKEN/GitHub remote -> PR step skipped"
            return
        api = f"https://api.github.com/repos/{repo}/pulls"
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                   "User-Agent": "diff-api-agent"}
        try:
            existing = _http_json(f"{api}?head={repo.split('/')[0]}:{result.branch}&state=open", headers)
            if existing:
                number = existing[0]["number"]
                _http_json(f"https://api.github.com/repos/{repo}/issues/{number}/comments", headers,
                           {"body": body})
                result.pr_url = existing[0]["html_url"]
                result.status = "pr_updated"
                return
            created = _http_json(api, headers, {"title": title, "head": result.branch,
                                                "base": s.base_branch, "body": body})
            result.pr_url = created["html_url"]
            result.status = "pr_created"
        except urllib.error.HTTPError as exc:
            result.detail = f"GitHub API error {exc.code}: {exc.read().decode(errors='replace')[:300]}"

    def _github_repo(self) -> Optional[str]:
        url = self._git("remote", "get-url", "origin", check=False).stdout.strip()
        m = re.search(r"github\.com[:/](?P<repo>[^/]+/[^/]+?)(?:\.git)?$", url)
        return m.group("repo") if m else None


def _http_json(url: str, headers: dict, payload: Optional[dict] = None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data else "GET")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode())
