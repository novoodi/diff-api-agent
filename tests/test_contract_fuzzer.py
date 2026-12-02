import socket
from pathlib import Path

import pytest

from diff_api_agent.config import Settings
from diff_api_agent.contract_fuzzer import (
    _CURL_RE,
    _FAIL_RE,
    _FAIL_V3_RE,
    ContractFuzzer,
    _cap,
    _redact,
    _resolve_headers,
    _summary_line,
    _wait_for_http_ready,
    _wait_for_port,
)
from diff_api_agent.sandbox import CmdResult

V4_OUTPUT = """
1. Test Case ID: ZUqFsg

- ST103 Undocumented status code

    Received: 400
    Documented: 201, 422

Reproduce with:

    curl -X POST -H 'Content-Type: application/json' -d '?P' http://127.0.0.1:8765/items

Failures:
  ❌ ST205 Allow header mismatch: 2
  ❌ ST103 Undocumented status code: 2

=========== 7 failures in 14.69s ===========
"""


def test_failure_codes_are_deduplicated():
    found = sorted({m.group(1).strip() for m in _FAIL_RE.finditer(V4_OUTPUT)})
    assert found == ["ST103 Undocumented status code", "ST205 Allow header mismatch"]


def test_curl_lines_are_extracted_and_capped():
    curls = [m.group(1).strip() for m in _CURL_RE.finditer(V4_OUTPUT)]
    assert curls == ["curl -X POST -H 'Content-Type: application/json' -d '?P' http://127.0.0.1:8765/items"]
    long = "curl http://x/?q=" + "a" * 1000
    capped = _cap(long, limit=50)
    assert capped.startswith("curl http://x/?q=") and "more chars]" in capped and len(capped) < 100


def test_summary_line_prefers_last_count_line():
    assert _summary_line(V4_OUTPUT) == "7 failures in 14.69s"
    assert _summary_line("✅ 41 passed  ❌ 2 failed\n") == "✅ 41 passed  ❌ 2 failed"
    assert _summary_line("nothing numeric here") == ""


def test_v3_failure_regex_matches_legacy_lines():
    v3 = "1. Server error\n2. Undocumented Content-Type\n3. Response violates schema\n"
    found = sorted({m.group(1).strip() for m in _FAIL_V3_RE.finditer(v3)})
    assert found == ["Response violates schema", "Server error", "Undocumented Content-Type"]


def test_wait_for_port_open_closed_and_dead_process(monkeypatch):
    monkeypatch.setattr("diff_api_agent.contract_fuzzer.time.sleep", lambda _: None)

    calls = []

    def fail_if_called(*args, **kwargs):
        calls.append(args)
        raise AssertionError("should not connect when dead")

    monkeypatch.setattr("diff_api_agent.contract_fuzzer.socket.create_connection", fail_if_called)
    assert _wait_for_port("http://127.0.0.1:8765", timeout=2, still_alive=lambda: False) is False
    assert calls == []

    # Transient OSError then success
    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    attempts = {"n": 0}

    def retry_then_ok(addr, timeout=1):
        attempts["n"] += 1
        assert addr == ("127.0.0.1", 8765)
        if attempts["n"] == 1:
            raise OSError("refused")
        return _Conn()

    monkeypatch.setattr("diff_api_agent.contract_fuzzer.socket.create_connection", retry_then_ok)
    assert _wait_for_port("http://127.0.0.1:8765", timeout=5, still_alive=lambda: True) is True
    assert attempts["n"] == 2

    # Persistent OSError until deadline expires
    ticks = iter([0.0, 0.1, 0.2, 2.0])
    monkeypatch.setattr("diff_api_agent.contract_fuzzer.time.monotonic", lambda: next(ticks))
    monkeypatch.setattr(
        "diff_api_agent.contract_fuzzer.socket.create_connection",
        lambda *a, **kw: (_ for _ in ()).throw(OSError("refused")),
    )
    assert _wait_for_port("http://127.0.0.1:8765", timeout=1, still_alive=lambda: True) is False


class _FakeRunner:
    def __init__(self, *, server=None, run_res=None, run_exc=None):
        self.server = server
        self.run_res = run_res
        self.run_exc = run_exc
        self.commands = []

    def spawn(self, cmd, cwd=None, log_path=None):
        return self.server

    def run(self, cmd, timeout=300, cwd=None):
        self.commands.append(cmd)
        if self.run_exc is not None:
            raise self.run_exc
        return self.run_res


class _FakeServer:
    def __init__(self, alive_seq, log_text="boot log"):
        self._seq = list(alive_seq)
        self._log = log_text
        self.stopped = False

    def alive(self):
        return self._seq.pop(0) if self._seq else True

    def read_log(self):
        return self._log

    def stop(self):
        self.stopped = True


def test_contract_fuzzer_skips_and_server_boot_failures(tmp_path: Path, monkeypatch):
    spec = tmp_path / "openapi.yaml"
    spec.write_text("openapi: 3.1.0\n", encoding="utf-8")

    s_no_url = Settings(repo_root=tmp_path, work_dir=tmp_path / ".w").resolve()
    fz = ContractFuzzer(s_no_url, _FakeRunner(), tmp_path)  # type: ignore[arg-type]
    assert fz.run(None).status == "skipped"
    assert fz.run(spec).status == "skipped"

    # Server dies immediately during boot
    srv_dead = _FakeServer([False], log_text="SyntaxError on boot")
    s_boot = Settings(
        repo_root=tmp_path,
        work_dir=tmp_path / ".w",
        api_base_url="http://127.0.0.1:18765",
        app_start_cmd="python app.py",
        server_boot_timeout_sec=1,
    ).resolve()
    res_dead = ContractFuzzer(s_boot, _FakeRunner(server=srv_dead), tmp_path).run(spec)  # type: ignore[arg-type]
    assert res_dead.status == "error"
    assert "did not start" in res_dead.summary
    assert "SyntaxError on boot" in res_dead.server_log_tail
    assert srv_dead.stopped is True

    # Port never opens before timeout
    srv_hang = _FakeServer([True, True, True], log_text="still loading")
    monkeypatch.setattr("diff_api_agent.contract_fuzzer._wait_for_port", lambda *a, **kw: False)
    res_hang = ContractFuzzer(s_boot, _FakeRunner(server=srv_hang), tmp_path).run(spec)  # type: ignore[arg-type]
    assert res_hang.status == "error"
    assert srv_hang.stopped is True


def test_contract_fuzzer_pass_fail_timeout_and_exception_cleanup(tmp_path: Path, monkeypatch):
    spec = tmp_path / "openapi.yaml"
    spec.write_text("openapi: 3.1.0\n", encoding="utf-8")
    s = Settings(
        repo_root=tmp_path,
        work_dir=tmp_path / ".w",
        api_base_url="http://127.0.0.1:18765",
        app_start_cmd="python app.py",
        fuzz_checks="not_a_server_error",
        fuzz_max_examples=5,
    ).resolve()
    monkeypatch.setattr("diff_api_agent.contract_fuzzer._wait_for_port", lambda *a, **kw: True)

    # Pass
    srv1 = _FakeServer([True], log_text="uvicorn ready")
    runner1 = _FakeRunner(server=srv1, run_res=CmdResult("st", 0, "4 passed in 1.0s\n", "", 1.0))
    res1 = ContractFuzzer(s, runner1, tmp_path).run(spec)  # type: ignore[arg-type]
    assert res1.ok is True and res1.status == "passed"
    assert srv1.stopped is True
    assert "--checks" in runner1.commands[0] and "not_a_server_error" in runner1.commands[0]

    # Fail with curl + failure extraction
    srv2 = _FakeServer([True], log_text="500 trace")
    runner2 = _FakeRunner(server=srv2, run_res=CmdResult("st", 1, V4_OUTPUT, "", 2.0))
    res2 = ContractFuzzer(s, runner2, tmp_path).run(spec)  # type: ignore[arg-type]
    assert res2.status == "failed" and res2.ok is False
    assert "ST103 Undocumented status code" in res2.failures
    assert len(res2.curl_repros) == 1
    assert res2.server_log_tail == "500 trace"
    assert srv2.stopped is True

    # Timeout
    srv3 = _FakeServer([True])
    runner3 = _FakeRunner(server=srv3, run_res=CmdResult("st", -1, "", "timeout", 5.0, timed_out=True))
    res3 = ContractFuzzer(s, runner3, tmp_path).run(spec)  # type: ignore[arg-type]
    assert res3.status == "error" and "timed out" in res3.summary
    assert srv3.stopped is True

    # Exception still stops server in finally
    srv4 = _FakeServer([True])
    runner4 = _FakeRunner(server=srv4, run_exc=RuntimeError("boom"))
    with pytest.raises(RuntimeError, match="boom"):
        ContractFuzzer(s, runner4, tmp_path).run(spec)  # type: ignore[arg-type]
    assert srv4.stopped is True


def test_resolve_headers_and_redact(monkeypatch):
    monkeypatch.setenv("TEST_FUZZ_TOKEN", "secret-tok-12345")
    headers, secrets = _resolve_headers([
        "Authorization: Bearer ${TEST_FUZZ_TOKEN}",
        "X-Client: test-suite",
    ])
    assert headers == ["Authorization: Bearer secret-tok-12345", "X-Client: test-suite"]
    assert "Bearer secret-tok-12345" in secrets
    assert "secret-tok-12345" in secrets

    redacted = _redact("curl -H 'Authorization: Bearer secret-tok-12345' http://x", secrets)
    assert "secret-tok-12345" not in redacted
    assert "<REDACTED>" in redacted

    monkeypatch.delenv("MISSING_VAR", raising=False)
    with pytest.raises(ValueError, match="MISSING_VAR"):
        _resolve_headers(["Authorization: Bearer ${MISSING_VAR}"])
    with pytest.raises(ValueError, match="Name: Value"):
        _resolve_headers(["InvalidHeaderNoColon"])
    with pytest.raises(ValueError, match="non-empty"):
        _resolve_headers(["Authorization:   "])


def test_wait_for_http_ready_retries_and_timeouts(monkeypatch):
    import httpx

    monkeypatch.setattr("diff_api_agent.contract_fuzzer.time.sleep", lambda _: None)
    assert _wait_for_http_ready("http://127.0.0.1:8000", "/health", 2, lambda: False) is False

    statuses = iter([httpx.ConnectError("booting"), httpx.Response(503), httpx.Response(200)])

    def fake_get(url, timeout=2.0, follow_redirects=True):
        assert url == "http://127.0.0.1:8000/health"
        item = next(statuses)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr("diff_api_agent.contract_fuzzer.httpx.get", fake_get)
    assert _wait_for_http_ready("http://127.0.0.1:8000", "/health", 5, lambda: True) is True

    ticks = iter([0.0, 0.2, 2.0])
    monkeypatch.setattr("diff_api_agent.contract_fuzzer.time.monotonic", lambda: next(ticks))
    monkeypatch.setattr("diff_api_agent.contract_fuzzer.httpx.get", lambda *a, **kw: httpx.Response(503))
    assert _wait_for_http_ready("http://127.0.0.1:8000", "/health", 1, lambda: True) is False


def test_contract_fuzzer_setup_health_auth_headers_and_redaction(tmp_path: Path, monkeypatch):
    spec = tmp_path / "openapi.yaml"
    spec.write_text("openapi: 3.1.0\n", encoding="utf-8")
    monkeypatch.setenv("MY_API_TOKEN", "top-secret-xyz")

    # Missing env var header -> error before touching server
    s_bad_hdr = Settings(
        repo_root=tmp_path,
        work_dir=tmp_path / ".w",
        api_base_url="http://127.0.0.1:18765",
        fuzz_headers=["Authorization: Bearer ${NOT_DEFINED_XYZ}"],
    ).resolve()
    res_bad = ContractFuzzer(s_bad_hdr, _FakeRunner(), tmp_path).run(spec)  # type: ignore[arg-type]
    assert res_bad.status == "error" and "NOT_DEFINED_XYZ" in res_bad.summary

    # setup_cmd failure aborts before starting server
    class _SeqRunner(_FakeRunner):
        def __init__(self, results, server=None):
            super().__init__(server=server)
            self._results = list(results)

        def run(self, cmd, timeout=300, cwd=None):
            self.commands.append(cmd)
            return self._results.pop(0)

    s_setup_fail = Settings(
        repo_root=tmp_path,
        work_dir=tmp_path / ".w",
        api_base_url="http://127.0.0.1:18765",
        setup_cmd="python seed.py",
        fuzz_headers=["Authorization: Bearer ${MY_API_TOKEN}"],
    ).resolve()
    runner_sf = _SeqRunner([CmdResult("seed", 1, "", "db error top-secret-xyz", 0.1)])
    res_sf = ContractFuzzer(s_setup_fail, runner_sf, tmp_path).run(spec)  # type: ignore[arg-type]
    assert res_sf.status == "error" and "setup command failed" in res_sf.summary
    assert "top-secret-xyz" not in res_sf.raw_tail and "<REDACTED>" in res_sf.raw_tail

    # Full run with setup_cmd + health_path + fuzz_headers + fuzz_extra_args + redaction on failure
    monkeypatch.setattr("diff_api_agent.contract_fuzzer._wait_for_port", lambda *a, **kw: True)
    monkeypatch.setattr("diff_api_agent.contract_fuzzer._wait_for_http_ready", lambda *a, **kw: True)
    srv = _FakeServer([True], log_text="auth header Bearer top-secret-xyz")
    fuzz_out = (
        "- ST103 Undocumented status code\n"
        "    curl -H 'Authorization: Bearer top-secret-xyz' http://127.0.0.1:18765/orders\n"
        "1 failure in 1.0s\n"
    )
    runner_ok = _SeqRunner(
        [
            CmdResult("seed", 0, "seeded", "", 0.1),
            CmdResult("st", 1, fuzz_out, "", 0.5),
        ],
        server=srv,
    )
    s_full = Settings(
        repo_root=tmp_path,
        work_dir=tmp_path / ".w",
        api_base_url="http://127.0.0.1:18765",
        setup_cmd="python seed.py",
        app_start_cmd="python app.py",
        server_health_path="/health",
        fuzz_headers=["Authorization: Bearer ${MY_API_TOKEN}"],
        fuzz_extra_args=["--phases=examples"],
    ).resolve()
    res_full = ContractFuzzer(s_full, runner_ok, tmp_path).run(spec)  # type: ignore[arg-type]

    assert res_full.status == "failed"
    assert srv.stopped is True
    assert runner_ok.commands[0] == "python seed.py"
    st_cmd = runner_ok.commands[1]
    assert "--output-sanitize" in st_cmd and st_cmd[st_cmd.index("--output-sanitize") + 1] == "true"
    assert "-H" in st_cmd and "Authorization: Bearer top-secret-xyz" in st_cmd
    assert "--phases=examples" in st_cmd
    assert "top-secret-xyz" not in "\n".join(res_full.curl_repros)
    assert "top-secret-xyz" not in res_full.raw_tail
    assert "top-secret-xyz" not in res_full.server_log_tail
    assert "<REDACTED>" in res_full.curl_repros[0]
