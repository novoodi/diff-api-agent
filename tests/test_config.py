from pathlib import Path

import pytest

from diff_api_agent.config import DEFAULT_ANTHROPIC_MODEL, DEFAULT_OPENAI_MODEL, Settings, _env


def test_env_handles_unset_empty_and_set(monkeypatch):
    monkeypatch.delenv("AGENT_TEST_VAR", raising=False)
    assert _env("AGENT_TEST_VAR", "fallback") == "fallback"
    assert _env("AGENT_TEST_VAR") is None

    monkeypatch.setenv("AGENT_TEST_VAR", "")
    assert _env("AGENT_TEST_VAR", "fallback") == "fallback"

    monkeypatch.setenv("AGENT_TEST_VAR", "custom")
    assert _env("AGENT_TEST_VAR", "fallback") == "custom"


def test_settings_resolve_paths_and_creates_work_dir(tmp_path: Path):
    rel_spec = Path("docs/openapi.yaml")
    s = Settings(repo_root=tmp_path, work_dir=Path(".agent_work"), openapi_path=rel_spec).resolve()

    assert s.repo_root == tmp_path.resolve()
    assert s.work_dir == (tmp_path / ".agent_work").resolve()
    assert s.work_dir.is_dir()
    assert s.openapi_path == Path("docs/openapi.yaml")
    assert s.fix_plan_path == s.work_dir / "fix_plan.md"
    assert s.report_path == s.work_dir / "agent_report.md"
    assert s.coverage_xml_path == s.work_dir / "coverage.xml"


def test_settings_resolve_preserves_absolute_work_dir(tmp_path: Path):
    abs_work = (tmp_path / "custom_work").resolve()
    s = Settings(repo_root=tmp_path / "repo", work_dir=abs_work).resolve()
    assert s.work_dir == abs_work
    assert abs_work.is_dir()


def test_uses_anthropic_api_depends_on_base_url(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    assert Settings().uses_anthropic_api is True

    monkeypatch.setenv("ANTHROPIC_BASE_URL", "")
    assert Settings().uses_anthropic_api is True

    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://gateway.internal/v1")
    assert Settings().uses_anthropic_api is False


def test_provider_and_model_resolution(monkeypatch, tmp_path: Path):
    for var in ("AGENT_PROVIDER", "AGENT_MODEL", "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "OPENAI_BASE_URL"):
        monkeypatch.delenv(var, raising=False)

    # Default auto -> anthropic
    s_default = Settings(repo_root=tmp_path).resolve()
    assert s_default.resolved_provider == "anthropic"
    assert s_default.resolved_model == DEFAULT_ANTHROPIC_MODEL

    # Auto detects openai from OPENAI_API_KEY when ANTHROPIC_API_KEY absent
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai")
    s_oa = Settings(repo_root=tmp_path).resolve()
    assert s_oa.resolved_provider == "openai"
    assert s_oa.resolved_model == DEFAULT_OPENAI_MODEL
    assert s_oa.openai_api_key == "sk-openai"
    assert s_oa.openai_base_url == "https://api.openai.com/v1"

    # Auto detects openai from OPENAI_BASE_URL (e.g. local Ollama) without key
    monkeypatch.delenv("OPENAI_API_KEY")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://localhost:11434/v1")
    s_local = Settings(repo_root=tmp_path).resolve()
    assert s_local.resolved_provider == "openai"
    assert s_local.openai_base_url == "http://localhost:11434/v1"
    assert s_local.openai_api_key == ""

    # Auto detects from model prefix even when both keys exist
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-oa")
    assert Settings(model="gemini-2.5-pro").resolved_provider == "openai"
    assert Settings(model="gpt-4.1-mini").resolved_provider == "openai"
    assert Settings(model="claude-sonnet-4-5").resolved_provider == "anthropic"

    # Explicit provider overrides auto
    assert Settings(provider="openai", model="custom-model").resolved_provider == "openai"
    assert Settings(provider="anthropic", model="gpt-proxy").resolved_provider == "anthropic"

    with pytest.raises(ValueError, match="unsupported provider"):
        _ = Settings(provider="bedrock").resolved_provider
