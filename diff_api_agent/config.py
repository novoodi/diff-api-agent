"""Runtime settings for the agent.

Everything is resolved from CLI flags first, then environment variables, then
defaults. Secrets (API keys) are never stored in code or in the report files.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

DEFAULT_ANTHROPIC_MODEL = "claude-opus-5-5"
DEFAULT_OPENAI_MODEL = "gpt-4.1"
_OPENAI_MODEL_PREFIXES = (
    "gpt-", "o1", "o3", "o4", "gemini-", "llama", "qwen", "deepseek", "mistral",
)


def _env(name: str, default: Optional[str] = None) -> Optional[str]:
    value = os.environ.get(name)
    return value if value not in (None, "") else default


@dataclass
class Settings:
    # --- repository / git -------------------------------------------------
    repo_root: Path = field(default_factory=lambda: Path.cwd())
    base_branch: str = "main"
    use_worktree: bool = True            # isolate work in a git worktree
    docker_image: Optional[str] = None   # if set, every command runs inside docker

    # --- LLM (BYOK) -------------------------------------------------------
    provider: str = field(default_factory=lambda: _env("AGENT_PROVIDER", "auto") or "auto")
    model: Optional[str] = field(default_factory=lambda: _env("AGENT_MODEL"))
    effort: str = field(default_factory=lambda: _env("AGENT_EFFORT", "high") or "high")
    max_output_tokens: int = 64000
    enable_fallbacks: bool = True        # server-side refusal fallbacks (Claude API only)
    max_context_tokens: int = 100_000    # hard budget for the diff context window

    # --- OpenAPI ----------------------------------------------------------
    openapi_path: Optional[Path] = None  # auto-detected when None
    spec_fix_attempts: int = 3

    # --- Schemathesis -----------------------------------------------------
    setup_cmd: Optional[str] = None      # e.g. "python seed.py" before starting server
    setup_timeout_sec: int = 300
    app_start_cmd: Optional[str] = None  # e.g. "uvicorn app.main:app --port 8000"
    api_base_url: Optional[str] = None   # e.g. "http://127.0.0.1:8000"
    server_health_path: Optional[str] = None  # e.g. "/health"
    fuzz_headers: List[str] = field(default_factory=list)
    fuzz_extra_args: List[str] = field(default_factory=list)
    fuzz_max_examples: int = 50
    fuzz_checks: str = "all"             # schemathesis --checks, e.g. "not_a_server_error"
    fuzz_timeout_sec: int = 600
    server_boot_timeout_sec: int = 60

    # --- Self-correction loop (circuit breaker) ---------------------------
    max_iterations: int = 10
    iteration_timeout_sec: int = 300
    total_timeout_sec: int = 3600
    coverage_source: Optional[str] = None  # package/dir passed to --cov; auto when None
    tests_dir: str = "tests"

    # --- Git bot ------------------------------------------------------------
    dry_run: bool = False                # analyse + generate, but never commit
    create_pr: bool = True
    push: bool = True
    strict_gates: bool = True            # a skipped-but-required gate counts as a failure

    # --- output -----------------------------------------------------------
    work_dir: Path = field(default_factory=lambda: Path(".agent_work"))

    def resolve(self) -> "Settings":
        self.repo_root = Path(self.repo_root).resolve()
        if not self.work_dir.is_absolute():
            self.work_dir = (self.repo_root / self.work_dir).resolve()
        self.work_dir.mkdir(parents=True, exist_ok=True)
        if self.openapi_path is not None:
            self.openapi_path = Path(self.openapi_path)
        if not self.model:
            self.model = self.resolved_model
        return self

    @property
    def resolved_provider(self) -> str:
        prov = (self.provider or "auto").lower()
        if prov in ("anthropic", "openai"):
            return prov
        if prov != "auto":
            raise ValueError(f"unsupported provider: {self.provider}")
        if self.model:
            lowered = self.model.lower()
            if lowered.startswith(_OPENAI_MODEL_PREFIXES):
                return "openai"
            if lowered.startswith("claude"):
                return "anthropic"
        if (_env("OPENAI_API_KEY") or _env("OPENAI_BASE_URL")) and not _env("ANTHROPIC_API_KEY"):
            return "openai"
        return "anthropic"

    @property
    def resolved_model(self) -> str:
        if self.model:
            return self.model
        return DEFAULT_OPENAI_MODEL if self.resolved_provider == "openai" else DEFAULT_ANTHROPIC_MODEL

    @property
    def openai_base_url(self) -> str:
        return _env("OPENAI_BASE_URL", "https://api.openai.com/v1") or "https://api.openai.com/v1"

    @property
    def openai_api_key(self) -> str:
        return _env("OPENAI_API_KEY", "") or ""

    @property
    def fix_plan_path(self) -> Path:
        return self.work_dir / "fix_plan.md"

    @property
    def report_path(self) -> Path:
        return self.work_dir / "agent_report.md"

    @property
    def coverage_xml_path(self) -> Path:
        return self.work_dir / "coverage.xml"

    @property
    def uses_anthropic_api(self) -> bool:
        """Server-side features (fallbacks) exist only on the Claude API itself."""
        return _env("ANTHROPIC_BASE_URL") is None
