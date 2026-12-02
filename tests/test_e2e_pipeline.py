import json
import shutil
import textwrap
from pathlib import Path

import pytest

from diff_api_agent.config import Settings
from diff_api_agent.diff_analyzer import DiffAnalyzer
from diff_api_agent.llm import Usage
from diff_api_agent.orchestrator import Orchestrator
from diff_api_agent.sandbox import CommandRunner
from diff_api_agent.spec_sync import PatchOp, SpecPatchResponse, SpecSyncEngine
from diff_api_agent.test_generator import TestFile, TestGenResponse, TestGenerator
from tests.conftest import git_run

pytestmark = pytest.mark.e2e
SAMPLE_API_SRC = Path(__file__).resolve().parent.parent / "examples" / "sample_api"


class _ScriptedLLM:
    def __init__(self, spec_responses=None, test_responses=None):
        self.usage = Usage()
        self._spec = list(spec_responses or [])
        self._test = list(test_responses or [])
        self._spec_idx = 0
        self._test_idx = 0

    def structured(self, system: str, user: str, model_cls, retries: int = 2):
        if model_cls is SpecPatchResponse:
            resp = self._spec[min(self._spec_idx, len(self._spec) - 1)]
            self._spec_idx += 1
            return resp
        if model_cls is TestGenResponse:
            resp = self._test[min(self._test_idx, len(self._test) - 1)]
            self._test_idx += 1
            return resp
        raise AssertionError(f"Unexpected schema: {model_cls}")


def _copy_sample_api(dst: Path) -> Path:
    shutil.copytree(
        SAMPLE_API_SRC,
        dst,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache", ".agent_work"),
    )
    git_run(dst, "init", "-q", "-b", "main")
    git_run(dst, "config", "user.email", "test@example.local")
    git_run(dst, "config", "user.name", "Test User")
    (dst / ".gitignore").write_text(".agent_work/\n", encoding="utf-8")
    git_run(dst, "add", ".")
    git_run(dst, "commit", "-q", "-m", "init sample api")
    git_run(dst, "checkout", "-q", "-b", "feature")
    return dst


def test_e2e_spec_sync_with_real_validator(make_git_repo):
    repo = make_git_repo(
        {
            "app/routes.py": "from fastapi import FastAPI\napp = FastAPI()\n",
            "openapi.yaml": textwrap.dedent("""\
                openapi: 3.1.0
                info:
                  title: API
                  version: 1.0.0
                paths: {}
            """),
        },
        feature_branch="feature",
    )
    (repo / "app" / "routes.py").write_text(
        "from fastapi import FastAPI\napp = FastAPI()\n\n@app.get('/health')\ndef health():\n    return {'ok': True}\n",
        encoding="utf-8",
    )
    git_run(repo, "commit", "-qam", "add health")

    ctx = DiffAnalyzer(repo, "main").analyze()
    llm = _ScriptedLLM(
        spec_responses=[
            # Attempt 1: invalid `responses` type -> real openapi-spec-validator fails
            SpecPatchResponse(
                needs_update=True,
                summary="invalid",
                changes=["bad /health"],
                patch=[PatchOp(op="add", path="/paths/~1health", value_json=json.dumps({"get": {"responses": "not-an-object"}}))],
            ),
            # Attempt 2: valid OpenAPI 3.1 operation
            SpecPatchResponse(
                needs_update=True,
                summary="add /health",
                changes=["added GET /health"],
                patch=[
                    PatchOp(
                        op="add",
                        path="/paths/~1health",
                        value_json=json.dumps({"get": {"summary": "Health", "responses": {"200": {"description": "OK"}}}}),
                    )
                ],
            ),
        ]
    )
    s = Settings(repo_root=repo, work_dir=repo / ".agent_work", spec_fix_attempts=3).resolve()
    res = SpecSyncEngine(s, llm, CommandRunner(repo), repo).sync(ctx)

    assert res.status == "updated"
    assert res.attempts == 2
    assert "/health" in (repo / "openapi.yaml").read_text(encoding="utf-8")


def test_e2e_test_generator_with_real_pytest_cov(make_git_repo):
    repo = make_git_repo(
        {
            "app/__init__.py": "",
            "app/calc.py": "def add(a: int, b: int) -> int:\n    return a + b\n",
            "tests/test_calc.py": "from app.calc import add\n\ndef test_add():\n    assert add(1, 2) == 3\n",
        },
        feature_branch="feature",
    )
    (repo / "app" / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n\ndef multiply(a: int, b: int) -> int:\n    return a * b\n",
        encoding="utf-8",
    )
    git_run(repo, "commit", "-qam", "add multiply")

    ctx = DiffAnalyzer(repo, "main").analyze()
    llm = _ScriptedLLM(
        test_responses=[
            TestGenResponse(
                files=[
                    TestFile(
                        path="tests/test_calc_agent.py",
                        content="from app.calc import multiply\n\ndef test_multiply():\n    assert multiply(2, 3) == 999\n",
                    )
                ],
                rationale="wrong expected value first",
            ),
            TestGenResponse(
                files=[
                    TestFile(
                        path="tests/test_calc_agent.py",
                        content="from app.calc import multiply\n\ndef test_multiply():\n    assert multiply(2, 3) == 6\n",
                    )
                ],
                rationale="fixed multiply test",
            ),
        ]
    )
    s = Settings(repo_root=repo, work_dir=repo / ".agent_work", coverage_source="app").resolve()
    res = TestGenerator(s, llm, CommandRunner(repo), repo).generate(ctx)

    assert res.status == "passed"
    assert res.iterations == 2
    assert res.gaps_after == []
    assert (repo / "tests" / "test_calc.py").exists()
    assert (repo / "tests" / "test_calc_agent.py").exists()


def test_e2e_sample_api_happy_path(tmp_path: Path, free_port: int):
    repo = _copy_sample_api(tmp_path / "sample_ok")
    main_py = repo / "app" / "main.py"
    main_py.write_text(
        main_py.read_text(encoding="utf-8")
        + "\n\n@app.get('/health')\ndef health():\n    return {'status': 'ok'}\n",
        encoding="utf-8",
    )
    git_run(repo, "commit", "-qam", "add health endpoint")

    llm = _ScriptedLLM(
        spec_responses=[
            SpecPatchResponse(
                needs_update=True,
                summary="Add GET /health endpoint",
                changes=["Added /health"],
                patch=[
                    PatchOp(
                        op="add",
                        path="/paths/~1health",
                        value_json=json.dumps(
                            {
                                "get": {
                                    "summary": "Health check",
                                    "operationId": "health",
                                    "responses": {"200": {"description": "Successful Response"}},
                                }
                            }
                        ),
                    )
                ],
            )
        ],
        test_responses=[
            TestGenResponse(
                files=[
                    TestFile(
                        path="tests/test_health_agent.py",
                        content=textwrap.dedent("""\
                            from fastapi.testclient import TestClient

                            from app.main import app

                            client = TestClient(app)


                            def test_health():
                                r = client.get("/health")
                                assert r.status_code == 200
                                assert r.json() == {"status": "ok"}
                        """),
                    )
                ],
                rationale="cover GET /health",
            )
        ],
    )

    s = Settings(
        repo_root=repo,
        base_branch="main",
        use_worktree=True,
        api_base_url=f"http://127.0.0.1:{free_port}",
        app_start_cmd=f"python -m uvicorn app.main:app --host 127.0.0.1 --port {free_port}",
        coverage_source="app",
        fuzz_checks="not_a_server_error",
        fuzz_max_examples=5,
        push=False,
        create_pr=False,
    )
    res = Orchestrator(s, llm=llm).run()

    assert res.approved is True
    assert res.exit_code == 0
    assert res.spec is not None and res.spec.status == "updated"
    assert res.fuzz is not None and res.fuzz.status == "passed"
    assert res.tests is not None and res.tests.status == "passed"
    assert res.tests.gaps_after == []
    assert res.git is not None and res.git.status == "committed"
    assert "/health" in (repo / "openapi.yaml").read_text(encoding="utf-8")
    assert (repo / "tests" / "test_health_agent.py").exists()
    assert git_run(repo, "status", "--porcelain").strip() == ""


def test_e2e_sample_api_server_500_blocks_commit(tmp_path: Path, free_port: int):
    repo = _copy_sample_api(tmp_path / "sample_500")
    main_py = repo / "app" / "main.py"
    main_py.write_text(
        main_py.read_text(encoding="utf-8")
        + "\n\n@app.get('/boom')\ndef boom():\n    raise RuntimeError('intentional boom')\n",
        encoding="utf-8",
    )
    git_run(repo, "commit", "-qam", "add buggy boom endpoint")

    llm = _ScriptedLLM(
        spec_responses=[
            SpecPatchResponse(
                needs_update=True,
                summary="Add GET /boom endpoint",
                changes=["Added /boom"],
                patch=[
                    PatchOp(
                        op="add",
                        path="/paths/~1boom",
                        value_json=json.dumps(
                            {
                                "get": {
                                    "summary": "Boom",
                                    "operationId": "boom",
                                    "responses": {"200": {"description": "OK"}},
                                }
                            }
                        ),
                    )
                ],
            )
        ],
        test_responses=[
            TestGenResponse(
                files=[
                    TestFile(
                        path="tests/test_boom_agent.py",
                        content=textwrap.dedent("""\
                            from fastapi.testclient import TestClient

                            from app.main import app


                            def test_boom_500():
                                client = TestClient(app, raise_server_exceptions=False)
                                assert client.get("/boom").status_code == 500
                        """),
                    )
                ],
                rationale="exercises /boom",
            )
        ],
    )

    s = Settings(
        repo_root=repo,
        base_branch="main",
        use_worktree=True,
        api_base_url=f"http://127.0.0.1:{free_port}",
        app_start_cmd=f"python -m uvicorn app.main:app --host 127.0.0.1 --port {free_port}",
        coverage_source="app",
        fuzz_checks="not_a_server_error",
        fuzz_max_examples=5,
        push=False,
        create_pr=False,
    )
    res = Orchestrator(s, llm=llm).run()

    assert res.approved is False
    assert res.exit_code == 1
    assert res.fuzz is not None and res.fuzz.status == "failed"
    fix_plan = repo / ".agent_work" / "fix_plan.md"
    assert fix_plan.exists()
    assert "curl" in fix_plan.read_text(encoding="utf-8").lower()
    # Worktree isolation: main checkout remains untouched on failed run
    assert "/boom" not in (repo / "openapi.yaml").read_text(encoding="utf-8")
    assert not (repo / "tests" / "test_boom_agent.py").exists()


def test_e2e_authenticated_sqlite_api_with_setup_and_redaction(make_git_repo, free_port: int, monkeypatch):
    secret_token = "super-secret-e2e-token-9876"
    monkeypatch.setenv("E2E_AUTH_TOKEN", secret_token)

    seed_py = textwrap.dedent("""\
        import sqlite3

        with sqlite3.connect("orders.db") as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS orders (id INTEGER PRIMARY KEY, item TEXT NOT NULL)"
            )
            if conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0:
                conn.execute("INSERT INTO orders (id, item) VALUES (1, 'keyboard')")
            conn.commit()
    """)

    main_base = textwrap.dedent("""\
        import os
        import sqlite3
        from fastapi import FastAPI, Header, HTTPException

        app = FastAPI(title="Orders Auth API", version="1.0.0")
        EXPECTED = f"Bearer {os.environ.get('E2E_AUTH_TOKEN', '')}"

        @app.get("/health")
        def health():
            return {"status": "ok"}

        @app.get("/orders")
        def list_orders(authorization: str = Header(default="")):
            if authorization != EXPECTED:
                raise HTTPException(status_code=401, detail="unauthorized")
            with sqlite3.connect("orders.db") as conn:
                rows = conn.execute("SELECT id, item FROM orders ORDER BY id").fetchall()
            return [{"id": r[0], "item": r[1]} for r in rows]
    """)

    openapi_base = textwrap.dedent("""\
        openapi: 3.1.0
        info:
          title: Orders Auth API
          version: 1.0.0
        paths:
          /health:
            get:
              summary: Health
              responses:
                '200':
                  description: OK
          /orders:
            get:
              summary: List orders
              security:
                - bearerAuth: []
              responses:
                '200':
                  description: Orders
                '401':
                  description: Unauthorized
        components:
          securitySchemes:
            bearerAuth:
              type: http
              scheme: bearer
    """)

    existing_test = textwrap.dedent("""\
        from fastapi.testclient import TestClient
        import seed  # noqa: F401
        from app.main import app

        client = TestClient(app)

        def test_health_and_auth():
            assert client.get("/health").status_code == 200
            assert client.get("/orders").status_code == 401
    """)

    repo = make_git_repo(
        {
            ".gitignore": ".agent_work/\norders.db\n",
            "seed.py": seed_py,
            "app/__init__.py": "",
            "app/main.py": main_base,
            "openapi.yaml": openapi_base,
            "tests/test_orders.py": existing_test,
        },
        feature_branch="feature",
    )

    # Part 1: add GET /orders/{order_id} -> setup_cmd + health_path + auth header -> approved commit
    main_v2 = main_base + textwrap.dedent("""

        @app.get("/orders/{order_id}")
        def get_order(order_id: int, authorization: str = Header(default="")):
            if authorization != EXPECTED:
                raise HTTPException(status_code=401, detail="unauthorized")
            if order_id < 1 or order_id > 2_147_483_647:
                raise HTTPException(status_code=404, detail="not found")
            with sqlite3.connect("orders.db") as conn:
                row = conn.execute("SELECT id, item FROM orders WHERE id = ?", (order_id,)).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="not found")
            return {"id": row[0], "item": row[1]}
    """)
    (repo / "app" / "main.py").write_text(main_v2, encoding="utf-8")
    git_run(repo, "commit", "-qam", "add GET /orders/{order_id}")

    llm_ok = _ScriptedLLM(
        spec_responses=[
            SpecPatchResponse(
                needs_update=True,
                summary="Add GET /orders/{order_id}",
                changes=["Added /orders/{order_id}"],
                patch=[
                    PatchOp(
                        op="add",
                        path="/paths/~1orders~1{order_id}",
                        value_json=json.dumps({
                            "get": {
                                "summary": "Get order",
                                "security": [{"bearerAuth": []}],
                                "parameters": [{"name": "order_id", "in": "path", "required": True, "schema": {"type": "integer"}}],
                                "responses": {"200": {"description": "OK"}, "401": {"description": "Unauthorized"}, "404": {"description": "Not found"}},
                            }
                        }),
                    )
                ],
            )
        ],
        test_responses=[
            TestGenResponse(
                files=[
                    TestFile(
                        path="tests/test_orders_detail_agent.py",
                        content=textwrap.dedent("""\
                            import os
                            from fastapi.testclient import TestClient
                            from app.main import app

                            client = TestClient(app)

                            def test_get_order_auth_and_lookup():
                                token = os.environ["E2E_AUTH_TOKEN"]
                                assert client.get("/orders/1").status_code == 401
                                r = client.get("/orders/1", headers={"Authorization": f"Bearer {token}"})
                                assert r.status_code == 200
                                assert r.json() == {"id": 1, "item": "keyboard"}
                                r404 = client.get("/orders/999", headers={"Authorization": f"Bearer {token}"})
                                assert r404.status_code == 404
                        """),
                    )
                ],
                rationale="cover GET /orders/{order_id}",
            )
        ],
    )

    s_ok = Settings(
        repo_root=repo,
        base_branch="main",
        use_worktree=True,
        setup_cmd="python seed.py",
        api_base_url=f"http://127.0.0.1:{free_port}",
        app_start_cmd=f"python -m uvicorn app.main:app --host 127.0.0.1 --port {free_port}",
        server_health_path="/health",
        fuzz_headers=["Authorization: Bearer ${E2E_AUTH_TOKEN}"],
        coverage_source="app",
        fuzz_checks="not_a_server_error",
        fuzz_max_examples=5,
        push=False,
        create_pr=False,
    )
    res_ok = Orchestrator(s_ok, llm=llm_ok).run()
    assert res_ok.approved is True
    assert res_ok.fuzz is not None and res_ok.fuzz.status == "passed"
    assert res_ok.tests is not None and res_ok.tests.status == "passed"
    assert res_ok.git is not None and res_ok.git.status == "committed"
    assert secret_token not in (repo / ".agent_work" / "agent_report.md").read_text(encoding="utf-8")

    # Part 2: add authenticated /orders-boom returning 500 -> blocked + secret redacted in fix_plan.md
    (repo / "app" / "main.py").write_text(
        main_v2
        + textwrap.dedent("""

            @app.get("/orders-boom")
            def orders_boom(authorization: str = Header(default="")):
                if authorization != EXPECTED:
                    raise HTTPException(status_code=401, detail="unauthorized")
                raise RuntimeError("boom")
        """),
        encoding="utf-8",
    )
    git_run(repo, "commit", "-qam", "add /orders-boom")

    llm_500 = _ScriptedLLM(
        spec_responses=[
            SpecPatchResponse(
                needs_update=True,
                summary="Add /orders-boom",
                changes=["Added /orders-boom"],
                patch=[
                    PatchOp(
                        op="add",
                        path="/paths/~1orders-boom",
                        value_json=json.dumps({
                            "get": {
                                "summary": "Boom",
                                "security": [{"bearerAuth": []}],
                                "responses": {"200": {"description": "OK"}, "401": {"description": "Unauthorized"}},
                            }
                        }),
                    )
                ],
            )
        ],
        test_responses=[
            TestGenResponse(
                files=[
                    TestFile(
                        path="tests/test_orders_boom_agent.py",
                        content=textwrap.dedent("""\
                            import os
                            from fastapi.testclient import TestClient
                            from app.main import app

                            def test_orders_boom():
                                token = os.environ["E2E_AUTH_TOKEN"]
                                c = TestClient(app, raise_server_exceptions=False)
                                assert c.get("/orders-boom").status_code == 401
                                assert c.get("/orders-boom", headers={"Authorization": f"Bearer {token}"}).status_code == 500
                        """),
                    )
                ],
                rationale="cover /orders-boom",
            )
        ],
    )
    res_500 = Orchestrator(s_ok, llm=llm_500).run()
    assert res_500.approved is False
    assert res_500.fuzz is not None and res_500.fuzz.status == "failed"
    fix_text = (repo / ".agent_work" / "fix_plan.md").read_text(encoding="utf-8")
    report_text = (repo / ".agent_work" / "agent_report.md").read_text(encoding="utf-8")
    assert secret_token not in fix_text
    assert secret_token not in report_text
    assert "/orders-boom" not in (repo / "openapi.yaml").read_text(encoding="utf-8")
