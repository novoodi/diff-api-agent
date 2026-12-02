"""Module 3 - Schemathesis Contract Fuzzer.

Boots the API under test (if an `app_start_cmd` is configured), waits until it
answers, runs `schemathesis run <spec> --url <base_url>` and records every
failure plus the cURL reproduction lines into fix_plan.md.
"""
from __future__ import annotations

import logging
import os
import re
import socket
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Tuple
from urllib.parse import urlparse

import httpx

from .config import Settings
from .sandbox import CommandRunner
from .spec_sync import _venv_bin

log = logging.getLogger(__name__)
_CURL_RE = re.compile(r"^\s*(curl .+)$", re.MULTILINE)
# schemathesis v4 prints each failure as "- ST103 Undocumented status code" and a summary
# block "ST103 Undocumented status code: 2"; v3 printed "[500] Internal Server Error" style.
_FAIL_RE = re.compile(r"^\s*(?:[-*•✘❌]\s*)?(ST\d{3} [^\n:]+)(?::\s*\d+)?\s*$", re.MULTILINE)
_FAIL_V3_RE = re.compile(r"^\s*(?:\d+\.\s+)?((?:Server error|Undocumented|Response violates|Malformed|Missing)[^\n]*)$", re.MULTILINE)
_ENV_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
SENSITIVE_HEADERS = {
    "authorization",
    "proxy-authorization",
    "x-api-key",
    "api-key",
    "cookie",
    "set-cookie",
    "x-auth-token",
}
MAX_CURL_CHARS = 400


@dataclass
class FuzzResult:
    status: str                        # "passed" | "failed" | "skipped" | "error"
    summary: str = ""
    curl_repros: List[str] = field(default_factory=list)
    failures: List[str] = field(default_factory=list)
    raw_tail: str = ""
    server_log_tail: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "passed"


class ContractFuzzer:
    def __init__(self, settings: Settings, runner: CommandRunner, repo_root: Path):
        self.settings = settings
        self.runner = runner
        self.repo_root = Path(repo_root).resolve()

    def run(self, spec_path: Optional[Path]) -> FuzzResult:
        s = self.settings
        if spec_path is None:
            return FuzzResult("skipped", "No OpenAPI document to fuzz against")
        if not s.api_base_url:
            return FuzzResult("skipped", "No --base-url configured; schemathesis needs a running server")

        try:
            headers, secrets = _resolve_headers(s.fuzz_headers)
        except ValueError as exc:
            return FuzzResult("error", f"invalid fuzz header: {exc}")

        if s.setup_cmd:
            setup_res = self.runner.run(s.setup_cmd, timeout=s.setup_timeout_sec, cwd=self.repo_root)
            if not setup_res.ok:
                msg = "setup command timed out" if setup_res.timed_out else "setup command failed"
                return FuzzResult("error", msg, raw_tail=_redact(setup_res.tail(4000), secrets))

        server = None
        if s.app_start_cmd:
            log_path = s.work_dir / "server.log"
            server = self.runner.spawn(s.app_start_cmd, cwd=self.repo_root, log_path=log_path)
            ready = _wait_for_port(s.api_base_url, s.server_boot_timeout_sec, lambda: server.alive())
            if ready and s.server_health_path:
                ready = _wait_for_http_ready(
                    s.api_base_url, s.server_health_path, s.server_boot_timeout_sec, lambda: server.alive()
                )
            if not ready:
                tail = _redact(server.read_log(), secrets)
                server.stop()
                return FuzzResult("error", "API server did not start in time", server_log_tail=tail)
        try:
            cmd = [
                str(_venv_bin("schemathesis")), "run", str(spec_path),
                "--url", s.api_base_url,
                "--max-examples", str(s.fuzz_max_examples),
                "--checks", s.fuzz_checks,
                "--continue-on-failure",
                "--report", "junit",
                "--report-dir", str(s.work_dir / "schemathesis"),
                "--output-sanitize", "true" if headers else "false",
            ]
            for h in headers:
                cmd += ["-H", h]
            if s.fuzz_extra_args:
                cmd += list(s.fuzz_extra_args)
            res = self.runner.run(cmd, timeout=s.fuzz_timeout_sec)
        finally:
            if server is not None:
                server.stop()

        combined = _redact(res.stdout + "\n" + res.stderr, secrets)
        curls = sorted({_cap(m.group(1).strip()) for m in _CURL_RE.finditer(combined)})
        failures = sorted({m.group(1).strip() for m in _FAIL_RE.finditer(combined)}
                          | {m.group(1).strip() for m in _FAIL_V3_RE.finditer(combined)})
        tail = _redact(res.tail(8000), secrets)
        server_tail = _redact(server.read_log(), secrets) if server is not None else ""

        if res.timed_out:
            return FuzzResult("error", "schemathesis timed out", curls, failures, tail, server_tail)
        if res.returncode == 0:
            summary = _redact(_summary_line(combined) or "all checks passed", secrets)
            return FuzzResult("passed", summary, [], [], tail, server_tail)
        summary = _redact(_summary_line(combined) or f"schemathesis exit code {res.returncode}", secrets)
        return FuzzResult("failed", summary, curls, failures, tail, server_tail)


def _resolve_headers(raw_headers: List[str]) -> Tuple[List[str], List[str]]:
    """Expand `${ENV_VAR}` placeholders, validate `Name: Value`, and collect secret substrings."""
    resolved: List[str] = []
    secrets: List[str] = []
    for raw in raw_headers:
        def _sub(m: re.Match) -> str:
            var = m.group(1)
            val = os.environ.get(var)
            if not val:
                raise ValueError(f"environment variable '{var}' is not set")
            secrets.append(val)
            return val

        expanded = _ENV_VAR_RE.sub(_sub, raw)
        if ":" not in expanded:
            raise ValueError(f"header must be 'Name: Value', got {raw!r}")
        name, val = expanded.split(":", 1)
        name, val = name.strip(), val.strip()
        if not name or not val:
            raise ValueError(f"header name and value must be non-empty, got {raw!r}")
        if name.lower() in SENSITIVE_HEADERS:
            secrets.append(val)
            if " " in val:
                secrets.append(val.split(None, 1)[1].strip())
        resolved.append(f"{name}: {val}")
    unique_secrets = sorted({s for s in secrets if s}, key=len, reverse=True)
    return resolved, unique_secrets


def _redact(text: str, secrets: List[str]) -> str:
    if not text or not secrets:
        return text
    for sec in secrets:
        text = text.replace(sec, "<REDACTED>")
    return text


def _wait_for_http_ready(base_url: str, health_path: str, timeout: int, still_alive) -> bool:
    url = base_url.rstrip("/") + "/" + health_path.lstrip("/")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not still_alive():
            return False
        try:
            resp = httpx.get(url, timeout=2.0, follow_redirects=True)
            if resp.status_code < 500:
                return True
        except httpx.HTTPError:
            pass
        time.sleep(0.5)
    return False


def _cap(line: str, limit: int = MAX_CURL_CHARS) -> str:
    """Fuzzers love 2000-char query strings; keep repro lines readable."""
    return line if len(line) <= limit else line[:limit] + f"... [{len(line) - limit} more chars]"


def _summary_line(text: str) -> str:
    for line in reversed(text.splitlines()):
        if re.search(r"\b(passed|failed|failures?|errors?)\b", line) and re.search(r"\d", line):
            return line.strip(" =")
    return ""


def _wait_for_port(base_url: str, timeout: int, still_alive) -> bool:
    parsed = urlparse(base_url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not still_alive():
            return False
        try:
            with socket.create_connection((host, port), timeout=1):
                return True
        except OSError:
            time.sleep(0.5)
    return False
