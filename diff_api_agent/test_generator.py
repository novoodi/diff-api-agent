"""Module 4 - Coverage-driven test generator with a self-correction ("Ralph") loop.

1. Run `pytest --cov --cov-report=xml` to get a Cobertura report.
2. Intersect uncovered lines with the lines the diff touched -> coverage gaps.
3. Ask Claude for test files that exercise those gaps.
4. Run the new tests. On failure, feed the pytest output back and ask for a
   corrected version. Stop on success, on `max_iterations`, on the wall-clock
   limit, or when the model reports that the failure is a bug in the source
   (the agent is never allowed to edit production code).
"""
from __future__ import annotations

import logging
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import ClassVar, Dict, List, Optional, Set

from pydantic import BaseModel, Field

from .config import Settings
from .diff_analyzer import DiffContext
from .llm import LLMClient
from .sandbox import CmdResult, CommandRunner

log = logging.getLogger(__name__)

SYSTEM_PROMPT = """You are a senior Python engineer writing pytest unit tests for a backend change.

You get: the git diff with full post-change source of every changed function/class, the project's existing test layout, and a list of COVERAGE GAPS (lines changed in this diff that no existing test executes).

Write tests that execute those gap lines. Rules:
- Only create NEW files under the tests directory you are told about, named test_*.py (e.g. test_<module>_generated.py). NEVER modify or overwrite existing test files, and NEVER touch production code.
- Import the code under test with the same import paths the existing tests use (shown to you). If no tests exist, infer the package from the file paths.
- For FastAPI/Flask apps use the framework's TestClient; do not start network servers.
- Mock external I/O (databases, HTTP, time, randomness). Tests must be deterministic and run offline in < 10s.
- Assert behaviour, not implementation details. Cover happy path, validation errors and edge cases the diff introduces.
- If a previous attempt failed you receive the pytest output. Fix the TESTS. If the failure proves the production code itself is wrong, set `suspected_source_bug` with the evidence and keep the test asserting the CORRECT behaviour (it is allowed to fail).
- Return complete file contents, not fragments. Keep each file self-contained (imports, fixtures).
"""


class TestFile(BaseModel):
    __test__: ClassVar[bool] = False
    path: str = Field(description="Repo-relative path under the tests dir, e.g. tests/test_users_api.py")
    content: str


class TestGenResponse(BaseModel):
    __test__: ClassVar[bool] = False
    files: List[TestFile]
    rationale: str = Field(description="Short note on what the tests cover")
    suspected_source_bug: Optional[str] = Field(
        default=None, description="Evidence that the production code (not the test) is wrong, else null")


@dataclass
class CoverageGap:
    file: str
    uncovered_changed_lines: List[int]
    coverage_pct: float


@dataclass
class TestGenResult:
    __test__: ClassVar[bool] = False
    status: str                            # "passed" | "failed" | "skipped" | "bug_found" | "circuit_open"
    files: List[Path] = field(default_factory=list)
    iterations: int = 0
    gaps_before: List[CoverageGap] = field(default_factory=list)
    gaps_after: List[CoverageGap] = field(default_factory=list)
    last_output: str = ""
    suspected_source_bug: Optional[str] = None
    rationale: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "passed"


class TestGenerator:
    __test__ = False  # keep pytest from collecting this class

    def __init__(self, settings: Settings, llm: LLMClient, runner: CommandRunner, repo_root: Path):
        self.settings = settings
        self.llm = llm
        self.runner = runner
        self.repo_root = Path(repo_root).resolve()
        self._last_coverage_run: Optional[CmdResult] = None

    # ---------------------------------------------------------------- pytest
    def _pytest(self, args: List[str], timeout: int):
        return self.runner.run([sys.executable, "-m", "pytest", *args], timeout=timeout)

    def _coverage_run(self, extra_paths: Optional[List[str]] = None) -> Dict[str, Dict[int, int]]:
        xml_path = self.settings.coverage_xml_path
        if xml_path.exists():
            xml_path.unlink()
        source = self.settings.coverage_source or "."
        args = [f"--cov={source}", f"--cov-report=xml:{xml_path}", "-q", "-p", "no:cacheprovider"]
        if extra_paths:
            args += extra_paths
        res = self._pytest(args, timeout=self.settings.iteration_timeout_sec)
        self._last_coverage_run = res
        if not xml_path.exists():
            log.warning("no coverage.xml produced: %s", res.tail(1500))
            return {}
        return parse_cobertura(xml_path, self.repo_root)

    def gaps(self, ctx: DiffContext, extra_paths: Optional[List[str]] = None) -> List[CoverageGap]:
        hits = self._coverage_run(extra_paths)
        out: List[CoverageGap] = []
        for f in ctx.changed_python_files:
            if f.path.startswith(self.settings.tests_dir.rstrip("/") + "/"):
                continue
            per_line = hits.get(f.path.replace("\\", "/"))
            if per_line is None:
                # file never imported by any test -> everything changed is uncovered
                out.append(CoverageGap(f.path, sorted(f.added_lines), 0.0))
                continue
            uncovered = sorted(l for l in f.added_lines if per_line.get(l, 1) == 0)
            total = len(per_line) or 1
            pct = 100.0 * sum(1 for v in per_line.values() if v > 0) / total
            if uncovered:
                out.append(CoverageGap(f.path, uncovered, round(pct, 1)))
        return out

    # ------------------------------------------------------------------ loop
    def generate(self, ctx: DiffContext) -> TestGenResult:
        s = self.settings
        started = time.monotonic()
        if not ctx.changed_python_files:
            return TestGenResult("skipped", rationale="No changed Python source files")
        existing_tests = self._snapshot_existing_tests()
        gaps_before = self.gaps(ctx)
        if not gaps_before:
            return TestGenResult("skipped", gaps_before=[], rationale="All changed lines already covered")

        baseline_suite_ok = self._last_coverage_run.ok if self._last_coverage_run is not None else True
        before_count = _count_uncovered(gaps_before)
        prev_passing_after: Optional[int] = None

        result = TestGenResult("failed", gaps_before=gaps_before)
        feedback = ""
        written: Set[Path] = set()
        base_prompt = self._user_prompt(ctx, gaps_before)

        for iteration in range(1, s.max_iterations + 1):
            if time.monotonic() - started > s.total_timeout_sec:
                result.status = "circuit_open"
                result.last_output = f"total timeout {s.total_timeout_sec}s exceeded"
                break
            result.iterations = iteration
            log.info("test generation iteration %d/%d", iteration, s.max_iterations)
            resp = self.llm.structured(SYSTEM_PROMPT, base_prompt + feedback, TestGenResponse)
            result.rationale = resp.rationale

            if not resp.files:
                feedback = (
                    f"\n\n## Attempt {iteration} returned no test files.\n"
                    "Return at least one new `test_*.py` file covering the gaps."
                )
                continue

            for tf in resp.files:
                target = self._safe_test_path(tf.path, existing_tests)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(tf.content, encoding="utf-8")
                written.add(target)
            result.files = sorted(written)

            paths = sorted(str(p.resolve().relative_to(self.repo_root)) for p in written)
            run = self._pytest([*paths, "-q", "-x", "--tb=short", "-p", "no:cacheprovider"],
                               timeout=s.iteration_timeout_sec)
            result.last_output = run.tail(8000)
            if not run.ok:
                if resp.suspected_source_bug:
                    result.status = "bug_found"
                    result.suspected_source_bug = resp.suspected_source_bug
                    break
                feedback = (
                    f"\n\n## Attempt {iteration} FAILED. pytest output:\n```\n{run.tail(6000)}\n```\n"
                    "Return the corrected complete files."
                )
                continue

            gaps_after = self.gaps(ctx)
            if baseline_suite_ok and self._last_coverage_run is not None and not self._last_coverage_run.ok:
                result.last_output = self._last_coverage_run.tail(8000)
                feedback = (
                    f"\n\n## Attempt {iteration} REGRESSION: generated tests passed in isolation, "
                    "but running the full test suite failed:\n```\n"
                    f"{self._last_coverage_run.tail(6000)}\n```\n"
                    "Fix the generated test(s) so the full suite passes."
                )
                continue

            after_count = _count_uncovered(gaps_after)
            result.gaps_after = gaps_after
            if after_count == 0:
                result.status = "passed"
                break
            if after_count >= before_count:
                feedback = (
                    f"\n\n## Attempt {iteration} did NOT execute any uncovered changed lines "
                    f"(remaining: {after_count}/{before_count}).\nRemaining gaps:\n{_format_gaps(gaps_after)}\n"
                    "Write tests that actually invoke the changed code paths."
                )
                continue

            if iteration == s.max_iterations or (
                prev_passing_after is not None and after_count >= prev_passing_after
            ):
                result.status = "passed"
                break
            prev_passing_after = after_count
            feedback = (
                f"\n\n## Attempt {iteration} passed and reduced uncovered changed lines "
                f"({before_count} -> {after_count}), but some remain:\n{_format_gaps(gaps_after)}\n"
                "Update the generated test(s) to cover the remaining reachable lines while keeping all tests passing."
            )
        else:
            result.status = "circuit_open"

        return result

    # --------------------------------------------------------------- helpers
    def _snapshot_existing_tests(self) -> Set[Path]:
        tests_root = self.repo_root / self.settings.tests_dir
        if not tests_root.exists():
            return set()
        return {p.resolve() for p in tests_root.rglob("*.py")}

    def _safe_test_path(self, rel: str, existing_tests: Optional[Set[Path]] = None) -> Path:
        tests_root = (self.repo_root / self.settings.tests_dir).resolve()
        candidate = (self.repo_root / rel).resolve()
        if tests_root not in candidate.parents:
            candidate = tests_root / Path(rel).name
        if not candidate.name.startswith("test_") or candidate.suffix != ".py":
            candidate = candidate.with_name(f"test_{candidate.stem}.py")
        if existing_tests and candidate in existing_tests:
            base_stem = candidate.stem
            counter = 1
            while True:
                name = f"{base_stem}_agent.py" if counter == 1 else f"{base_stem}_agent_{counter}.py"
                alt = candidate.with_name(name)
                if alt not in existing_tests:
                    return alt
                counter += 1
        return candidate

    def _existing_tests_summary(self, limit: int = 12) -> str:
        tests_root = self.repo_root / self.settings.tests_dir
        if not tests_root.exists():
            return f"(no `{self.settings.tests_dir}/` directory yet - create it)"
        files = sorted(tests_root.rglob("test_*.py"))[:limit]
        parts = [f"Existing test files under {self.settings.tests_dir}/: " + ", ".join(
            str(p.resolve().relative_to(self.repo_root)) for p in files) or "(none)"]
        conftest = tests_root / "conftest.py"
        if conftest.exists():
            parts.append("### conftest.py\n```python\n" + conftest.read_text(encoding="utf-8", errors="replace")[:4000] + "\n```")
        if files:
            sample = files[0].read_text(encoding="utf-8", errors="replace")
            imports = "\n".join(l for l in sample.splitlines() if l.startswith(("import ", "from ")))[:1500]
            parts.append(f"### Import style from {files[0].name}\n```python\n{imports}\n```")
        return "\n".join(parts)

    def _user_prompt(self, ctx: DiffContext, gaps: List[CoverageGap]) -> str:
        gap_lines = _format_gaps(gaps)
        return (
            f"## Tests directory\n`{self.settings.tests_dir}/`\n\n"
            f"## Existing test layout\n{self._existing_tests_summary()}\n\n"
            f"## Coverage gaps to close\n{gap_lines}\n\n"
            + ctx.to_prompt()
        )


def _count_uncovered(gaps: List[CoverageGap]) -> int:
    return sum(len(g.uncovered_changed_lines) for g in gaps)


def _format_gaps(gaps: List[CoverageGap]) -> str:
    return "\n".join(
        f"- {g.file}: uncovered changed lines {_compress(g.uncovered_changed_lines)} (file coverage {g.coverage_pct}%)"
        for g in gaps
    )


def parse_cobertura(xml_path: Path, repo_root: Path) -> Dict[str, Dict[int, int]]:
    """Return {repo-relative file: {line: hits}} from a Cobertura XML report."""
    tree = ET.parse(xml_path)
    root = tree.getroot()
    sources = [s.text.strip() for s in root.findall("./sources/source") if s.text]
    out: Dict[str, Dict[int, int]] = {}
    for cls in root.iter("class"):
        filename = cls.get("filename", "").replace("\\", "/")
        rel = _relativize(filename, sources, repo_root)
        lines = out.setdefault(rel, {})
        for line in cls.iter("line"):
            try:
                lines[int(line.get("number"))] = int(line.get("hits", "0"))
            except (TypeError, ValueError):
                continue
    return out


def _relativize(filename: str, sources: List[str], repo_root: Path) -> str:
    p = Path(filename)
    if p.is_absolute():
        try:
            return p.resolve().relative_to(repo_root.resolve()).as_posix()
        except ValueError:
            return p.as_posix()
    for src in sources:
        full = Path(src) / filename
        try:
            return full.resolve().relative_to(repo_root.resolve()).as_posix()
        except ValueError:
            continue
    return p.as_posix()


def _compress(lines: List[int]) -> str:
    if not lines:
        return "-"
    ranges, start, prev = [], lines[0], lines[0]
    for l in lines[1:]:
        if l == prev + 1:
            prev = l
            continue
        ranges.append(f"{start}-{prev}" if start != prev else str(start))
        start = prev = l
    ranges.append(f"{start}-{prev}" if start != prev else str(start))
    return ", ".join(ranges)
