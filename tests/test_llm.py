import json
import types
from typing import List, Optional

import anthropic
import httpx
import pytest
from pydantic import BaseModel

from diff_api_agent.config import Settings
from diff_api_agent.llm import FALLBACK_BETA, LLMClient, LLMError, LLMRefusal, Usage, _strict_schema


class _SampleModel(BaseModel):
    name: str
    tags: List[str] = []
    note: Optional[str] = None


def _fake_usage(inp=10, out=5, cache_read=2, cache_write=3):
    return types.SimpleNamespace(
        input_tokens=inp,
        output_tokens=out,
        cache_read_input_tokens=cache_read,
        cache_creation_input_tokens=cache_write,
    )


def _fake_message(text: str, *, stop_reason: str = "end_turn", stop_details=None, usage=None):
    block = types.SimpleNamespace(type="text", text=text)
    return types.SimpleNamespace(
        content=[block],
        stop_reason=stop_reason,
        stop_details=stop_details,
        usage=usage or _fake_usage(),
    )


class _StreamCtx:
    def __init__(self, msg=None, exc=None):
        self._msg = msg
        self._exc = exc

    def __enter__(self):
        if self._exc is not None:
            raise self._exc
        return self

    def __exit__(self, *args):
        return False

    def get_final_message(self):
        return self._msg


class _FakeAnthropic:
    def __init__(self, outcomes):
        self._outcomes = list(outcomes)
        self.beta_calls = []
        self.std_calls = []

        outer = self

        class _StdMessages:
            def stream(self, **kwargs):
                outer.std_calls.append(kwargs)
                item = outer._outcomes.pop(0)
                return item if isinstance(item, _StreamCtx) else _StreamCtx(msg=item)

        class _BetaMessages:
            def stream(self, **kwargs):
                outer.beta_calls.append(kwargs)
                item = outer._outcomes.pop(0)
                return item if isinstance(item, _StreamCtx) else _StreamCtx(msg=item)

        self.messages = _StdMessages()
        self.beta = types.SimpleNamespace(messages=_BetaMessages())


def test_usage_add_accumulates_and_handles_missing():
    u = Usage()
    u.add(_fake_usage(10, 4, 1, 2))
    u.add(types.SimpleNamespace(input_tokens=None, output_tokens=6))
    assert u.calls == 2
    assert u.input_tokens == 10
    assert u.output_tokens == 10
    assert u.cache_read == 1
    assert u.cache_write == 2


def test_use_fallbacks_and_request_kwargs(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    s = Settings(model="claude-test", effort="medium", enable_fallbacks=True)
    llm = LLMClient(s, client=_FakeAnthropic([]))
    assert llm._use_fallbacks() is True

    kwargs = llm._request_kwargs("sys", "usr", {"type": "object"})
    assert kwargs["model"] == "claude-test"
    assert kwargs["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert kwargs["thinking"] == {"type": "adaptive"}
    assert kwargs["output_config"] == {
        "effort": "medium",
        "format": {"type": "json_schema", "schema": {"type": "object"}},
    }

    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://proxy.local")
    assert llm._use_fallbacks() is False

    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    llm_no_fb = LLMClient(Settings(enable_fallbacks=False), client=_FakeAnthropic([]))
    assert llm_no_fb._use_fallbacks() is False


def test_structured_success_uses_beta_vs_standard_stream(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    fake = _FakeAnthropic([_fake_message('{"name": "ok", "tags": ["a"], "note": null}')])
    llm = LLMClient(Settings(enable_fallbacks=True), client=fake)

    res = llm.structured("sys", "usr", _SampleModel)
    assert res == _SampleModel(name="ok", tags=["a"], note=None)
    assert llm.usage.calls == 1
    assert len(fake.beta_calls) == 1
    assert fake.beta_calls[0]["betas"] == [FALLBACK_BETA]
    assert fake.beta_calls[0]["fallbacks"] == "default"
    assert len(fake.std_calls) == 0

    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://proxy.local")
    fake2 = _FakeAnthropic([_fake_message('{"name": "proxy", "tags": [], "note": "hi"}')])
    llm2 = LLMClient(Settings(enable_fallbacks=True), client=fake2)
    res2 = llm2.structured("sys", "usr", _SampleModel)
    assert res2.name == "proxy"
    assert len(fake2.std_calls) == 1
    assert len(fake2.beta_calls) == 0


def test_structured_retries_validation_error_and_exhausts(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    fake = _FakeAnthropic([
        _fake_message('{"wrong": 1}'),
        _fake_message('{"name": "fixed", "tags": [], "note": null}'),
    ])
    llm = LLMClient(Settings(), client=fake)
    res = llm.structured("sys", "usr", _SampleModel, retries=1)
    assert res.name == "fixed"
    assert llm.usage.calls == 2
    assert len(fake.beta_calls[1]["messages"]) == 3
    assert "did not validate" in fake.beta_calls[1]["messages"][2]["content"]

    fake_fail = _FakeAnthropic([_fake_message("{bad"), _fake_message("{still_bad")])
    llm_fail = LLMClient(Settings(), client=fake_fail)
    with pytest.raises(LLMError, match="could not obtain valid structured output"):
        llm_fail.structured("sys", "usr", _SampleModel, retries=1)


def test_structured_refusal_and_max_tokens(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    refusal_msg = _fake_message(
        "",
        stop_reason="refusal",
        stop_details=types.SimpleNamespace(category="cyber"),
    )
    llm = LLMClient(Settings(), client=_FakeAnthropic([refusal_msg]))
    with pytest.raises(LLMRefusal, match="cyber"):
        llm.structured("sys", "usr", _SampleModel)

    trunc_msg = _fake_message('{"name":', stop_reason="max_tokens")
    llm2 = LLMClient(Settings(), client=_FakeAnthropic([trunc_msg]))
    with pytest.raises(LLMError, match="max_tokens"):
        llm2.structured("sys", "usr", _SampleModel)


def test_structured_maps_sdk_errors(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    req = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    resp_429 = httpx.Response(429, request=req)
    resp_500 = httpx.Response(500, request=req)

    for exc, pattern in [
        (anthropic.RateLimitError("slow down", response=resp_429, body=None), "rate limited"),
        (anthropic.APIStatusError("server err", response=resp_500, body=None), "API error 500"),
        (anthropic.APIConnectionError(message="net down", request=req), "connection error"),
    ]:
        llm = LLMClient(Settings(), client=_FakeAnthropic([_StreamCtx(exc=exc)]))
        with pytest.raises(LLMError, match=pattern):
            llm.structured("sys", "usr", _SampleModel)


def test_strict_schema_recurses_combinators():
    class Sub(BaseModel):
        v: int = 1

    class Top(BaseModel):
        sub_list: List[Sub]
        opt: Optional[Sub] = None

    schema = _strict_schema(Top.model_json_schema())
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == {"sub_list", "opt"}
    assert "title" not in schema
    assert schema["$defs"]["Sub"]["additionalProperties"] is False
    assert "default" not in schema["$defs"]["Sub"]["properties"]["v"]


def test_openai_backend_json_schema_and_cached_usage(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-123")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://api.example.test/v1")
    seen_payloads = []
    seen_headers = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(dict(request.headers))
        body = json.loads(request.content.decode())
        seen_payloads.append(body)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": "```json\n{\"name\": \"oa\", \"tags\": [\"x\"], \"note\": null}\n```"},
                    }
                ],
                "usage": {
                    "prompt_tokens": 120,
                    "completion_tokens": 30,
                    "prompt_tokens_details": {"cached_tokens": 80},
                },
            },
        )

    http = httpx.Client(transport=httpx.MockTransport(handler))
    s = Settings(provider="openai", model="gpt-4.1").resolve()
    llm = LLMClient(s, http_client=http)
    res = llm.structured("sys prompt", "user prompt", _SampleModel)

    assert res == _SampleModel(name="oa", tags=["x"], note=None)
    assert seen_headers[0]["authorization"] == "Bearer sk-test-123"
    assert seen_payloads[0]["model"] == "gpt-4.1"
    assert seen_payloads[0]["response_format"]["type"] == "json_schema"
    assert llm.usage.calls == 1
    assert llm.usage.input_tokens == 120
    assert llm.usage.output_tokens == 30
    assert llm.usage.cache_read == 80


def test_openai_backend_falls_back_from_json_schema_to_json_object(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    formats = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode())
        formats.append(body["response_format"]["type"])
        if body["response_format"]["type"] == "json_schema":
            return httpx.Response(400, json={"error": "json_schema unsupported"})
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": '{"name": "fb", "tags": [], "note": null}'}}]},
        )

    http = httpx.Client(transport=httpx.MockTransport(handler))
    llm = LLMClient(Settings(provider="openai", model="qwen2.5-coder"), http_client=http)
    res = llm.structured("sys", "usr", _SampleModel)

    assert res.name == "fb"
    assert formats == ["json_schema", "json_object"]


def test_openai_backend_retries_validation_refusal_length_and_errors():
    # Validation retry -> success
    calls = {"n": 0}

    def retry_handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        content = '{"bad": 1}' if calls["n"] == 1 else '{"name": "ok2", "tags": [], "note": null}'
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": content}}]})

    llm = LLMClient(Settings(provider="openai"), http_client=httpx.Client(transport=httpx.MockTransport(retry_handler)))
    assert llm.structured("sys", "usr", _SampleModel, retries=1).name == "ok2"
    assert calls["n"] == 2

    # Exhausted validation retries -> LLMError
    always_bad = httpx.MockTransport(
        lambda req: httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": "{}"}}]})
    )
    llm_bad = LLMClient(Settings(provider="openai"), http_client=httpx.Client(transport=always_bad))
    with pytest.raises(LLMError, match="could not obtain valid structured output"):
        llm_bad.structured("sys", "usr", _SampleModel, retries=1)

    # Refusal -> LLMRefusal
    refusal = httpx.MockTransport(
        lambda req: httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"refusal": "unsafe"}}]})
    )
    with pytest.raises(LLMRefusal, match="unsafe"):
        LLMClient(Settings(provider="openai"), http_client=httpx.Client(transport=refusal)).structured("s", "u", _SampleModel)

    # Length truncation -> LLMError
    trunc = httpx.MockTransport(
        lambda req: httpx.Response(200, json={"choices": [{"finish_reason": "length", "message": {"content": "{"}}]})
    )
    with pytest.raises(LLMError, match="max_tokens"):
        LLMClient(Settings(provider="openai"), http_client=httpx.Client(transport=trunc)).structured("s", "u", _SampleModel)

    # 429 / 500 / network error -> LLMError
    for transport, pattern in [
        (httpx.MockTransport(lambda r: httpx.Response(429, text="slow down")), "rate limited"),
        (httpx.MockTransport(lambda r: httpx.Response(500, text="server err")), "API error 500"),
        (httpx.MockTransport(lambda r: (_ for _ in ()).throw(httpx.ConnectError("down", request=r))), "connection error"),
    ]:
        with pytest.raises(LLMError, match=pattern):
            LLMClient(Settings(provider="openai"), http_client=httpx.Client(transport=transport)).structured(
                "s", "u", _SampleModel
            )
