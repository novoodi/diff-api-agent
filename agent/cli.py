"""Command line entry point.

    diff-api-agent run      --repo . --base main --base-url http://127.0.0.1:8000 \
                            --app-cmd "uvicorn app.main:app --port 8000"
    diff-api-agent analyze  --repo . --base main        # print the diff context only
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

from .config import Settings


def _load_dotenv(path: Path) -> None:
    """Load KEY=VALUE pairs from a local .env file without overriding existing env vars."""
    if not path.is_file():
        return
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if not key:
            continue
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        elif " #" in val:
            val = val.split(" #", 1)[0].strip()
        if val and not os.environ.get(key):
            os.environ[key] = val


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="diff-api-agent",
                                description="Git-Diff-Driven Autonomous API Spec & Unit Test Agent")
    sub = p.add_subparsers(dest="command", required=True)

    def common(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--repo", default=".", help="repository root (default: cwd)")
        sp.add_argument("--base", default="main", help="base branch to diff against")
        sp.add_argument("--max-context-tokens", type=int, default=100_000)
        sp.add_argument("-v", "--verbose", action="store_true")

    a = sub.add_parser("analyze", help="show the isolated diff context and exit")
    common(a)

    r = sub.add_parser("run", help="run the full pipeline")
    common(r)
    r.add_argument("--openapi", help="path to the OpenAPI document (auto-detected when omitted)")
    r.add_argument("--setup-cmd", help="command run before starting the API server (e.g. DB migrations/seeding)")
    r.add_argument("--setup-timeout", type=int, default=300, help="seconds allowed for --setup-cmd")
    r.add_argument("--base-url", help="base URL of the running API for schemathesis")
    r.add_argument("--app-cmd", help="command that starts the API server for fuzzing")
    r.add_argument("--health-path", help="HTTP path polled after TCP port opens (e.g. /health)")
    r.add_argument("--cov", dest="coverage_source", help="package/dir for --cov (default: .)")
    r.add_argument("--tests-dir", default="tests")
    r.add_argument("--provider", choices=["auto", "anthropic", "openai"], help="override AGENT_PROVIDER")
    r.add_argument("--model", help="override AGENT_MODEL")
    r.add_argument("--effort", choices=["low", "medium", "high", "xhigh", "max"], help="override AGENT_EFFORT")
    r.add_argument("--max-iterations", type=int, default=10, help="circuit breaker for the self-correction loop")
    r.add_argument("--iteration-timeout", type=int, default=300, help="seconds per pytest run")
    r.add_argument("--total-timeout", type=int, default=3600)
    r.add_argument("--fuzz-header", action="append", default=[],
                   help="extra HTTP header for schemathesis ('Name: Value', supports ${ENV_VAR}); repeatable")
    r.add_argument("--fuzz-arg", action="append", default=[],
                   help="extra CLI argument passed through to schemathesis run; repeatable")
    r.add_argument("--fuzz-examples", type=int, default=50)
    r.add_argument("--fuzz-checks", default="all",
                   help="schemathesis --checks list, e.g. not_a_server_error (default: all)")
    r.add_argument("--docker-image", help="run every command inside this docker image")
    r.add_argument("--no-worktree", action="store_true", help="work directly in the checkout (not recommended)")
    r.add_argument("--no-fallbacks", action="store_true", help="disable server-side refusal fallbacks")
    r.add_argument("--lenient", action="store_true", help="skipped gates do not block approval")
    r.add_argument("--dry-run", action="store_true", help="never commit; leave files in the checkout")
    r.add_argument("--no-push", action="store_true")
    r.add_argument("--no-pr", action="store_true")
    return p


def settings_from(ns: argparse.Namespace) -> Settings:
    s = Settings(repo_root=Path(ns.repo), base_branch=ns.base, max_context_tokens=ns.max_context_tokens)
    if ns.command == "run":
        if ns.openapi:
            s.openapi_path = Path(ns.openapi)
        s.setup_cmd = ns.setup_cmd
        s.setup_timeout_sec = ns.setup_timeout
        s.api_base_url = ns.base_url
        s.app_start_cmd = ns.app_cmd
        s.server_health_path = ns.health_path
        s.coverage_source = ns.coverage_source
        s.tests_dir = ns.tests_dir
        if ns.provider:
            s.provider = ns.provider
        if ns.model:
            s.model = ns.model
        if ns.effort:
            s.effort = ns.effort
        s.max_iterations = ns.max_iterations
        s.iteration_timeout_sec = ns.iteration_timeout
        s.total_timeout_sec = ns.total_timeout
        s.fuzz_headers = list(ns.fuzz_header)
        s.fuzz_extra_args = list(ns.fuzz_arg)
        s.fuzz_max_examples = ns.fuzz_examples
        s.fuzz_checks = ns.fuzz_checks
        s.docker_image = ns.docker_image
        s.use_worktree = not ns.no_worktree
        s.enable_fallbacks = not ns.no_fallbacks
        s.strict_gates = not ns.lenient
        s.dry_run = ns.dry_run
        s.push = not ns.no_push
        s.create_pr = not ns.no_pr
    return s.resolve()


def main(argv=None) -> int:
    _load_dotenv(Path.cwd() / ".env")
    ns = build_parser().parse_args(argv)
    for stream in (sys.stdout, sys.stderr):  # tool output may contain non-cp949 glyphs on Windows
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    logging.basicConfig(level=logging.DEBUG if ns.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = settings_from(ns)

    if ns.command == "analyze":
        from .diff_analyzer import DiffAnalyzer
        ctx = DiffAnalyzer(settings.repo_root, settings.base_branch, settings.max_context_tokens).analyze()
        print(ctx.to_prompt())
        print(f"\n--- api_change={ctx.api_change} pinpoints={len(ctx.pinpoints)} ~{ctx.token_estimate} tokens")
        return 0

    from .orchestrator import Orchestrator
    result = Orchestrator(settings).run()
    print(f"\napproved={result.approved} ({result.duration_sec:.0f}s)")
    for g in result.gates:
        print(f"  [{'OK' if g.green else 'XX'}] {g.name:<13} {g.status:<12} required={g.required} {g.detail[:80]}")
    if result.git:
        print(f"  git: {result.git.status} {result.git.commit_sha or ''} {result.git.pr_url or ''} {result.git.detail}")
    if result.error:
        print(f"  error: {result.error}", file=sys.stderr)
    print(f"  report: {settings.report_path}")
    if settings.fix_plan_path.exists():
        print(f"  fix plan: {settings.fix_plan_path}")
    return result.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
