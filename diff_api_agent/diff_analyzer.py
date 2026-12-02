"""Module 1 - Git Diff Analyzer.

Runs `git diff <base>...HEAD`, maps changed hunks to the enclosing Python
function/class via the AST ("pinpoints"), and decides whether the change
touches API routing code. The result is a compact `DiffContext` that stays
inside the configured token budget instead of shipping the whole repo.
"""
from __future__ import annotations

import ast
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from .llm import estimate_tokens

ROUTE_PATTERNS = [
    r"@\w+\.(get|post|put|patch|delete|head|options|route|api_route)\(",  # FastAPI / Flask
    r"\bAPIRouter\(",
    r"\binclude_router\(",
    r"\bapp\.add_api_route\(",
    r"\burlpatterns\b",                      # Django
    r"\bpath\(\s*['\"]",                     # Django path()
    r"\bre_path\(",
    r"\bclass\s+\w+\((APIView|ViewSet|GenericAPIView|ModelViewSet)",  # DRF
    r"\brouter\.register\(",
    r"\badd_route\(",                        # aiohttp / sanic style
    r"\bresponse_model\s*=",
    r"\bBaseModel\b",                        # pydantic schemas feed request/response shapes
]
ROUTE_PATH_HINTS = ("route", "router", "controller", "api", "endpoint", "view", "schema", "handler")
_ROUTE_RE = re.compile("|".join(ROUTE_PATTERNS))
_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


@dataclass
class Pinpoint:
    file: str
    qualname: str
    kind: str            # "function" | "class" | "module"
    start_line: int
    end_line: int
    source: str
    changed_lines: List[int]

    def header(self) -> str:
        return f"{self.file}::{self.qualname} (lines {self.start_line}-{self.end_line})"


@dataclass
class FileChange:
    path: str
    status: str                      # A / M / D / R
    added_lines: List[int] = field(default_factory=list)   # new-file line numbers
    hunks: List[str] = field(default_factory=list)
    is_python: bool = False
    is_route_file: bool = False

    @property
    def diff_text(self) -> str:
        return "\n".join(self.hunks)


@dataclass
class DiffContext:
    base: str
    head: str
    files: List[FileChange]
    pinpoints: List[Pinpoint]
    api_change: bool
    token_estimate: int
    truncated_sources: bool = False  # True when sources were dropped to fit the budget

    @property
    def changed_python_files(self) -> List[FileChange]:
        return [f for f in self.files if f.is_python and f.status != "D"]

    def to_prompt(self) -> str:
        parts = [f"# Git diff {self.base}...{self.head}", ""]
        parts.append("## Changed files")
        for f in self.files:
            flag = " [API/route file]" if f.is_route_file else ""
            parts.append(f"- {f.status} {f.path}{flag}")
        parts.append("")
        parts.append("## Unified diff (changed hunks only)")
        for f in self.files:
            if f.hunks:
                parts.append(f"### {f.path}")
                parts.append("```diff")
                parts.append(f.diff_text)
                parts.append("```")
        if self.pinpoints and not self.truncated_sources:
            parts.append("")
            parts.append("## Full source of changed functions/classes (post-change)")
            for p in self.pinpoints:
                parts.append(f"### {p.header()}")
                parts.append("```python")
                parts.append(p.source)
                parts.append("```")
        elif self.truncated_sources:
            parts.append("")
            parts.append("(Function sources omitted to respect the token budget; rely on the diff.)")
        return "\n".join(parts)


class DiffAnalyzer:
    def __init__(self, repo_root: Path, base_branch: str, max_context_tokens: int = 100_000):
        self.repo_root = Path(repo_root).resolve()
        self.base = base_branch
        self.max_tokens = max_context_tokens

    # ------------------------------------------------------------ git helpers
    def _git(self, *args: str) -> str:
        proc = subprocess.run(["git", *args], cwd=self.repo_root, capture_output=True,
                              text=True, encoding="utf-8", errors="replace")
        if proc.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
        return proc.stdout

    def _merge_base_ref(self) -> str:
        """Prefer `base...HEAD` (merge-base) and fall back to plain `base` if needed."""
        for candidate in (self.base, f"origin/{self.base}"):
            probe = subprocess.run(["git", "rev-parse", "--verify", "-q", candidate],
                                   cwd=self.repo_root, capture_output=True, text=True)
            if probe.returncode == 0:
                return candidate
        raise RuntimeError(f"base branch '{self.base}' not found (tried origin/{self.base} too)")

    def head_sha(self) -> str:
        return self._git("rev-parse", "--short", "HEAD").strip()

    # ---------------------------------------------------------------- analyse
    def analyze(self) -> DiffContext:
        base_ref = self._merge_base_ref()
        range_spec = f"{base_ref}...HEAD"
        name_status = self._git("diff", "--name-status", "-M", range_spec)
        files = self._parse_name_status(name_status)
        if not files:
            return DiffContext(self.base, self.head_sha(), [], [], False, 0)

        raw_diff = self._git("diff", "--unified=3", "-M", range_spec, "--", *[f.path for f in files])
        self._attach_hunks(files, raw_diff)

        for f in files:
            f.is_python = f.path.endswith(".py")
            f.is_route_file = self._looks_like_route_file(f)

        pinpoints = self._collect_pinpoints(files)
        api_change = any(f.is_route_file for f in files)

        ctx = DiffContext(self.base, self.head_sha(), files, pinpoints, api_change, 0)
        ctx.token_estimate = estimate_tokens(ctx.to_prompt())
        if ctx.token_estimate > self.max_tokens:
            ctx.truncated_sources = True
            ctx.token_estimate = estimate_tokens(ctx.to_prompt())
        if ctx.token_estimate > self.max_tokens:
            raise RuntimeError(
                f"diff alone is ~{ctx.token_estimate} tokens, above the {self.max_tokens} budget. "
                "Split the PR or raise --max-context-tokens."
            )
        return ctx

    # ---------------------------------------------------------------- parsing
    @staticmethod
    def _parse_name_status(text: str) -> List[FileChange]:
        files: List[FileChange] = []
        for line in text.splitlines():
            if not line.strip():
                continue
            parts = line.split("\t")
            status = parts[0][0]
            path = parts[-1]  # for renames, take the new path
            files.append(FileChange(path=path, status=status))
        return files

    @staticmethod
    def _attach_hunks(files: List[FileChange], raw_diff: str) -> None:
        by_path: Dict[str, FileChange] = {f.path: f for f in files}
        current: Optional[FileChange] = None
        new_line = 0
        hunk_lines: List[str] = []

        def flush() -> None:
            if current is not None and hunk_lines:
                current.hunks.append("\n".join(hunk_lines))

        for line in raw_diff.splitlines():
            if line.startswith("diff --git"):
                flush()
                hunk_lines = []
                current = None
                m = re.search(r" b/(.+)$", line)
                if m:
                    current = by_path.get(m.group(1))
                continue
            if current is None:
                continue
            if line.startswith("@@"):
                flush()
                hunk_lines = [line]
                m = _HUNK_RE.match(line)
                new_line = int(m.group(3)) if m else 0
                continue
            if not hunk_lines:
                continue  # file header lines (---, +++, index)
            hunk_lines.append(line)
            if line.startswith("+"):
                current.added_lines.append(new_line)
                new_line += 1
            elif line.startswith("-"):
                pass
            elif line.startswith("\\"):
                pass
            else:
                new_line += 1
        flush()

    def _looks_like_route_file(self, f: FileChange) -> bool:
        lowered = f.path.lower()
        if any(h in lowered for h in ROUTE_PATH_HINTS):
            return True
        if f.path.lower().endswith(("openapi.yaml", "openapi.yml", "openapi.json")):
            return True
        if f.is_python and f.status != "D":
            try:
                src = (self.repo_root / f.path).read_text(encoding="utf-8", errors="replace")
            except OSError:
                return False
            return bool(_ROUTE_RE.search(src))
        return False

    def _collect_pinpoints(self, files: List[FileChange]) -> List[Pinpoint]:
        pins: List[Pinpoint] = []
        for f in files:
            if not f.is_python or f.status == "D" or not f.added_lines:
                continue
            path = self.repo_root / f.path
            try:
                src = path.read_text(encoding="utf-8", errors="replace")
                tree = ast.parse(src)
            except (OSError, SyntaxError):
                continue
            pins.extend(pinpoints_for(src, tree, f.path, set(f.added_lines)))
        return pins


def pinpoints_for(src: str, tree: ast.Module, rel_path: str, changed: Set[int]) -> List[Pinpoint]:
    """Return the innermost def/class that encloses each changed line (deduplicated)."""
    lines = src.splitlines()
    found: Dict[Tuple[int, int], Pinpoint] = {}

    def visit(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                start = min([child.lineno] + [d.lineno for d in child.decorator_list])
                end = getattr(child, "end_lineno", child.lineno)
                qual = f"{prefix}{child.name}"
                hit = sorted(l for l in changed if start <= l <= end)
                if hit:
                    # recurse first so inner functions win over their class
                    before = len(found)
                    visit(child, qual + ".")
                    inner_added = len(found) > before
                    if not inner_added or isinstance(child, ast.ClassDef) and _class_body_changed(child, hit):
                        key = (start, end)
                        if key not in found:
                            found[key] = Pinpoint(
                                file=rel_path, qualname=qual,
                                kind="class" if isinstance(child, ast.ClassDef) else "function",
                                start_line=start, end_line=end,
                                source="\n".join(lines[start - 1:end]), changed_lines=hit,
                            )
            else:
                visit(child, prefix)

    visit(tree, "")

    # module-level changes (imports, constants, app = FastAPI()) outside any def/class
    covered = set()
    for p in found.values():
        covered.update(range(p.start_line, p.end_line + 1))
    stray = sorted(l for l in changed
                   if l not in covered and 0 < l <= len(lines) and lines[l - 1].strip())
    if stray:
        lo, hi = max(1, min(stray) - 3), min(len(lines), max(stray) + 3)
        found[(0, 0)] = Pinpoint(rel_path, "<module>", "module", lo, hi,
                                 "\n".join(lines[lo - 1:hi]), stray)
    return sorted(found.values(), key=lambda p: p.start_line)


def _class_body_changed(cls: ast.ClassDef, hit: List[int]) -> bool:
    """True when a changed line in a class is not inside one of its methods."""
    method_ranges = [(m.lineno, getattr(m, "end_lineno", m.lineno)) for m in cls.body
                     if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))]
    return any(not any(a <= l <= b for a, b in method_ranges) for l in hit)
