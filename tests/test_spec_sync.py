import json
from pathlib import Path

import jsonpatch
import pytest
from pydantic import BaseModel

from diff_api_agent.config import Settings
from diff_api_agent.diff_analyzer import DiffContext, FileChange
from diff_api_agent.llm import _strict_schema
from diff_api_agent.sandbox import CmdResult
from diff_api_agent.spec_sync import (
    PatchOp,
    SpecPatchResponse,
    SpecSyncEngine,
    _venv_bin,
    dump_spec,
    find_spec,
    load_spec,
    to_jsonpatch,
)


def test_to_jsonpatch_decodes_values_and_applies():
    ops = [
        PatchOp(op="add", path="/paths/~1users/get/summary", value_json=json.dumps("List users")),
        PatchOp(op="remove", path="/paths/~1legacy", value_json="null"),
        PatchOp(op="move", path="/components/schemas/B", **{"from": "/components/schemas/A"}, value_json="null"),
    ]
    patch = to_jsonpatch(ops)
    assert patch[0] == {"op": "add", "path": "/paths/~1users/get/summary", "value": "List users"}
    assert patch[1] == {"op": "remove", "path": "/paths/~1legacy"}
    assert patch[2] == {"op": "move", "path": "/components/schemas/B", "from": "/components/schemas/A"}

    doc = {"paths": {"/users": {"get": {}}, "/legacy": {}}, "components": {"schemas": {"A": {"type": "object"}}}}
    out = jsonpatch.apply_patch(doc, patch)
    assert out["paths"]["/users"]["get"]["summary"] == "List users"
    assert "/legacy" not in out["paths"]
    assert out["components"]["schemas"] == {"B": {"type": "object"}}


def test_move_without_from_is_rejected():
    with pytest.raises(ValueError):
        to_jsonpatch([PatchOp(op="move", path="/x", value_json="null")])


def test_spec_patch_response_parses_llm_json():
    raw = json.dumps({
        "needs_update": True, "summary": "s", "changes": ["c"],
        "patch": [{"op": "replace", "path": "/info/version", "from": None, "value_json": "\"2.0.0\""}],
    })
    resp = SpecPatchResponse.model_validate_json(raw)
    assert resp.patch[0].from_ is None
    assert json.loads(resp.patch[0].value_json) == "2.0.0"


def test_strict_schema_marks_objects_closed():
    class Inner(BaseModel):
        a: int

    class Outer(BaseModel):
        items: list[Inner]
        name: str = "x"

    schema = _strict_schema(Outer.model_json_schema())
    assert schema["additionalProperties"] is False
    assert schema["required"] == ["items", "name"]
    inner = schema["$defs"]["Inner"]
    assert inner["additionalProperties"] is False and inner["required"] == ["a"]
    assert "default" not in schema["properties"]["name"]


def test_find_load_dump_roundtrip(tmp_path: Path):
    assert find_spec(tmp_path, None) is None
    (tmp_path / "docs").mkdir()
    spec = tmp_path / "docs" / "openapi.yaml"
    dump_spec(spec, {"openapi": "3.0.3", "info": {"title": "t", "version": "1"}, "paths": {}})
    assert find_spec(tmp_path, None) == spec
    assert load_spec(spec)["info"]["title"] == "t"
    j = tmp_path / "openapi.json"
    dump_spec(j, {"openapi": "3.0.3"})
    assert load_spec(j) == {"openapi": "3.0.3"}

    # explicit relative / absolute / missing
    assert find_spec(tmp_path, Path("docs/openapi.yaml")) == spec
    assert find_spec(tmp_path, j.resolve()) == j.resolve()
    assert find_spec(tmp_path, Path("missing.yaml")) is None


def test_venv_bin_resolves_or_falls_back():
    assert _venv_bin("python").name.startswith("python")
    assert _venv_bin("definitely-missing-tool-xyz") == Path("definitely-missing-tool-xyz")


class _FakeSpecLLM:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = 0
        self.prompts = []

    def structured(self, system: str, user: str, model_cls, retries: int = 2):
        self.prompts.append(user)
        resp = self._responses[min(self.calls, len(self._responses) - 1)]
        self.calls += 1
        return resp


def _api_ctx(api_change: bool = True) -> DiffContext:
    return DiffContext(
        "main",
        "abc",
        [FileChange("app/routes.py", "M", added_lines=[1], is_python=True, is_route_file=api_change)],
        [],
        api_change,
        10,
    )


def test_spec_sync_skipped_and_unchanged_branches(tmp_path: Path, monkeypatch):
    s = Settings(repo_root=tmp_path, work_dir=tmp_path / ".w").resolve()
    llm = _FakeSpecLLM([])
    eng = SpecSyncEngine(s, llm=llm, runner=None, repo_root=tmp_path)  # type: ignore[arg-type]

    # no spec -> skipped
    res_skip = eng.sync(_api_ctx(True))
    assert res_skip.status == "skipped" and res_skip.ok is False

    spec = tmp_path / "openapi.yaml"
    dump_spec(spec, {"openapi": "3.1.0", "info": {"title": "T", "version": "1.0.0"}, "paths": {}})

    # api_change=False + valid spec -> unchanged without calling LLM
    monkeypatch.setattr(eng, "validate", lambda p: CmdResult("val", 0, "OK", "", 0.01))
    res_unch = eng.sync(_api_ctx(False))
    assert res_unch.status == "unchanged" and res_unch.ok is True
    assert llm.calls == 0

    # api_change=False + invalid spec -> failed (Option A fix)
    monkeypatch.setattr(eng, "validate", lambda p: CmdResult("val", 1, "", "invalid schema", 0.01))
    res_bad = eng.sync(_api_ctx(False))
    assert res_bad.status == "failed" and res_bad.ok is False

    # api_change=True, LLM says needs_update=False, valid vs invalid spec
    llm_no = _FakeSpecLLM([SpecPatchResponse(needs_update=False, summary="no change", changes=[], patch=[])])
    eng2 = SpecSyncEngine(s, llm=llm_no, runner=None, repo_root=tmp_path)  # type: ignore[arg-type]
    monkeypatch.setattr(eng2, "validate", lambda p: CmdResult("val", 0, "OK", "", 0.01))
    assert eng2.sync(_api_ctx(True)).status == "unchanged"
    monkeypatch.setattr(eng2, "validate", lambda p: CmdResult("val", 1, "", "broken", 0.01))
    assert eng2.sync(_api_ctx(True)).status == "failed"


def test_spec_sync_retries_patch_error_and_invalid_spec_restores_original(tmp_path: Path, monkeypatch):
    spec = tmp_path / "openapi.yaml"
    original_doc = {"openapi": "3.1.0", "info": {"title": "T", "version": "1.0.0"}, "paths": {}}
    dump_spec(spec, original_doc)

    # Attempt 1: bad JSON pointer; Attempt 2: valid patch, validator fails; Attempt 3: valid patch + validator ok
    responses = [
        SpecPatchResponse(
            needs_update=True,
            summary="bad ptr",
            changes=["bad"],
            patch=[PatchOp(op="replace", path="/nonexistent/key", value_json='"x"')],
        ),
        SpecPatchResponse(
            needs_update=True,
            summary="invalid spec",
            changes=["bad spec"],
            patch=[PatchOp(op="replace", path="/info/version", value_json='"1.1.0"')],
        ),
        SpecPatchResponse(
            needs_update=True,
            summary="valid spec",
            changes=["bump version"],
            patch=[PatchOp(op="replace", path="/info/version", value_json='"1.2.0"')],
        ),
    ]
    s = Settings(repo_root=tmp_path, work_dir=tmp_path / ".w", spec_fix_attempts=3).resolve()
    llm = _FakeSpecLLM(responses)
    eng = SpecSyncEngine(s, llm=llm, runner=None, repo_root=tmp_path)  # type: ignore[arg-type]

    val_results = iter([
        CmdResult("val", 1, "", "ValidationError: bad", 0.01),
        CmdResult("val", 0, "OK", "", 0.01),
    ])
    monkeypatch.setattr(eng, "validate", lambda p: next(val_results))

    res = eng.sync(_api_ctx(True))
    assert res.status == "updated" and res.ok is True
    assert res.attempts == 3
    assert "failed to apply" in llm.prompts[1]
    assert "INVALID document" in llm.prompts[2]
    assert load_spec(spec)["info"]["version"] == "1.2.0"

    # Exhausting retries restores original document
    dump_spec(spec, original_doc)
    s2 = Settings(repo_root=tmp_path, work_dir=tmp_path / ".w", spec_fix_attempts=2).resolve()
    llm_fail = _FakeSpecLLM([responses[1], responses[1]])
    eng_fail = SpecSyncEngine(s2, llm=llm_fail, runner=None, repo_root=tmp_path)  # type: ignore[arg-type]
    monkeypatch.setattr(eng_fail, "validate", lambda p: CmdResult("val", 1, "", "still invalid", 0.01))

    res_fail = eng_fail.sync(_api_ctx(True))
    assert res_fail.status == "failed"
    assert res_fail.attempts == 2
    assert load_spec(spec) == original_doc


def test_spec_sync_preserves_yaml_comments_quotes_and_restores_byte_exact(tmp_path: Path, monkeypatch):
    spec = tmp_path / "openapi.yaml"
    original_text = (
        "# Public API specification\n"
        "openapi: '3.1.0'\n"
        "info:\n"
        "  title: \"Orders API\"  # human title\n"
        "  version: '1.0.0'\n"
        "paths:\n"
        "  /orders:\n"
        "    get:\n"
        "      summary: List orders\n"
        "      responses:\n"
        "        '200':\n"
        "          description: OK\n"
    )
    spec.write_text(original_text, encoding="utf-8")

    s = Settings(repo_root=tmp_path, work_dir=tmp_path / ".w", spec_fix_attempts=2).resolve()
    llm_ok = _FakeSpecLLM([
        SpecPatchResponse(
            needs_update=True,
            summary="Add /health",
            changes=["Added GET /health"],
            patch=[
                PatchOp(
                    op="add",
                    path="/paths/~1health",
                    value_json=json.dumps({
                        "get": {"summary": "Health check", "responses": {"200": {"description": "OK"}}}
                    }),
                )
            ],
        )
    ])
    eng = SpecSyncEngine(s, llm=llm_ok, runner=None, repo_root=tmp_path)  # type: ignore[arg-type]
    monkeypatch.setattr(eng, "validate", lambda p: CmdResult("val", 0, "OK", "", 0.01))

    res = eng.sync(_api_ctx(True))
    assert res.status == "updated"
    updated_text = spec.read_text(encoding="utf-8")
    assert "# Public API specification" in updated_text
    assert "# human title" in updated_text
    assert "openapi: '3.1.0'" in updated_text
    assert "/health" in load_spec(spec)["paths"]

    # Validation failure restores exact original text byte-for-byte
    spec.write_text(original_text, encoding="utf-8")
    llm_bad = _FakeSpecLLM([
        SpecPatchResponse(
            needs_update=True,
            summary="Bad change",
            changes=["bump"],
            patch=[PatchOp(op="replace", path="/info/version", value_json='"2.0.0"')],
        )
    ])
    eng_bad = SpecSyncEngine(s, llm=llm_bad, runner=None, repo_root=tmp_path)  # type: ignore[arg-type]
    monkeypatch.setattr(eng_bad, "validate", lambda p: CmdResult("val", 1, "", "bad", 0.01))
    res_bad = eng_bad.sync(_api_ctx(True))
    assert res_bad.status == "failed"
    assert spec.read_text(encoding="utf-8") == original_text
