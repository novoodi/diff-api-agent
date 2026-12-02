import io
import json
import shutil
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

from diff_api_agent.config import Settings
from diff_api_agent.git_bot import GitBot, _http_json
from tests.conftest import git_run


def test_git_bot_guards_base_branch_detached_head_nothing_and_dry_run(make_git_repo):
    repo = make_git_repo({"a.py": "x = 1\n"}, feature_branch=None)
    s = Settings(repo_root=repo, base_branch="main", push=False, create_pr=False).resolve()

    # nothing changed
    bot = GitBot(s, repo)
    assert bot.commit_and_push([repo / "a.py"], "t", "b").status == "nothing"

    # dry_run
    new_file = repo / "tests" / "test_a.py"
    new_file.parent.mkdir(parents=True)
    new_file.write_text("def test_a(): pass\n", encoding="utf-8")
    s_dry = Settings(repo_root=repo, base_branch="main", dry_run=True).resolve()
    dry_res = GitBot(s_dry, repo).commit_and_push([new_file], "t", "b")
    assert dry_res.status == "dry_run"
    assert "tests/test_a.py" in dry_res.detail

    # refuses direct commit to base_branch
    err_base = GitBot(s, repo).commit_and_push([new_file], "t", "b")
    assert err_base.status == "error"
    assert "refusing" in err_base.detail

    # refuses detached HEAD without explicit branch
    git_run(repo, "checkout", "-q", "--detach", "HEAD")
    err_head = GitBot(s, repo).commit_and_push([new_file], "t", "b")
    assert err_head.status == "error"
    assert "detached HEAD" in err_head.detail


def test_git_bot_selective_atomic_commit_ignores_other_work(make_git_repo):
    repo = make_git_repo({"app.py": "v = 1\n"}, feature_branch="feature")
    # developer's own modified and untracked files
    (repo / "app.py").write_text("v = 2\n", encoding="utf-8")
    (repo / "notes.txt").write_text("wip", encoding="utf-8")

    gen_file = repo / "tests" / "test_gen.py"
    gen_file.parent.mkdir(parents=True)
    gen_file.write_text("def test_gen(): assert True\n", encoding="utf-8")

    s = Settings(repo_root=repo, base_branch="main", push=False, create_pr=False).resolve()
    res = GitBot(s, repo).commit_and_push([gen_file], "chore: add tests", "body line")

    assert res.status == "committed"
    assert res.branch == "feature"
    assert res.commit_sha

    committed_files = git_run(repo, "show", "--name-only", "--pretty=format:", "HEAD").strip().splitlines()
    assert committed_files == ["tests/test_gen.py"]

    status = git_run(repo, "status", "--porcelain")
    assert " M app.py" in status
    assert "?? notes.txt" in status


def _stub_push(monkeypatch, *, returncode: int = 0, stderr: str = ""):
    push_calls = []
    orig_git = GitBot._git

    def wrapped(self, *args: str, check: bool = True):
        if args and args[0] == "push":
            push_calls.append(args)
            return subprocess.CompletedProcess(["git", *args], returncode, stdout="", stderr=stderr)
        return orig_git(self, *args, check=check)

    monkeypatch.setattr(GitBot, "_git", wrapped)
    return push_calls


def test_git_bot_push_to_bare_remote_and_push_failure(make_git_repo, monkeypatch):
    repo = make_git_repo({"app.py": "v = 1\n"}, feature_branch="feature")

    gen_file = repo / "tests" / "test_gen.py"
    gen_file.parent.mkdir(parents=True)
    gen_file.write_text("def test_gen(): assert True\n", encoding="utf-8")

    s = Settings(repo_root=repo, base_branch="main", push=True, create_pr=False).resolve()
    push_ok = _stub_push(monkeypatch, returncode=0)
    res = GitBot(s, repo).commit_and_push([gen_file], "chore: add tests", "body")
    assert res.status == "pushed"
    assert push_ok == [("push", "origin", "HEAD:refs/heads/feature")]

    # push failure keeps committed status and records detail
    _stub_push(monkeypatch, returncode=1, stderr="rejected by remote")
    gen_file2 = repo / "tests" / "test_gen2.py"
    gen_file2.write_text("def test_gen2(): assert True\n", encoding="utf-8")
    res_fail = GitBot(s, repo).commit_and_push([gen_file2], "chore: more", "body")
    assert res_fail.status == "committed"
    assert "push failed" in res_fail.detail
    assert "rejected by remote" in res_fail.detail


def test_git_bot_pr_via_gh_cli(make_git_repo, monkeypatch):
    repo = make_git_repo({"a.py": "x=1\n"}, feature_branch="feature")
    _stub_push(monkeypatch, returncode=0)

    s = Settings(repo_root=repo, base_branch="main", push=True, create_pr=True).resolve()
    f1 = repo / "tests" / "test_1.py"
    f1.parent.mkdir(parents=True)
    f1.write_text("def test_1(): pass\n", encoding="utf-8")

    monkeypatch.setattr(shutil, "which", lambda cmd: "gh" if cmd == "gh" else None)
    real_run = subprocess.run

    # Case 1: existing PR -> comment -> pr_updated
    calls = []

    def fake_run_existing(cmd, **kwargs):
        if cmd[:2] == ["gh", "pr"]:
            calls.append(cmd)
            if cmd[2] == "view":
                return subprocess.CompletedProcess(cmd, 0, stdout="https://github.com/o/r/pull/7\n", stderr="")
            if cmd[2] == "comment":
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run_existing)
    res1 = GitBot(s, repo).commit_and_push([f1], "t1", "b1")
    assert res1.status == "pr_updated"
    assert res1.pr_url == "https://github.com/o/r/pull/7"
    assert any(c[:3] == ["gh", "pr", "comment"] for c in calls)

    # Case 2: no existing PR -> pr create -> pr_created
    f2 = repo / "tests" / "test_2.py"
    f2.write_text("def test_2(): pass\n", encoding="utf-8")

    def fake_run_create(cmd, **kwargs):
        if cmd[:2] == ["gh", "pr"]:
            if cmd[2] == "view":
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="no pr")
            if cmd[2] == "create":
                return subprocess.CompletedProcess(cmd, 0, stdout="https://github.com/o/r/pull/8\n", stderr="")
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run_create)
    res2 = GitBot(s, repo).commit_and_push([f2], "t2", "b2")
    assert res2.status == "pr_created"
    assert res2.pr_url == "https://github.com/o/r/pull/8"

    # Case 3: gh pr create fails
    f3 = repo / "tests" / "test_3.py"
    f3.write_text("def test_3(): pass\n", encoding="utf-8")

    def fake_run_fail(cmd, **kwargs):
        if cmd[:2] == ["gh", "pr"]:
            if cmd[2] == "view":
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
            if cmd[2] == "create":
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="denied")
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run_fail)
    res3 = GitBot(s, repo).commit_and_push([f3], "t3", "b3")
    assert res3.status == "pushed"
    assert "gh pr create failed" in res3.detail


def test_git_bot_pr_via_rest_api_and_repo_url_parsing(make_git_repo, monkeypatch):
    repo = make_git_repo({"a.py": "x=1\n"}, feature_branch="feature")
    git_run(repo, "remote", "add", "origin", "https://gitlab.example.com/team/repo.git")

    bot = GitBot(Settings(repo_root=repo).resolve(), repo)
    assert bot._github_repo() is None  # non-GitHub URL

    for url, expected in [
        ("https://github.com/acme/api.git", "acme/api"),
        ("https://github.com/acme/api", "acme/api"),
        ("git@github.com:acme/api.git", "acme/api"),
    ]:
        git_run(repo, "remote", "set-url", "origin", url)
        assert bot._github_repo() == expected

    _stub_push(monkeypatch, returncode=0)
    monkeypatch.setattr(shutil, "which", lambda cmd: None)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    s = Settings(repo_root=repo, base_branch="main", push=True, create_pr=True).resolve()
    f1 = repo / "tests" / "test_rest1.py"
    f1.parent.mkdir(parents=True)
    f1.write_text("def test_r1(): pass\n", encoding="utf-8")
    res_skip = GitBot(s, repo).commit_and_push([f1], "t", "b")
    assert res_skip.status == "pushed"
    assert "PR step skipped" in res_skip.detail

    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.setattr(GitBot, "_github_repo", lambda self: "acme/api")

    class _Resp:
        def __init__(self, payload):
            self._data = json.dumps(payload).encode()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return self._data

    # existing PR via REST
    seen = []

    def fake_urlopen_existing(req, timeout=30):
        seen.append((req.get_method(), req.full_url))
        if req.get_method() == "GET":
            return _Resp([{"number": 42, "html_url": "https://github.com/acme/api/pull/42"}])
        return _Resp({"id": 1})

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen_existing)
    f2 = repo / "tests" / "test_rest2.py"
    f2.write_text("def test_r2(): pass\n", encoding="utf-8")
    res_upd = GitBot(s, repo).commit_and_push([f2], "t", "b")
    assert res_upd.status == "pr_updated"
    assert res_upd.pr_url == "https://github.com/acme/api/pull/42"
    assert seen[1][1].endswith("/issues/42/comments")

    # create new PR via REST
    def fake_urlopen_create(req, timeout=30):
        if req.get_method() == "GET":
            return _Resp([])
        return _Resp({"html_url": "https://github.com/acme/api/pull/43"})

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen_create)
    f3 = repo / "tests" / "test_rest3.py"
    f3.write_text("def test_r3(): pass\n", encoding="utf-8")
    res_crt = GitBot(s, repo).commit_and_push([f3], "t", "b")
    assert res_crt.status == "pr_created"
    assert res_crt.pr_url == "https://github.com/acme/api/pull/43"

    # HTTPError handling
    def fake_urlopen_err(req, timeout=30):
        raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, io.BytesIO(b"bad token"))

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen_err)
    f4 = repo / "tests" / "test_rest4.py"
    f4.write_text("def test_r4(): pass\n", encoding="utf-8")
    res_err = GitBot(s, repo).commit_and_push([f4], "t", "b")
    assert res_err.status == "pushed"
    assert "GitHub API error 403" in res_err.detail

    # direct _http_json smoke test
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=30: _Resp({"ok": True}))
    assert _http_json("https://example.test", {}, {"a": 1}) == {"ok": True}
