"""Module 2 - OpenAPI Spec Sync Engine.

Given the diff context, asks Claude for an RFC 6902 JSON Patch against the
current OpenAPI document (cheaper and far more precise than regenerating the
whole file), applies it, writes the file back in its original format and runs
`openapi-spec-validator`. Validation errors are fed back to the model for a
bounded number of attempts.
"""
from __future__ import annotations

import copy
import io
import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

import jsonpatch
import jsonpointer
from pydantic import BaseModel, Field
from ruamel.yaml import YAML

from .config import Settings
from .diff_analyzer import DiffContext
from .llm import LLMClient, dumps
from .sandbox import CommandRunner

log = logging.getLogger(__name__)

SPEC_CANDIDATES = [
    "openapi.yaml", "openapi.yml", "openapi.json",
    "docs/openapi.yaml", "docs/openapi.yml", "docs/openapi.json",
    "api/openapi.yaml", "api/openapi.json", "spec/openapi.yaml", "spec/openapi.json",
]

SYSTEM_PROMPT = """You are an API documentation engineer keeping an OpenAPI 3.x document in sync with source code.

You receive (1) the current OpenAPI document as JSON and (2) a git diff of a backend change with the full post-change source of every changed function/class.

Decide whether the public HTTP contract changed: endpoint paths, methods, path/query/header parameters, request bodies, response schemas, status codes, auth requirements, deprecations, descriptions that are now wrong.

Return an RFC 6902 JSON Patch that updates ONLY what the diff justifies. Rules:
- Never invent endpoints or fields that the code does not show.
- Prefer `components/schemas` for reusable models (pydantic / dataclass models map 1:1).
- Keep the existing style of the document (naming, description tone, tags).
- Every `path` in the patch is a JSON Pointer; escape `/` in path keys as `~1` (e.g. /paths/~1users~1{id}).
- `value_json` holds the JSON-encoded value for add/replace/test operations. Use the string "null" when an op has no value (remove/move/copy).
- If nothing in the contract changed, return needs_update=false and an empty patch.
"""


class PatchOp(BaseModel):
    op: str = Field(description="add | remove | replace | move | copy | test")
    path: str = Field(description="JSON Pointer target")
    from_: Optional[str] = Field(default=None, alias="from", description="source pointer for move/copy, else null")
    value_json: str = Field(description="JSON-encoded value; \"null\" when not applicable")

    model_config = {"populate_by_name": True}


class SpecPatchResponse(BaseModel):
    needs_update: bool
    summary: str = Field(description="One paragraph, human readable, for the PR body")
    changes: List[str] = Field(description="Bullet list of contract changes detected")
    patch: List[PatchOp]


@dataclass
class SpecSyncResult:
    status: str                    # "updated" | "unchanged" | "skipped" | "failed"
    spec_path: Optional[Path]
    summary: str = ""
    changes: List[str] = field(default_factory=list)
    validator_output: str = ""
    attempts: int = 0

    @property
    def ok(self) -> bool:
        return self.status in ("updated", "unchanged")


def _make_yaml() -> YAML:
    yml = YAML(typ="rt")
    yml.preserve_quotes = True
    yml.width = 100
    return yml


def find_spec(repo_root: Path, explicit: Optional[Path]) -> Optional[Path]:
    if explicit:
        p = explicit if explicit.is_absolute() else repo_root / explicit
        return p.resolve() if p.exists() else None
    for rel in SPEC_CANDIDATES:
        p = repo_root / rel
        if p.exists():
            return p.resolve()
    return None


def load_spec(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".json":
        return json.loads(text)
    loaded = _make_yaml().load(text)
    return {} if loaded is None else loaded


def dump_spec(path: Path, doc: dict) -> None:
    if path.suffix == ".json":
        path.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    else:
        buf = io.StringIO()
        _make_yaml().dump(doc, buf)
        path.write_text(buf.getvalue(), encoding="utf-8")


def to_jsonpatch(ops: List[PatchOp]) -> List[dict]:
    out = []
    for op in ops:
        entry: dict = {"op": op.op, "path": op.path}
        if op.op in ("add", "replace", "test"):
            entry["value"] = json.loads(op.value_json)
        if op.op in ("move", "copy"):
            if not op.from_:
                raise ValueError(f"{op.op} requires 'from'")
            entry["from"] = op.from_
        out.append(entry)
    return out


class SpecSyncEngine:
    def __init__(self, settings: Settings, llm: LLMClient, runner: CommandRunner, repo_root: Path):
        self.settings = settings
        self.llm = llm
        self.runner = runner
        self.repo_root = Path(repo_root).resolve()

    def validate(self, spec_path: Path):
        return self.runner.run([str(_venv_bin("openapi-spec-validator")), str(spec_path)], timeout=120)

    def sync(self, ctx: DiffContext) -> SpecSyncResult:
        spec_path = find_spec(self.repo_root, self.settings.openapi_path)
        if spec_path is None:
            return SpecSyncResult("skipped", None, summary="No OpenAPI document found")
        if not ctx.api_change:
            res = self.validate(spec_path)
            status = "unchanged" if res.ok else "failed"
            summary = "No route/schema files changed" if res.ok else "Existing OpenAPI document is invalid"
            return SpecSyncResult(status, spec_path, summary=summary, validator_output=res.tail(2000))

        original_text = spec_path.read_text(encoding="utf-8")
        original = load_spec(spec_path)
        user = (
            "## Current OpenAPI document\n```json\n" + dumps(original) + "\n```\n\n"
            + ctx.to_prompt()
        )
        feedback = ""
        result = SpecSyncResult("failed", spec_path)
        for attempt in range(1, self.settings.spec_fix_attempts + 1):
            result.attempts = attempt
            resp = self.llm.structured(SYSTEM_PROMPT, user + feedback, SpecPatchResponse)
            if not resp.needs_update:
                res = self.validate(spec_path)
                status = "unchanged" if res.ok else "failed"
                return SpecSyncResult(status, spec_path, resp.summary, resp.changes,
                                      res.tail(2000), attempt)
            try:
                patched = jsonpatch.apply_patch(copy.deepcopy(original), to_jsonpatch(resp.patch), in_place=True)
            except (jsonpatch.JsonPatchException, jsonpointer.JsonPointerException, ValueError, json.JSONDecodeError) as exc:
                feedback = f"\n\n## Previous attempt failed to apply\n{exc}\nFix the patch pointers/values."
                log.warning("patch apply failed (attempt %d): %s", attempt, exc)
                continue

            dump_spec(spec_path, patched)
            res = self.validate(spec_path)
            result.summary, result.changes, result.validator_output = resp.summary, resp.changes, res.tail(3000)
            if res.ok:
                result.status = "updated"
                return result
            log.warning("openapi-spec-validator failed (attempt %d)", attempt)
            feedback = ("\n\n## Previous patch produced an INVALID document. Validator output:\n```\n"
                        + res.tail(3000) + "\n```\nReturn a corrected full patch against the ORIGINAL document.")
            spec_path.write_text(original_text, encoding="utf-8")  # restore byte-for-byte before retry
        return result


def _venv_bin(name: str) -> Path:
    """Resolve a console script next to the running interpreter (works in venvs)."""
    import sys
    bindir = Path(sys.executable).parent
    for cand in (bindir / f"{name}.exe", bindir / name):
        if cand.exists():
            return cand
    return Path(name)
