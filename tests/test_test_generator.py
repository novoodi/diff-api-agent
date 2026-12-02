from pathlib import Path
from typing import List, Optional

from diff_api_agent.config import Settings
from diff_api_agent.diff_analyzer import DiffContext, FileChange
from diff_api_agent.sandbox import CmdResult
from diff_api_agent.test_generator import TestFile, TestGenResponse, TestGenerator, _compress, parse_cobertura

COBERTURA = """<?xml version="1.0" ?>
<coverage version="7.0">
  <sources><source>{root}</source></sources>
  <packages><package name="app">
    <classes>
      <class name="util.py" filename="app/util.py" line-rate="0.5">
        <lines>
          <line number="1" hits="1"/>
          <line number="2" hits="0"/>
          <line number="3" hits="0"/>
          <line number="5" hits="1"/>
        </lines>
      </class>
    </classes>
  </package></packages>
</coverage>
"""


def test_parse_cobertura_relative(tmp_path: Path):
    xml = tmp_path / "coverage.xml"
    xml.write_text(COBERTURA.format(root=tmp_path.as_posix()), encoding="utf-8")
    hits = parse_cobertura(xml, tmp_path)
    assert hits == {"app/util.py": {1: 1, 2: 0, 3: 0, 5: 1}}


def test_gaps_intersect_changed_lines(tmp_path: Path, monkeypatch):
    s = Settings(repo_root=tmp_path, work_dir=tmp_path / ".w").resolve()
    gen = TestGenerator(s, llm=None, runner=None, repo_root=tmp_path)  # type: ignore[arg-type]
    monkeypatch.setattr(gen, "_coverage_run", lambda extra=None: {"app/util.py": {1: 1, 2: 0, 3: 0, 5: 1}})
    ctx = DiffContext("main", "abc", [
        FileChange("app/util.py", "M", added_lines=[2, 5], is_python=True),
        FileChange("app/new.py", "A", added_lines=[1, 2], is_python=True),
        FileChange("tests/test_x.py", "M", added_lines=[3], is_python=True),
    ], [], False, 0)
    gaps = gen.gaps(ctx)
    assert [(g.file, g.uncovered_changed_lines) for g in gaps] == [
        ("app/util.py", [2]),
        ("app/new.py", [1, 2]),
    ]


def test_safe_test_path_confines_to_tests_dir(tmp_path: Path):
    s = Settings(repo_root=tmp_path, work_dir=tmp_path / ".w").resolve()
    gen = TestGenerator(s, llm=None, runner=None, repo_root=tmp_path)  # type: ignore[arg-type]
    assert gen._safe_test_path("tests/test_ok.py") == (tmp_path / "tests" / "test_ok.py").resolve()
    assert gen._safe_test_path("../../etc/passwd") == (tmp_path / "tests" / "test_passwd.py").resolve()
    assert gen._safe_test_path("app/main.py") == (tmp_path / "tests" / "test_main.py").resolve()


def test_compress_ranges():
    assert _compress([1, 2, 3, 7, 9, 10]) == "1-3, 7, 9-10"
    assert _compress([]) == "-"


class _FakeLLM:
    def __init__(self, responses: List[TestGenResponse]):
        self._responses = list(responses)
        self.calls = 0

    def structured(self, system: str, user: str, model_cls, retries: int = 2):
        idx = min(self.calls, len(self._responses) - 1)
        self.calls += 1
        return self._responses[idx]


def _make_ctx() -> DiffContext:
    return DiffContext(
        "main",
        "abc",
        [FileChange("app/util.py", "M", added_lines=[2, 3], is_python=True)],
        [],
        False,
        0,
    )


def test_safe_test_path_does_not_overwrite_existing_test(tmp_path: Path):
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    existing_1 = tests_dir / "test_items.py"
    existing_1.write_text("# existing", encoding="utf-8")

    s = Settings(repo_root=tmp_path, work_dir=tmp_path / ".w").resolve()
    gen = TestGenerator(s, llm=None, runner=None, repo_root=tmp_path)  # type: ignore[arg-type]

    snap = gen._snapshot_existing_tests()
    assert gen._safe_test_path("tests/test_items.py", snap) == (tests_dir / "test_items_agent.py").resolve()
    assert gen._safe_test_path("tests/test_new.py", snap) == (tests_dir / "test_new.py").resolve()

    (tests_dir / "test_items_agent.py").write_text("# existing agent", encoding="utf-8")
    snap2 = gen._snapshot_existing_tests()
    assert gen._safe_test_path("tests/test_items.py", snap2) == (tests_dir / "test_items_agent_2.py").resolve()


def test_generate_preserves_existing_test_file(tmp_path: Path, monkeypatch):
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    original_file = tests_dir / "test_items.py"
    original_content = "# original\ndef test_old():\n    assert True\n"
    original_file.write_text(original_content, encoding="utf-8")

    s = Settings(repo_root=tmp_path, work_dir=tmp_path / ".w").resolve()
    llm = _FakeLLM([
        TestGenResponse(
            files=[TestFile(path="tests/test_items.py", content="def test_new():\n    assert True\n")],
            rationale="cover util",
        )
    ])
    gen = TestGenerator(s, llm=llm, runner=None, repo_root=tmp_path)  # type: ignore[arg-type]

    cov_results = iter([
        {"app/util.py": {2: 0, 3: 0, 5: 1}},
        {"app/util.py": {2: 1, 3: 1, 5: 1}},
    ])

    def fake_cov(extra_paths: Optional[List[str]] = None):
        gen._last_coverage_run = CmdResult("pytest", 0, "", "", 0.1)
        return next(cov_results)

    monkeypatch.setattr(gen, "_coverage_run", fake_cov)
    monkeypatch.setattr(gen, "_pytest", lambda args, timeout: CmdResult("pytest", 0, "", "", 0.1))

    res = gen.generate(_make_ctx())
    assert res.status == "passed"
    assert original_file.read_text(encoding="utf-8") == original_content
    agent_file = tests_dir / "test_items_agent.py"
    assert agent_file.exists()
    assert res.files == [agent_file.resolve()]


def test_generate_rejects_dummy_test_with_no_coverage_gain(tmp_path: Path, monkeypatch):
    s = Settings(repo_root=tmp_path, work_dir=tmp_path / ".w", max_iterations=2).resolve()
    llm = _FakeLLM([
        TestGenResponse(
            files=[TestFile(path="tests/test_dummy.py", content="def test_noop():\n    assert True\n")],
            rationale="noop",
        )
    ])
    gen = TestGenerator(s, llm=llm, runner=None, repo_root=tmp_path)  # type: ignore[arg-type]

    def fake_cov(extra_paths: Optional[List[str]] = None):
        gen._last_coverage_run = CmdResult("pytest", 0, "", "", 0.1)
        return {"app/util.py": {2: 0, 3: 0}}

    monkeypatch.setattr(gen, "_coverage_run", fake_cov)
    monkeypatch.setattr(gen, "_pytest", lambda args, timeout: CmdResult("pytest", 0, "", "", 0.1))

    res = gen.generate(_make_ctx())
    assert res.status == "circuit_open"
    assert res.iterations == 2


def test_generate_uses_full_suite_for_gaps_after(tmp_path: Path, monkeypatch):
    s = Settings(repo_root=tmp_path, work_dir=tmp_path / ".w").resolve()
    llm = _FakeLLM([
        TestGenResponse(
            files=[TestFile(path="tests/test_util_agent.py", content="def test_u():\n    assert True\n")],
            rationale="cover util",
        )
    ])
    gen = TestGenerator(s, llm=llm, runner=None, repo_root=tmp_path)  # type: ignore[arg-type]

    seen_extra = []
    cov_results = iter([
        {"app/util.py": {2: 0, 3: 0, 5: 1}},
        {"app/util.py": {2: 1, 3: 1, 5: 1}},
    ])

    def fake_cov(extra_paths: Optional[List[str]] = None):
        seen_extra.append(extra_paths)
        gen._last_coverage_run = CmdResult("pytest", 0, "", "", 0.1)
        return next(cov_results)

    monkeypatch.setattr(gen, "_coverage_run", fake_cov)
    monkeypatch.setattr(gen, "_pytest", lambda args, timeout: CmdResult("pytest", 0, "", "", 0.1))

    res = gen.generate(_make_ctx())
    assert res.status == "passed"
    assert seen_extra == [None, None]
    assert res.gaps_after == []


def test_generate_refines_partial_coverage_and_stops_on_plateau(tmp_path: Path, monkeypatch):
    s = Settings(repo_root=tmp_path, work_dir=tmp_path / ".w", max_iterations=5).resolve()
    llm = _FakeLLM([
        TestGenResponse(
            files=[TestFile(path="tests/test_util_agent.py", content="def test_1():\n    assert True\n")],
            rationale="partial",
        )
    ])
    gen = TestGenerator(s, llm=llm, runner=None, repo_root=tmp_path)  # type: ignore[arg-type]

    cov_results = iter([
        {"app/util.py": {2: 0, 3: 0}},  # baseline: 2 uncovered
        {"app/util.py": {2: 1, 3: 0}},  # iter 1: reduced to 1 -> retry
        {"app/util.py": {2: 1, 3: 0}},  # iter 2: plateau at 1 -> pass
    ])

    def fake_cov(extra_paths: Optional[List[str]] = None):
        gen._last_coverage_run = CmdResult("pytest", 0, "", "", 0.1)
        return next(cov_results)

    monkeypatch.setattr(gen, "_coverage_run", fake_cov)
    monkeypatch.setattr(gen, "_pytest", lambda args, timeout: CmdResult("pytest", 0, "", "", 0.1))

    res = gen.generate(_make_ctx())
    assert res.status == "passed"
    assert res.iterations == 2
    assert len(res.gaps_after) == 1
    assert res.gaps_after[0].uncovered_changed_lines == [3]


def test_generate_catches_full_suite_regression(tmp_path: Path, monkeypatch):
    s = Settings(repo_root=tmp_path, work_dir=tmp_path / ".w", max_iterations=3).resolve()
    llm = _FakeLLM([
        TestGenResponse(
            files=[TestFile(path="tests/test_util_agent.py", content="def test_bad():\n    assert True\n")],
            rationale="breaks full suite",
        ),
        TestGenResponse(
            files=[TestFile(path="tests/test_util_agent.py", content="def test_good():\n    assert True\n")],
            rationale="fixed",
        ),
    ])
    gen = TestGenerator(s, llm=llm, runner=None, repo_root=tmp_path)  # type: ignore[arg-type]

    cov_steps = iter([
        (True, {"app/util.py": {2: 0, 3: 0}}),   # baseline green
        (False, {"app/util.py": {2: 1, 3: 1}}),  # iter 1 full suite fails!
        (True, {"app/util.py": {2: 1, 3: 1}}),   # iter 2 full suite passes
    ])

    def fake_cov(extra_paths: Optional[List[str]] = None):
        ok, data = next(cov_steps)
        gen._last_coverage_run = CmdResult("pytest", 0 if ok else 1, "boom" if not ok else "", "", 0.1)
        return data

    monkeypatch.setattr(gen, "_coverage_run", fake_cov)
    monkeypatch.setattr(gen, "_pytest", lambda args, timeout: CmdResult("pytest", 0, "", "", 0.1))

    res = gen.generate(_make_ctx())
    assert res.status == "passed"
    assert res.iterations == 2


def test_coverage_run_removes_stale_xml(tmp_path: Path, monkeypatch):
    s = Settings(repo_root=tmp_path, work_dir=tmp_path / ".w").resolve()
    s.coverage_xml_path.write_text(COBERTURA.format(root=tmp_path.as_posix()), encoding="utf-8")
    gen = TestGenerator(s, llm=None, runner=None, repo_root=tmp_path)  # type: ignore[arg-type]

    monkeypatch.setattr(gen, "_pytest", lambda args, timeout: CmdResult("pytest", 1, "", "failed", 0.1))

    assert gen._coverage_run() == {}
    assert not s.coverage_xml_path.exists()


def test_pydantic_schemas_do_not_expose_dunder_test():
    assert "__test__" not in TestFile.model_json_schema()["properties"]
    assert "__test__" not in TestGenResponse.model_json_schema()["properties"]


def test_generate_skips_when_no_python_or_no_gaps(tmp_path: Path, monkeypatch):
    s = Settings(repo_root=tmp_path, work_dir=tmp_path / ".w").resolve()
    gen = TestGenerator(s, llm=None, runner=None, repo_root=tmp_path)  # type: ignore[arg-type]

    no_py = DiffContext("main", "abc", [FileChange("README.md", "M", added_lines=[1], is_python=False)], [], False, 0)
    res_no_py = gen.generate(no_py)
    assert res_no_py.status == "skipped"

    monkeypatch.setattr(gen, "_coverage_run", lambda extra=None: {"app/util.py": {2: 1, 3: 1}})
    res_covered = gen.generate(_make_ctx())
    assert res_covered.status == "skipped"


def test_generate_bug_found_total_timeout_and_empty_files(tmp_path: Path, monkeypatch):
    s = Settings(repo_root=tmp_path, work_dir=tmp_path / ".w", max_iterations=3).resolve()

    # bug_found when pytest fails and suspected_source_bug is set
    llm_bug = _FakeLLM([
        TestGenResponse(
            files=[TestFile(path="tests/test_util_agent.py", content="def test_b(): assert False\n")],
            rationale="exposes bug",
            suspected_source_bug="division by zero in util.py",
        )
    ])
    gen_bug = TestGenerator(s, llm=llm_bug, runner=None, repo_root=tmp_path)  # type: ignore[arg-type]
    monkeypatch.setattr(gen_bug, "_coverage_run", lambda extra=None: {"app/util.py": {2: 0, 3: 0}})
    monkeypatch.setattr(gen_bug, "_pytest", lambda args, timeout: CmdResult("pytest", 1, "", "ZeroDivisionError", 0.1))
    res_bug = gen_bug.generate(_make_ctx())
    assert res_bug.status == "bug_found"
    assert res_bug.suspected_source_bug == "division by zero in util.py"

    # empty resp.files retries and recovers
    llm_empty = _FakeLLM([
        TestGenResponse(files=[], rationale="forgot"),
        TestGenResponse(files=[TestFile(path="tests/test_u.py", content="def test_u(): pass\n")], rationale="ok"),
    ])
    gen_empty = TestGenerator(s, llm=llm_empty, runner=None, repo_root=tmp_path)  # type: ignore[arg-type]
    cov_seq = iter([{"app/util.py": {2: 0, 3: 0}}, {"app/util.py": {2: 1, 3: 1}}])
    monkeypatch.setattr(gen_empty, "_coverage_run", lambda extra=None: next(cov_seq))
    monkeypatch.setattr(gen_empty, "_pytest", lambda args, timeout: CmdResult("pytest", 0, "", "", 0.1))
    res_empty = gen_empty.generate(_make_ctx())
    assert res_empty.status == "passed" and res_empty.iterations == 2

    # total_timeout_sec circuit breaker
    s_to = Settings(repo_root=tmp_path, work_dir=tmp_path / ".w", total_timeout_sec=10).resolve()
    gen_to = TestGenerator(s_to, llm=llm_empty, runner=None, repo_root=tmp_path)  # type: ignore[arg-type]
    monkeypatch.setattr(gen_to, "_coverage_run", lambda extra=None: {"app/util.py": {2: 0, 3: 0}})
    ticks = iter([0.0, 20.0])
    monkeypatch.setattr("diff_api_agent.test_generator.time.monotonic", lambda: next(ticks))
    res_to = gen_to.generate(_make_ctx())
    assert res_to.status == "circuit_open"
    assert "total timeout" in res_to.last_output


def test_generate_allows_progress_when_baseline_suite_already_failing(tmp_path: Path, monkeypatch):
    s = Settings(repo_root=tmp_path, work_dir=tmp_path / ".w").resolve()
    llm = _FakeLLM([
        TestGenResponse(
            files=[TestFile(path="tests/test_util_agent.py", content="def test_u(): assert True\n")],
            rationale="cover util",
        )
    ])
    gen = TestGenerator(s, llm=llm, runner=None, repo_root=tmp_path)  # type: ignore[arg-type]
    cov_steps = iter([
        (False, {"app/util.py": {2: 0, 3: 0}}),  # baseline already failing
        (False, {"app/util.py": {2: 1, 3: 1}}),  # still failing for unrelated existing test
    ])

    def fake_cov(extra_paths=None):
        ok, data = next(cov_steps)
        gen._last_coverage_run = CmdResult("pytest", 0 if ok else 1, "", "", 0.1)
        return data

    monkeypatch.setattr(gen, "_coverage_run", fake_cov)
    monkeypatch.setattr(gen, "_pytest", lambda args, timeout: CmdResult("pytest", 0, "", "", 0.1))

    res = gen.generate(_make_ctx())
    assert res.status == "passed"
    assert res.gaps_after == []


def test_existing_tests_summary_and_parse_cobertura_edge_cases(tmp_path: Path):
    s = Settings(repo_root=tmp_path, work_dir=tmp_path / ".w").resolve()
    gen = TestGenerator(s, llm=None, runner=None, repo_root=tmp_path)  # type: ignore[arg-type]
    assert "no `tests/` directory yet" in gen._existing_tests_summary()

    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "conftest.py").write_text("import pytest\n", encoding="utf-8")
    (tests_dir / "test_a.py").write_text("from app.main import app\n\ndef test_a(): pass\n", encoding="utf-8")
    summary = gen._existing_tests_summary()
    assert "conftest.py" in summary
    assert "from app.main import app" in summary

    abs_file = (tmp_path / "app" / "x.py").resolve().as_posix()
    xml = tmp_path / "cov2.xml"
    xml.write_text(
        f"""<?xml version="1.0" ?>
        <coverage>
          <sources><source>/nonexistent</source><source>{tmp_path.as_posix()}</source></sources>
          <packages><package name="app"><classes>
            <class name="x.py" filename="{abs_file}">
              <lines><line number="bad" hits="1"/><line number="4" hits="2"/></lines>
            </class>
            <class name="y.py" filename="app/y.py">
              <lines><line number="1" hits="0"/></lines>
            </class>
          </classes></package></packages>
        </coverage>""",
        encoding="utf-8",
    )
    parsed = parse_cobertura(xml, tmp_path)
    assert parsed["app/x.py"] == {4: 2}
    assert parsed["app/y.py"] == {1: 0}


def test_test_generator_resolves_non_canonical_repo_root(tmp_path: Path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / "app").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "tests" / "test_existing.py").write_text("def test_ok(): pass\n", encoding="utf-8")

    non_canonical_repo = tmp_path / "other" / ".." / "repo"
    non_canonical_repo.parent.mkdir(parents=True, exist_ok=True)

    s = Settings(repo_root=non_canonical_repo, work_dir=repo / ".w").resolve()
    llm = _FakeLLM([
        TestGenResponse(
            files=[TestFile(path="tests/test_util_agent.py", content="def test_u(): assert True\n")],
            rationale="cover util",
        )
    ])
    gen = TestGenerator(s, llm=llm, runner=None, repo_root=non_canonical_repo)  # type: ignore[arg-type]
    cov_seq = iter([{"app/util.py": {2: 0, 3: 0}}, {"app/util.py": {2: 1, 3: 1}}])
    monkeypatch.setattr(gen, "_coverage_run", lambda extra=None: next(cov_seq))
    monkeypatch.setattr(gen, "_pytest", lambda args, timeout: CmdResult("pytest", 0, "", "", 0.1))

    res = gen.generate(_make_ctx())
    assert res.status == "passed"
    assert gen.repo_root == repo.resolve()
