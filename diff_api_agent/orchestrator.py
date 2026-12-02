"""Module 5a - Pipeline Orchestrator.

Diff -> Spec sync -> Contract fuzz -> Test generation -> Gate -> Git bot.
Every stage returns a result object; the gate approves only when every
*required* gate returned exit code 0. Everything observable is written to
`.agent_work/agent_report.md` and failures/repro commands to `fix_plan.md`.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

from .config import Settings
from .contract_fuzzer import ContractFuzzer, FuzzResult
from .diff_analyzer import DiffAnalyzer, DiffContext
from .git_bot import GitBot, GitResult
from .llm import LLMClient
from .sandbox import CommandRunner, GitWorktree
from .spec_sync import SpecSyncEngine, SpecSyncResult
from .test_generator import TestGenResult, TestGenerator

log = logging.getLogger(__name__)


@dataclass
class Gate:
    name: str
    status: str          # passed | failed | skipped | error | ...
    required: bool
    detail: str = ""

    @property
    def green(self) -> bool:
        if self.status in ("passed", "updated", "unchanged"):
            return True
        return self.status == "skipped" and not self.required


@dataclass
class PipelineResult:
    approved: bool
    gates: List[Gate]
    diff: Optional[DiffContext] = None
    spec: Optional[SpecSyncResult] = None
    fuzz: Optional[FuzzResult] = None
    tests: Optional[TestGenResult] = None
    git: Optional[GitResult] = None
    duration_sec: float = 0.0
    error: Optional[str] = None
    changed_files: List[Path] = field(default_factory=list)

    @property
    def exit_code(self) -> int:
        return 0 if self.approved and not self.error else 1


class Orchestrator:
    def __init__(self, settings: Settings, llm: Optional[LLMClient] = None):
        self.settings = settings.resolve()
        self.llm = llm or LLMClient(settings)

    # ---------------------------------------------------------------- stages
    def run(self) -> PipelineResult:
        s = self.settings
        started = time.monotonic()
        gates: List[Gate] = []
        result = PipelineResult(False, gates)

        branch = _current_branch(s.repo_root)
        synced = False
        with GitWorktree(s.repo_root, enabled=s.use_worktree) as wt:
            work_root = wt.path
            runner = CommandRunner(work_root, docker_image=s.docker_image)
            try:
                # 1. diff
                ctx = DiffAnalyzer(work_root, s.base_branch, s.max_context_tokens).analyze()
                result.diff = ctx
                if not ctx.files:
                    result.approved = True
                    gates.append(Gate("diff", "skipped", False, "no changes against base"))
                    self._write_report(result)
                    return result
                log.info("diff: %d files, %d pinpoints, api_change=%s, ~%d tokens",
                         len(ctx.files), len(ctx.pinpoints), ctx.api_change, ctx.token_estimate)

                # 2. spec
                spec = SpecSyncEngine(s, self.llm, runner, work_root).sync(ctx)
                result.spec = spec
                gates.append(Gate("openapi", spec.status, required=ctx.api_change, detail=spec.summary))
                if spec.spec_path and spec.status == "updated":
                    result.changed_files.append(spec.spec_path)

                # 3. fuzz (only meaningful when the contract changed)
                if ctx.api_change and spec.ok:
                    fuzz = ContractFuzzer(s, runner, work_root).run(spec.spec_path)
                else:
                    fuzz = FuzzResult("skipped", "no API contract change")
                result.fuzz = fuzz
                gates.append(Gate("schemathesis", fuzz.status,
                                  required=ctx.api_change and s.strict_gates, detail=fuzz.summary))

                # 4. tests
                tests = TestGenerator(s, self.llm, runner, work_root).generate(ctx)
                result.tests = tests
                gates.append(Gate("pytest", tests.status, required=bool(ctx.changed_python_files),
                                  detail=tests.rationale or tests.last_output[-300:]))
                result.changed_files.extend(tests.files)

                # 5. gate
                result.approved = all(g.green for g in gates)
                self._write_fix_plan(result)
                self._write_report(result)

                # 6. git (atomic commit) - only when approved
                if result.approved and result.changed_files:
                    title, body = self._commit_message(result)
                    bot = GitBot(s, work_root, branch=branch)
                    git = bot.commit_and_push([p for p in result.changed_files], title, body)
                    result.git = git
                    if wt.path != s.repo_root and git.status in ("committed", "pushed", "pr_created", "pr_updated"):
                        # move the developer's branch to the new commit and sync their checkout
                        self._sync_main_checkout(wt.path, branch, result.changed_files)
                        synced = True
                    self._write_report(result)
                elif result.approved:
                    result.git = GitResult("nothing", detail="pipeline approved, no files produced")
            except Exception as exc:  # noqa: BLE001 - report anything, never crash silently
                log.exception("pipeline error")
                result.error = f"{type(exc).__name__}: {exc}"
                result.approved = False
                try:
                    self._write_report(result)
                except Exception:
                    pass
            finally:
                # leave approved dry-run outputs in the developer's checkout; failed runs never dirty it
                if wt.path != s.repo_root and result.approved and s.dry_run and result.changed_files and not synced:
                    self._copy_back(wt.path, result.changed_files)
        result.duration_sec = time.monotonic() - started
        return result

    # --------------------------------------------------------------- helpers
    def _sync_main_checkout(self, worktree_path: Path, branch: str, files: List[Path]) -> None:
        """The worktree is detached: point the PR branch at the new commit, then
        copy the files and refresh only their index entries so `git status` is clean."""
        import subprocess
        sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=worktree_path,
                             capture_output=True, text=True).stdout.strip()
        if not branch or branch == "HEAD" or not sha:
            return
        root = self.settings.repo_root
        subprocess.run(["git", "update-ref", f"refs/heads/{branch}", sha], cwd=root, capture_output=True)
        rels = self._copy_back(worktree_path, files)
        if rels:
            subprocess.run(["git", "reset", "-q", "HEAD", "--", *rels], cwd=root, capture_output=True)

    def _copy_back(self, src_root: Path, files: List[Path]) -> List[str]:
        import shutil
        src_root = Path(src_root).resolve()
        rels: List[str] = []
        for f in files:
            f = Path(f).resolve()
            try:
                rel = f.relative_to(src_root)
            except ValueError:
                continue
            dst = self.settings.repo_root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            if f.exists():
                shutil.copy2(f, dst)
                rels.append(rel.as_posix())
        return rels

    def _commit_message(self, r: PipelineResult):
        title = "chore(agent): sync OpenAPI spec and add generated tests"
        lines = ["Automated by diff-api-agent.", ""]
        if r.spec and r.spec.status == "updated":
            lines.append(f"OpenAPI: {r.spec.summary}")
            lines += [f"  - {c}" for c in r.spec.changes]
        if r.fuzz:
            lines.append(f"Schemathesis: {r.fuzz.status} - {r.fuzz.summary}")
        if r.tests:
            lines.append(f"pytest: {r.tests.status} after {r.tests.iterations} iteration(s)")
            lines += [f"  - {p.name}" for p in r.tests.files]
        lines.append("")
        lines.append("Gates: " + ", ".join(f"{g.name}={g.status}" for g in r.gates))
        return title, "\n".join(lines)

    def _write_fix_plan(self, r: PipelineResult) -> None:
        s = self.settings
        sections = [f"# fix_plan.md\n\nGenerated {_now()} by diff-api-agent.\n"]
        has_items = False
        if r.spec and r.spec.status == "failed":
            has_items = True
            sections.append("## OpenAPI validation failed\n```\n" + r.spec.validator_output + "\n```\n")
        if r.fuzz and r.fuzz.status in ("failed", "error"):
            has_items = True
            sections.append(f"## Schemathesis: {r.fuzz.status}\n{r.fuzz.summary}\n")
            if r.fuzz.failures:
                sections.append("### Failures\n" + "\n".join(f"- {f}" for f in r.fuzz.failures) + "\n")
            if r.fuzz.curl_repros:
                sections.append("### Reproduce\n```bash\n" + "\n".join(r.fuzz.curl_repros) + "\n```\n")
            sections.append("### schemathesis output (tail)\n```\n" + r.fuzz.raw_tail + "\n```\n")
            if r.fuzz.server_log_tail:
                sections.append("### server log (tail)\n```\n" + r.fuzz.server_log_tail + "\n```\n")
        if r.tests and r.tests.status not in ("passed", "skipped"):
            has_items = True
            sections.append(f"## pytest self-correction: {r.tests.status} after {r.tests.iterations} iteration(s)\n")
            if r.tests.suspected_source_bug:
                sections.append("### Suspected bug in production code\n" + r.tests.suspected_source_bug + "\n")
            sections.append("### last pytest output\n```\n" + r.tests.last_output + "\n```\n")
        if has_items:
            s.fix_plan_path.write_text("\n".join(sections), encoding="utf-8")
        elif s.fix_plan_path.exists():
            s.fix_plan_path.unlink()

    def _write_report(self, r: PipelineResult) -> None:
        s = self.settings
        out = [f"# diff-api-agent report\n", f"- time: {_now()}", f"- repo: {s.repo_root}",
               f"- base: {s.base_branch}", f"- provider: {s.resolved_provider}",
               f"- model: {s.resolved_model} (effort={s.effort})",
               f"- approved: **{r.approved}**"]
        if r.error:
            out.append(f"- error: `{r.error}`")
        out.append("\n## Gates\n| gate | status | required | detail |\n|---|---|---|---|")
        for g in r.gates:
            out.append(f"| {g.name} | {g.status} | {g.required} | {g.detail.replace('|', '/')[:120]} |")
        if r.diff:
            out.append(f"\n## Diff\n- files: {len(r.diff.files)}\n- pinpoints: {len(r.diff.pinpoints)}"
                       f"\n- api_change: {r.diff.api_change}\n- context tokens (est.): {r.diff.token_estimate}")
            out += [f"  - {p.header()}" for p in r.diff.pinpoints]
        if r.spec:
            out.append(f"\n## OpenAPI\n- status: {r.spec.status}\n- file: {r.spec.spec_path}\n- {r.spec.summary}")
            out += [f"  - {c}" for c in r.spec.changes]
        if r.fuzz:
            out.append(f"\n## Schemathesis\n- status: {r.fuzz.status}\n- {r.fuzz.summary}")
        if r.tests:
            out.append(f"\n## Tests\n- status: {r.tests.status}\n- iterations: {r.tests.iterations}")
            out += [f"- file: {p}" for p in r.tests.files]
            if r.tests.gaps_before:
                out.append("- gaps before: " + "; ".join(f"{g.file} {len(g.uncovered_changed_lines)} lines" for g in r.tests.gaps_before))
            if r.tests.status == "passed":
                out.append("- gaps after: " + ("; ".join(f"{g.file} {len(g.uncovered_changed_lines)} lines" for g in r.tests.gaps_after) or "none"))
        if r.git:
            out.append(f"\n## Git\n- status: {r.git.status}\n- commit: {r.git.commit_sha}\n- pr: {r.git.pr_url}\n- {r.git.detail}")
        u = self.llm.usage
        out.append(f"\n## LLM usage\n- calls: {u.calls}\n- input tokens: {u.input_tokens} (cache read {u.cache_read}, cache write {u.cache_write})\n- output tokens: {u.output_tokens}")
        s.report_path.write_text("\n".join(out) + "\n", encoding="utf-8")


def _current_branch(repo_root: Path) -> str:
    import subprocess
    proc = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=repo_root,
                          capture_output=True, text=True)
    return proc.stdout.strip() if proc.returncode == 0 else "HEAD"


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")
