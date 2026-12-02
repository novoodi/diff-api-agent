import ast
import subprocess
import textwrap
from pathlib import Path

import pytest

from diff_api_agent.diff_analyzer import DiffAnalyzer, FileChange, pinpoints_for


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.email", "t@t.local")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "routes.py").write_text(textwrap.dedent('''
        from fastapi import FastAPI

        app = FastAPI()

        @app.get("/items/{item_id}")
        def read_item(item_id: int):
            return {"id": item_id}
    '''), encoding="utf-8")
    (tmp_path / "app" / "util.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "init")
    _git(tmp_path, "checkout", "-q", "-b", "feature")
    return tmp_path


def test_attach_hunks_tracks_new_line_numbers():
    files = [FileChange(path="a.py", status="M")]
    raw = textwrap.dedent('''\
        diff --git a/a.py b/a.py
        --- a/a.py
        +++ b/a.py
        @@ -1,3 +1,4 @@
         x = 1
        -y = 2
        +y = 3
        +z = 4
         w = 5
    ''')
    DiffAnalyzer._attach_hunks(files, raw)
    assert files[0].added_lines == [2, 3]
    assert len(files[0].hunks) == 1


def test_pinpoints_select_innermost_function():
    src = textwrap.dedent('''
        class Svc:
            def a(self):
                return 1

            def b(self):
                return 2
    ''')
    pins = pinpoints_for(src, ast.parse(src), "svc.py", changed={7})
    assert [p.qualname for p in pins] == ["Svc.b"]
    assert pins[0].kind == "function"


def test_pinpoints_module_level_change_is_reported():
    src = "import os\nX = 1\n\ndef f():\n    return X\n"
    pins = pinpoints_for(src, ast.parse(src), "m.py", changed={2})
    assert pins[0].qualname == "<module>"


def test_analyze_detects_route_change(repo: Path):
    routes = repo / "app" / "routes.py"
    routes.write_text(routes.read_text(encoding="utf-8").replace(
        'return {"id": item_id}', 'return {"id": item_id, "name": "x"}'), encoding="utf-8")
    _git(repo, "commit", "-qam", "change response")

    ctx = DiffAnalyzer(repo, "main").analyze()
    assert [f.path for f in ctx.files] == ["app/routes.py"]
    assert ctx.api_change is True
    assert ctx.pinpoints[0].qualname == "read_item"
    assert "name" in ctx.to_prompt()


def test_analyze_non_route_change(repo: Path):
    (repo / "app" / "util.py").write_text("def add(a, b):\n    return a + b + 0\n", encoding="utf-8")
    _git(repo, "commit", "-qam", "util")
    ctx = DiffAnalyzer(repo, "main").analyze()
    assert ctx.api_change is False
    assert ctx.changed_python_files[0].added_lines == [2]


def test_analyze_budget_guard(repo: Path):
    (repo / "app" / "util.py").write_text("X = '" + "a" * 5000 + "'\n", encoding="utf-8")
    _git(repo, "commit", "-qam", "big")
    with pytest.raises(RuntimeError, match="budget"):
        DiffAnalyzer(repo, "main", max_context_tokens=100).analyze()


def test_analyze_budget_first_stage_truncates_sources(repo: Path):
    big_fn = "def helper():\n" + "".join(f"    x{i} = {i}\n" for i in range(60)) + "    return 1\n"
    (repo / "app" / "util.py").write_text(big_fn, encoding="utf-8")
    _git(repo, "commit", "-qam", "big fn")
    _git(repo, "checkout", "-q", "-b", "feat2")
    (repo / "app" / "util.py").write_text(big_fn.replace("return 1", "return 2"), encoding="utf-8")
    _git(repo, "commit", "-qam", "small edit in big fn")

    # diff itself is tiny, but full function source pushes over budget -> truncated_sources=True
    full_ctx = DiffAnalyzer(repo, "HEAD~1", max_context_tokens=100_000).analyze()
    tight_budget = full_ctx.token_estimate - 50
    ctx_tight = DiffAnalyzer(repo, "HEAD~1", max_context_tokens=tight_budget).analyze()
    assert ctx_tight.truncated_sources is True
    assert "Function sources omitted" in ctx_tight.to_prompt()


def test_analyze_rename_delete_decorator_async_and_syntax_error(repo: Path):
    # decorator-only change + async def route + syntax error file + delete + rename
    routes = repo / "app" / "routes.py"
    routes.write_text(
        textwrap.dedent('''\
            from fastapi import FastAPI

            app = FastAPI()

            @app.get("/v2/items/{item_id}")
            async def read_item(item_id: int):
                return {"id": item_id}
        '''),
        encoding="utf-8",
    )
    (repo / "app" / "broken.py").write_text("def bad(:\n", encoding="utf-8")
    _git(repo, "mv", "app/util.py", "app/helpers.py")
    _git(repo, "add", "app/broken.py")
    _git(repo, "commit", "-qam", "mixed changes")

    ctx = DiffAnalyzer(repo, "main").analyze()
    by_path = {f.path: f for f in ctx.files}
    assert by_path["app/helpers.py"].status == "R"
    assert any(p.qualname == "read_item" for p in ctx.pinpoints)
    assert ctx.api_change is True

    # delete-only change produces no added lines / pinpoints, yet diff hunks remain
    _git(repo, "rm", "-q", "app/helpers.py")
    _git(repo, "commit", "-qam", "delete helpers")
    ctx2 = DiffAnalyzer(repo, "HEAD~1").analyze()
    assert ctx2.files[0].status == "D"
    assert ctx2.files[0].added_lines == []
    assert ctx2.pinpoints == []
    assert "helpers.py" in ctx2.to_prompt()


def test_pinpoints_class_body_attribute_vs_method_only():
    src = textwrap.dedent('''\
        class Cfg:
            TIMEOUT = 5

            def get(self):
                return self.TIMEOUT
    ''')
    pins_attr = pinpoints_for(src, ast.parse(src), "cfg.py", changed={2})
    assert [p.qualname for p in pins_attr] == ["Cfg"]
    assert pins_attr[0].kind == "class"

    pins_method = pinpoints_for(src, ast.parse(src), "cfg.py", changed={5})
    assert [p.qualname for p in pins_method] == ["Cfg.get"]


def test_route_file_detection_variants(make_git_repo):
    repo = make_git_repo(
        {
            "README.md": "hello\n",
            "openapi.yaml": "openapi: 3.1.0\n",
            "django_urls.py": "x = 1\n",
            "models.py": "x = 1\n",
            "controllers/users.ts": "export const u = 1;\n",
        },
        feature_branch="feature",
    )

    # README only -> api_change=False
    (repo / "README.md").write_text("hello world\n", encoding="utf-8")
    _git(repo, "commit", "-qam", "docs")
    assert DiffAnalyzer(repo, "main").analyze().api_change is False

    # openapi.yaml -> api_change=True
    (repo / "openapi.yaml").write_text("openapi: 3.1.0\n# updated\n", encoding="utf-8")
    _git(repo, "commit", "-qam", "spec")
    assert DiffAnalyzer(repo, "HEAD~1").analyze().api_change is True

    # Django urlpatterns -> api_change=True
    (repo / "django_urls.py").write_text("urlpatterns = [path('a/', view)]\n", encoding="utf-8")
    _git(repo, "commit", "-qam", "django")
    assert DiffAnalyzer(repo, "HEAD~1").analyze().api_change is True

    # Pydantic BaseModel -> api_change=True
    (repo / "models.py").write_text("class Item(BaseModel):\n    id: int\n", encoding="utf-8")
    _git(repo, "commit", "-qam", "model")
    assert DiffAnalyzer(repo, "HEAD~1").analyze().api_change is True

    # Non-Python path hint -> api_change=True
    (repo / "controllers/users.ts").write_text("export const u = 2;\n", encoding="utf-8")
    _git(repo, "commit", "-qam", "ts controller")
    assert DiffAnalyzer(repo, "HEAD~1").analyze().api_change is True


def test_merge_base_origin_fallback_and_missing_branch(make_git_repo):
    repo = make_git_repo({"a.py": "x = 1\n"}, feature_branch="feature")
    _git(repo, "update-ref", "refs/remotes/origin/main", "main")
    _git(repo, "branch", "-D", "main")

    (repo / "a.py").write_text("x = 2\n", encoding="utf-8")
    _git(repo, "commit", "-qam", "edit")

    # local `main` deleted, falls back to `origin/main`
    ctx = DiffAnalyzer(repo, "main").analyze()
    assert len(ctx.files) == 1

    with pytest.raises(RuntimeError, match="not found"):
        DiffAnalyzer(repo, "nonexistent-branch").analyze()
