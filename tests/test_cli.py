import os
from pathlib import Path

import diff_api_agent.orchestrator as orch_mod
from diff_api_agent.cli import _load_dotenv, build_parser, main, settings_from
from diff_api_agent.git_bot import GitResult
from diff_api_agent.orchestrator import Gate, PipelineResult
from tests.conftest import git_run


def test_settings_from_run_flags(tmp_path: Path):
    ns = build_parser().parse_args([
        "run",
        "--repo", str(tmp_path),
        "--base", "develop",
        "--max-context-tokens", "50000",
        "--openapi", "docs/spec.yaml",
        "--setup-cmd", "python seed.py",
        "--setup-timeout", "120",
        "--base-url", "http://127.0.0.1:9000",
        "--app-cmd", "uvicorn app:app",
        "--health-path", "/health",
        "--cov", "src",
        "--tests-dir", "unit_tests",
        "--provider", "openai",
        "--model", "gpt-4.1",
        "--effort", "low",
        "--max-iterations", "4",
        "--iteration-timeout", "90",
        "--total-timeout", "600",
        "--fuzz-header", "Authorization: Bearer ${API_TOKEN}",
        "--fuzz-header", "X-Env: ci",
        "--fuzz-arg=--phases=examples",
        "--fuzz-arg=--seed=42",
        "--fuzz-examples", "12",
        "--fuzz-checks", "not_a_server_error",
        "--docker-image", "py:3.12",
        "--no-worktree",
        "--no-fallbacks",
        "--lenient",
        "--dry-run",
        "--no-push",
        "--no-pr",
    ])
    s = settings_from(ns)
    assert s.repo_root == tmp_path.resolve()
    assert s.base_branch == "develop"
    assert s.max_context_tokens == 50000
    assert s.openapi_path == Path("docs/spec.yaml")
    assert s.setup_cmd == "python seed.py"
    assert s.setup_timeout_sec == 120
    assert s.api_base_url == "http://127.0.0.1:9000"
    assert s.app_start_cmd == "uvicorn app:app"
    assert s.server_health_path == "/health"
    assert s.coverage_source == "src"
    assert s.tests_dir == "unit_tests"
    assert s.provider == "openai"
    assert s.resolved_provider == "openai"
    assert s.model == "gpt-4.1"
    assert s.effort == "low"
    assert s.max_iterations == 4
    assert s.iteration_timeout_sec == 90
    assert s.total_timeout_sec == 600
    assert s.fuzz_headers == ["Authorization: Bearer ${API_TOKEN}", "X-Env: ci"]
    assert s.fuzz_extra_args == ["--phases=examples", "--seed=42"]
    assert s.fuzz_max_examples == 12
    assert s.fuzz_checks == "not_a_server_error"
    assert s.docker_image == "py:3.12"
    assert s.use_worktree is False
    assert s.enable_fallbacks is False
    assert s.strict_gates is False
    assert s.dry_run is True
    assert s.push is False
    assert s.create_pr is False


def test_cli_analyze_outputs_diff_context(make_git_repo, capsys):
    repo = make_git_repo({"app/routes.py": "from fastapi import FastAPI\napp = FastAPI()\n"})
    (repo / "app" / "routes.py").write_text(
        "from fastapi import FastAPI\napp = FastAPI()\n\n@app.get('/ping')\ndef ping():\n    return {'ok': True}\n",
        encoding="utf-8",
    )
    git_run(repo, "commit", "-qam", "add ping")

    rc = main(["analyze", "--repo", str(repo), "--base", "main"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "api_change=True" in out
    assert "def ping()" in out


def test_cli_run_exit_codes_and_output(tmp_path: Path, monkeypatch, capsys):
    captured = {}

    class _FakeOrch:
        def __init__(self, settings):
            captured["settings"] = settings

        def run(self):
            return captured["result"]

    monkeypatch.setattr(orch_mod, "Orchestrator", _FakeOrch)

    # Approved run -> exit 0
    captured["result"] = PipelineResult(
        approved=True,
        gates=[Gate("openapi", "updated", True, "ok"), Gate("pytest", "passed", True, "1 passed")],
        git=GitResult("committed", commit_sha="abc1234", detail="done"),
        duration_sec=1.2,
    )
    rc_ok = main(["run", "--repo", str(tmp_path), "--dry-run"])
    assert rc_ok == 0
    out_ok = capsys.readouterr().out
    assert "approved=True" in out_ok
    assert "[OK] openapi" in out_ok
    assert "git: committed abc1234" in out_ok

    # Failed run with error and fix_plan.md -> exit 1
    fix_plan = tmp_path / ".agent_work" / "fix_plan.md"
    fix_plan.parent.mkdir(parents=True, exist_ok=True)
    fix_plan.write_text("# fix", encoding="utf-8")
    captured["result"] = PipelineResult(
        approved=False,
        gates=[Gate("schemathesis", "failed", True, "500 error")],
        error="RuntimeError: boom",
        duration_sec=2.0,
    )
    rc_fail = main(["run", "--repo", str(tmp_path)])
    assert rc_fail == 1
    io_res = capsys.readouterr()
    assert "approved=False" in io_res.out
    assert "[XX] schemathesis" in io_res.out
    assert "fix plan:" in io_res.out
    assert "RuntimeError: boom" in io_res.err


def test_load_dotenv_parses_values_and_preserves_existing_env(tmp_path: Path, monkeypatch):
    for k in ("AGENT_DOTENV_PLAIN", "AGENT_DOTENV_QUOTED", "AGENT_DOTENV_EXPORT", "AGENT_DOTENV_EMPTY"):
        monkeypatch.setenv(k, "")
        monkeypatch.delenv(k)
    monkeypatch.setenv("AGENT_DOTENV_EXISTING", "from-shell")

    env_file = tmp_path / ".env"
    env_file.write_text(
        "# comment\n"
        "AGENT_DOTENV_PLAIN=hello # trailing comment\n"
        "AGENT_DOTENV_QUOTED=\"value # with hash\"\n"
        "export AGENT_DOTENV_EXPORT='single-quoted'\n"
        "AGENT_DOTENV_EMPTY=\n"
        "AGENT_DOTENV_EXISTING=from-file\n"
        "INVALID_LINE_NO_EQUALS\n",
        encoding="utf-8",
    )

    _load_dotenv(env_file)
    assert os.environ["AGENT_DOTENV_PLAIN"] == "hello"
    assert os.environ["AGENT_DOTENV_QUOTED"] == "value # with hash"
    assert os.environ["AGENT_DOTENV_EXPORT"] == "single-quoted"
    assert "AGENT_DOTENV_EMPTY" not in os.environ
    assert os.environ["AGENT_DOTENV_EXISTING"] == "from-shell"

    # Missing file is a clean no-op
    _load_dotenv(tmp_path / "does-not-exist.env")

    # main() loads CWD .env before constructing Settings
    monkeypatch.setenv("AGENT_MODEL", "")
    monkeypatch.delenv("AGENT_MODEL")
    (tmp_path / ".env").write_text("AGENT_MODEL=gpt-4.1-mini\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    captured = {}

    class _FakeOrch:
        def __init__(self, settings):
            captured["settings"] = settings

        def run(self):
            return PipelineResult(approved=True, gates=[], duration_sec=0.1)

    monkeypatch.setattr(orch_mod, "Orchestrator", _FakeOrch)
    assert main(["run", "--repo", str(tmp_path), "--dry-run"]) == 0
    assert captured["settings"].resolved_model == "gpt-4.1-mini"
    assert captured["settings"].resolved_provider == "openai"
