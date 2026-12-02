# Contributing to diff-api-agent

Thank you for your interest in `diff-api-agent`! Bug reports, documentation improvements, new provider/framework support, and additional tests are all welcome.

## Development Setup

Python 3.10 or later is required.

```bash
python -m venv .venv
# Windows
.venv/Scripts/pip install -e ".[dev]"
# macOS / Linux
# source .venv/bin/activate && pip install -e ".[dev]"
```

The `[dev]` extra installs `fastapi`, `uvicorn`, and `flask` for running the example backends and E2E tests.

## Running Tests

```bash
# Fast unit/integration suite (no external network or local server)
pytest tests -m "not e2e" -q

# Full suite (includes real openapi-spec-validator, uvicorn, schemathesis, pytest-cov E2E)
pytest tests -v --cov=diff_api_agent --cov-report=term-missing
```

Validate example OpenAPI specs, action/workflow manifests, and example test suites:

```bash
python -c "import pathlib; from ruamel.yaml import YAML; from openapi_spec_validator import validate; y=YAML(typ='safe'); [validate(y.load(pathlib.Path(p).read_text(encoding='utf-8'))) for p in ['examples/sample_api/openapi.yaml', 'examples/flask_orders_api/openapi.yaml']]"
(cd examples/sample_api && python -m pytest tests -q)
(cd examples/flask_orders_api && python -m pytest tests -q)
```

## Core Design Invariants

Please make sure every PR preserves these safety guarantees:

1. **Production code & existing tests stay untouched**: `TestGenerator` may only create new `test_*.py` files under `tests/` and must never overwrite existing tests or application source files.
2. **Deterministic gates first**: A commit is approved only when OpenAPI validation, Schemathesis contract fuzzing, full `pytest` regression checks, and diff coverage verification all exit `0`.
3. **No secret leakage**: API keys and sensitive `--fuzz-header` values must never appear in plaintext in code, logs, `agent_report.md`, or `fix_plan.md`.
4. **Deterministic tests**: Tests under `tests/` must never call real external LLM APIs. Write LLM tests using mocks/stubs or local fake transports.
5. **Cross-platform compatibility**: Keep paths (`pathlib.Path` + `.resolve()`), UTF-8 encoding, and subprocess tree termination working across both Linux CI and Windows environments.

## Pull Request Process

1. Branch off `main`.
2. Keep changes focused on a single topic, with unit tests and E2E tests where applicable.
3. Verify `pytest tests -v --cov=diff_api_agent` passes cleanly.
4. Summarize the motivation, key changes, and verification steps in the PR description.

## Bug Reports & Security Vulnerabilities

- Open a GitHub Issue for general bugs or feature requests. Include a minimal repro diff or CLI command if possible.
- For security issues such as secret leakage or arbitrary file writes, please report privately via GitHub Security Advisories instead of opening a public issue.
