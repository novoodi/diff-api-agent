import json
import subprocess
import textwrap
from pathlib import Path

import pytest

from diff_api_agent.config import Settings
from diff_api_agent.contract_fuzzer import ContractFuzzer, FuzzResult
from diff_api_agent.llm import Usage
from diff_api_agent.orchestrator import Gate, Orchestrator, PipelineResult
from diff_api_agent.sandbox import CmdResult
from diff_api_agent.spec_sync import PatchOp, SpecPatchResponse, SpecSyncEngine, SpecSyncResult
from diff_api_agent.test_generator import CoverageGap, TestGenResult, TestGenerator


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout


@pytest.fixture
def git_repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.email", "t@t.local")
    _git(tmp_path, "config", "user.name", "t")

    (tmp_path / ".gitignore").write_text(".agent_work/\n", encoding="utf-8")
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "routes.py").write_text(
        textwrap.dedent("""
            from fastapi import FastAPI

            app = FastAPI()

            @app.get("/items")
            def list_items():
                return []
        """),
        encoding="utf-8",
    )
    (tmp_path / "openapi.yaml").write_text(
        textwrap.dedent("""\
            openapi: 3.1.0
            info:
              title: Test API
              version: 1.0.0
            paths:
              /items:
                get:
                  responses:
                    '200':
                      description: ok
        """),
        encoding="utf-8",
    )
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_existing.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")

    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "init")
    _git(tmp_path, "checkout", "-q", "-b", "feature")

    (tmp_path / "app" / "routes.py").write_text(
        textwrap.dedent("""
            from fastapi import FastAPI

            app = FastAPI()

            @app.get("/items")
            def list_items():
                return []

            @app.get("/ping")
            def ping():
                return {"ok": True}
        """),
        encoding="utf-8",
    )
    _git(tmp_path, "commit", "-qam", "add ping route")
    return tmp_path


class _FakeLLM:
    def __init__(self):
        self.usage = Usage()

    def structured(self, system: str, user: str, model_cls, retries: int = 2):
        if model_cls is SpecPatchResponse:
            return SpecPatchResponse(
                needs_update=True,
                summary="bump version",
                changes=["updated info.version"],
                patch=[PatchOp(op="replace", path="/info/version", value_json=json.dumps("1.1.0"))],
            )
        raise AssertionError(f"Unexpected model_cls: {model_cls}")


def test_failed_run_does_not_copy_back_to_checkout(git_repo: Path, monkeypatch):
    monkeypatch.setattr(SpecSyncEngine, "validate", lambda self, p: CmdResult("validator", 0, "", "", 0.01))

    def fake_generate(self, ctx):
        out = self.repo_root / "tests" / "test_ping_agent.py"
        out.write_text("def test_ping():\n    assert False\n", encoding="utf-8")
        return TestGenResult("failed", files=[out], iterations=1, last_output="failed assertion")

    monkeypatch.setattr(TestGenerator, "generate", fake_generate)

    s = Settings(
        repo_root=git_repo,
        base_branch="main",
        use_worktree=True,
        strict_gates=False,
        push=False,
        create_pr=False,
    )
    res = Orchestrator(s, llm=_FakeLLM()).run()

    assert res.approved is False
    assert "1.0.0" in (git_repo / "openapi.yaml").read_text(encoding="utf-8")
    assert not (git_repo / "tests" / "test_ping_agent.py").exists()
    assert (git_repo / ".agent_work" / "agent_report.md").exists()
    assert (git_repo / ".agent_work" / "fix_plan.md").exists()


def test_dry_run_approved_copies_back_without_committing(git_repo: Path, monkeypatch):
    monkeypatch.setattr(SpecSyncEngine, "validate", lambda self, p: CmdResult("validator", 0, "", "", 0.01))

    def fake_generate(self, ctx):
        out = self.repo_root / "tests" / "test_ping_agent.py"
        out.write_text("def test_ping():\n    assert True\n", encoding="utf-8")
        return TestGenResult("passed", files=[out], iterations=1, rationale="covered ping")

    monkeypatch.setattr(TestGenerator, "generate", fake_generate)
    head_before = _git(git_repo, "rev-parse", "HEAD").strip()

    s = Settings(
        repo_root=git_repo,
        base_branch="main",
        use_worktree=True,
        dry_run=True,
        strict_gates=False,
        push=False,
        create_pr=False,
    )
    res = Orchestrator(s, llm=_FakeLLM()).run()

    assert res.approved is True
    assert res.git is not None and res.git.status == "dry_run"
    assert _git(git_repo, "rev-parse", "HEAD").strip() == head_before
    assert "1.1.0" in (git_repo / "openapi.yaml").read_text(encoding="utf-8")
    assert (git_repo / "tests" / "test_ping_agent.py").exists()


def test_approved_commit_syncs_main_checkout(git_repo: Path, monkeypatch):
    monkeypatch.setattr(SpecSyncEngine, "validate", lambda self, p: CmdResult("validator", 0, "", "", 0.01))

    def fake_generate(self, ctx):
        out = self.repo_root / "tests" / "test_ping_agent.py"
        out.write_text("def test_ping():\n    assert True\n", encoding="utf-8")
        return TestGenResult("passed", files=[out], iterations=1, rationale="covered ping")

    monkeypatch.setattr(TestGenerator, "generate", fake_generate)
    head_before = _git(git_repo, "rev-parse", "HEAD").strip()

    s = Settings(
        repo_root=git_repo,
        base_branch="main",
        use_worktree=True,
        dry_run=False,
        strict_gates=False,
        push=False,
        create_pr=False,
    )
    res = Orchestrator(s, llm=_FakeLLM()).run()

    assert res.approved is True
    assert res.git is not None and res.git.status == "committed"
    assert _git(git_repo, "rev-parse", "HEAD").strip() != head_before
    assert "1.1.0" in (git_repo / "openapi.yaml").read_text(encoding="utf-8")
    assert (git_repo / "tests" / "test_ping_agent.py").exists()
    assert _git(git_repo, "status", "--porcelain").strip() == ""


def test_gate_green_and_pipeline_exit_code():
    assert Gate("a", "passed", True).green is True
    assert Gate("a", "updated", True).green is True
    assert Gate("a", "unchanged", True).green is True
    assert Gate("a", "skipped", False).green is True
    assert Gate("a", "skipped", True).green is False
    assert Gate("a", "failed", False).green is False

    assert PipelineResult(True, []).exit_code == 0
    assert PipelineResult(True, [], error="err").exit_code == 1
    assert PipelineResult(False, []).exit_code == 1


def test_empty_diff_approves_and_writes_report(make_git_repo):
    repo = make_git_repo({"app/a.py": "x = 1\n"}, feature_branch="feature")
    s = Settings(repo_root=repo, base_branch="main", use_worktree=False)
    res = Orchestrator(s, llm=_FakeLLM()).run()
    assert res.approved is True and res.exit_code == 0
    assert res.gates[0].name == "diff" and res.gates[0].status == "skipped"
    assert (repo / ".agent_work" / "agent_report.md").exists()


def test_non_api_change_strict_vs_lenient_and_no_worktree(make_git_repo, monkeypatch):
    repo = make_git_repo({"app/util.py": "def f(): return 1\n"}, feature_branch="feature")
    (repo / "app" / "util.py").write_text("def f(): return 2\n", encoding="utf-8")
    _git(repo, "commit", "-qam", "edit util")

    monkeypatch.setattr(TestGenerator, "generate", lambda self, ctx: TestGenResult("skipped", rationale="covered"))
    s = Settings(repo_root=repo, base_branch="main", use_worktree=False, strict_gates=True, push=False, create_pr=False)
    res_strict = Orchestrator(s, llm=_FakeLLM()).run()
    assert res_strict.approved is False  # pytest gate skipped while required=True
    assert res_strict.fuzz is not None and res_strict.fuzz.status == "skipped"

    monkeypatch.setattr(TestGenerator, "generate", lambda self, ctx: TestGenResult("passed", iterations=1))
    s_ok = Settings(repo_root=repo, base_branch="main", use_worktree=False, strict_gates=True, push=False, create_pr=False)
    res_ok = Orchestrator(s_ok, llm=_FakeLLM()).run()
    assert res_ok.approved is True
    assert res_ok.git is not None and res_ok.git.status == "nothing"


def test_strict_gates_blocks_skipped_required_schemathesis_while_lenient_allows(git_repo: Path, monkeypatch):
    monkeypatch.setattr(SpecSyncEngine, "validate", lambda self, p: CmdResult("val", 0, "", "", 0.01))
    monkeypatch.setattr(TestGenerator, "generate", lambda self, ctx: TestGenResult("passed", iterations=1))

    s_strict = Settings(repo_root=git_repo, base_branch="main", use_worktree=True, strict_gates=True, push=False, create_pr=False)
    res_strict = Orchestrator(s_strict, llm=_FakeLLM()).run()
    assert res_strict.approved is False
    assert "1.0.0" in (git_repo / "openapi.yaml").read_text(encoding="utf-8")

    s_lenient = Settings(repo_root=git_repo, base_branch="main", use_worktree=True, strict_gates=False, dry_run=True, push=False, create_pr=False)
    res_lenient = Orchestrator(s_lenient, llm=_FakeLLM()).run()
    assert res_lenient.approved is True


def test_exception_mid_pipeline_marks_error_and_leaves_checkout_clean(git_repo: Path, monkeypatch):
    monkeypatch.setattr(SpecSyncEngine, "sync", lambda self, ctx: (_ for _ in ()).throw(RuntimeError("boom")))
    s = Settings(repo_root=git_repo, base_branch="main", use_worktree=True)
    res = Orchestrator(s, llm=_FakeLLM()).run()
    assert res.approved is False and res.exit_code == 1
    assert "RuntimeError: boom" in (res.error or "")
    report = (git_repo / ".agent_work" / "agent_report.md").read_text(encoding="utf-8")
    assert "RuntimeError: boom" in report


def test_fix_plan_and_report_rendering_and_cleanup(git_repo: Path, monkeypatch):
    monkeypatch.setattr(
        SpecSyncEngine,
        "sync",
        lambda self, ctx: SpecSyncResult("failed", self.repo_root / "openapi.yaml", "bad", [], "validator err", 3),
    )
    monkeypatch.setattr(
        ContractFuzzer,
        "run",
        lambda self, p: FuzzResult("failed", "500 boom", ["curl http://127.0.0.1/boom"], ["ST100"], "tail", "srv log"),
    )
    # Force fuzz stage to run even when spec failed by testing _write_fix_plan directly on rich PipelineResult,
    # plus full run with failing spec+tests
    monkeypatch.setattr(
        TestGenerator,
        "generate",
        lambda self, ctx: TestGenResult(
            "bug_found",
            files=[],
            iterations=1,
            gaps_before=[CoverageGap("app/routes.py", [10, 11], 50.0)],
            last_output="AssertionError",
            suspected_source_bug="bug in handler",
        ),
    )
    s = Settings(repo_root=git_repo, base_branch="main", use_worktree=False, strict_gates=False).resolve()
    orch = Orchestrator(s, llm=_FakeLLM())
    res = orch.run()
    assert res.approved is False

    # Manually exercise fuzz section too via _write_fix_plan and _write_report
    res.fuzz = FuzzResult("failed", "1 failure", ["curl http://x/boom"], ["ST100 Server error"], "tail out", "srv tail")
    res.tests.status = "passed"
    res.tests.gaps_after = []
    orch._write_fix_plan(res)
    orch._write_report(res)

    fp = s.fix_plan_path.read_text(encoding="utf-8")
    assert "OpenAPI validation failed" in fp
    assert "Schemathesis: failed" in fp
    assert "curl http://x/boom" in fp
    assert "srv tail" in fp

    rep = s.report_path.read_text(encoding="utf-8")
    assert "gaps before: app/routes.py 2 lines" in rep
    assert "gaps after: none" in rep

    # Subsequent passing run unlinks stale fix_plan.md
    monkeypatch.setattr(SpecSyncEngine, "sync", lambda self, ctx: SpecSyncResult("unchanged", self.repo_root / "openapi.yaml", "ok"))
    monkeypatch.setattr(ContractFuzzer, "run", lambda self, p: FuzzResult("passed", "ok"))
    monkeypatch.setattr(TestGenerator, "generate", lambda self, ctx: TestGenResult("passed", iterations=1))
    res2 = orch.run()
    assert res2.approved is True
    assert not s.fix_plan_path.exists()
