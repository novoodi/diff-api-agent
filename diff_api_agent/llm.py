"""Thin multi-provider LLM wrapper used by every module (Anthropic + OpenAI-compatible).

Design notes
------------
* BYOK: reads `ANTHROPIC_API_KEY` / `ANTHROPIC_BASE_URL` or `OPENAI_API_KEY` /
  `OPENAI_BASE_URL` from the environment, supporting Claude, OpenAI, Gemini's
  OpenAI-compatible endpoint, LiteLLM, vLLM, and Ollama without vendor lock-in.
* Streaming + `get_final_message()` on Anthropic; `response_format` JSON Schema
  with automatic `json_object` fallback on OpenAI-compatible endpoints.
* Structured outputs + pydantic validation: every module gets a typed object
  back, never free text it has to regex.
* Refusal fallbacks are enabled by default on the direct Claude API (opt-out
  with `enable_fallbacks=False`); skipped automatically behind a proxy.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Type, TypeVar

import anthropic
import httpx
from pydantic import BaseModel, ValidationError

from .config import Settings

log = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)

FALLBACK_BETA = "server-side-fallback-2026-07-01"
_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*\n?(.*?)\n?\s*```\s*$", re.DOTALL)


class LLMError(RuntimeError):
    pass


class LLMRefusal(LLMError):
    pass


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read: int = 0
    cache_write: int = 0
    calls: int = 0

    def add(self, usage: Any) -> None:
        self.calls += 1
        self.input_tokens += getattr(usage, "input_tokens", 0) or 0
        self.output_tokens += getattr(usage, "output_tokens", 0) or 0
        self.cache_read += getattr(usage, "cache_read_input_tokens", 0) or 0
        self.cache_write += getattr(usage, "cache_creation_input_tokens", 0) or 0

    def add_openai(self, usage: Optional[Dict[str, Any]]) -> None:
        self.calls += 1
        if not usage:
            return
        self.input_tokens += usage.get("prompt_tokens") or 0
        self.output_tokens += usage.get("completion_tokens") or 0
        details = usage.get("prompt_tokens_details") or {}
        if isinstance(details, dict):
            self.cache_read += details.get("cached_tokens") or 0


@dataclass
class LLMClient:
    settings: Settings
    client: Any = None
    http_client: Optional[httpx.Client] = None
    usage: Usage = field(default_factory=Usage)

    def _anthropic_client(self) -> anthropic.Anthropic:
        if self.client is None:
            self.client = anthropic.Anthropic()
        return self.client

    def _http_client(self) -> httpx.Client:
        if self.http_client is None:
            self.http_client = httpx.Client(timeout=300.0)
        return self.http_client

    # ------------------------------------------------------------------ core
    def _request_kwargs(self, system: str, user: str, schema: dict) -> dict:
        kwargs: dict = dict(
            model=self.settings.resolved_model,
            max_tokens=self.settings.max_output_tokens,
            # stable system prompt first -> cacheable prefix across loop iterations
            system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            messages=[{"role": "user", "content": user}],
            thinking={"type": "adaptive"},
            output_config={
                "effort": self.settings.effort,
                "format": {"type": "json_schema", "schema": schema},
            },
        )
        return kwargs

    def _use_fallbacks(self) -> bool:
        return self.settings.enable_fallbacks and self.settings.uses_anthropic_api

    def _stream_final(self, kwargs: dict) -> anthropic.types.Message:
        cli = self._anthropic_client()
        if self._use_fallbacks():
            with cli.beta.messages.stream(
                betas=[FALLBACK_BETA], fallbacks="default", **kwargs
            ) as stream:
                return stream.get_final_message()
        with cli.messages.stream(**kwargs) as stream:
            return stream.get_final_message()

    def structured(self, system: str, user: str, model_cls: Type[T], retries: int = 2) -> T:
        """Call the configured LLM provider and return a validated `model_cls` instance."""
        schema = _strict_schema(model_cls.model_json_schema())
        if self.settings.resolved_provider == "openai":
            return self._structured_openai(system, user, model_cls, schema, retries)
        return self._structured_anthropic(system, user, model_cls, schema, retries)

    def _structured_anthropic(
        self, system: str, user: str, model_cls: Type[T], schema: dict, retries: int
    ) -> T:
        kwargs = self._request_kwargs(system, user, schema)
        last_err: Optional[Exception] = None
        for attempt in range(retries + 1):
            try:
                message = self._stream_final(kwargs)
            except anthropic.RateLimitError as exc:
                raise LLMError(f"rate limited: {exc.message}") from exc
            except anthropic.APIStatusError as exc:
                raise LLMError(f"API error {exc.status_code}: {exc.message}") from exc
            except anthropic.APIConnectionError as exc:
                raise LLMError(f"connection error: {exc}") from exc

            self.usage.add(message.usage)
            if message.stop_reason == "refusal":
                details = getattr(message, "stop_details", None)
                category = getattr(details, "category", None) if details else None
                raise LLMRefusal(f"model refused the request (category={category})")
            if message.stop_reason == "max_tokens":
                raise LLMError("response truncated by max_tokens; raise max_output_tokens")

            text = "".join(b.text for b in message.content if b.type == "text")
            try:
                return model_cls.model_validate_json(text)
            except ValidationError as exc:
                last_err = exc
                log.warning("structured output failed validation (attempt %d): %s", attempt + 1, exc)
                # tell the model exactly what was wrong and try once more
                kwargs["messages"] = [
                    {"role": "user", "content": user},
                    {"role": "assistant", "content": text},
                    {"role": "user", "content": f"The JSON did not validate:\n{exc}\nReturn corrected JSON only."},
                ]
        raise LLMError(f"could not obtain valid structured output: {last_err}")

    def _structured_openai(
        self, system: str, user: str, model_cls: Type[T], schema: dict, retries: int
    ) -> T:
        url = f"{self.settings.openai_base_url.rstrip('/')}/chat/completions"
        headers: Dict[str, str] = {"Content-Type": "application/json"}
        if self.settings.openai_api_key:
            headers["Authorization"] = f"Bearer {self.settings.openai_api_key}"

        use_json_schema = True
        conv_messages: List[Dict[str, str]] = [{"role": "user", "content": user}]
        last_err: Optional[Exception] = None
        http = self._http_client()

        for attempt in range(retries + 1):
            while True:
                sys_content = (
                    system
                    if use_json_schema
                    else f"{system}\n\nReturn ONLY a valid JSON object matching this JSON Schema:\n{json.dumps(schema)}"
                )
                fmt: Dict[str, Any] = (
                    {
                        "type": "json_schema",
                        "json_schema": {"name": model_cls.__name__, "strict": True, "schema": schema},
                    }
                    if use_json_schema
                    else {"type": "json_object"}
                )
                payload = {
                    "model": self.settings.resolved_model,
                    "max_tokens": self.settings.max_output_tokens,
                    "messages": [{"role": "system", "content": sys_content}, *conv_messages],
                    "response_format": fmt,
                }
                try:
                    resp = http.post(url, headers=headers, json=payload)
                except httpx.HTTPError as exc:
                    raise LLMError(f"connection error: {exc}") from exc

                if resp.status_code == 400 and use_json_schema:
                    log.info("endpoint rejected json_schema (400); falling back to json_object")
                    use_json_schema = False
                    continue
                if resp.status_code == 429:
                    raise LLMError(f"rate limited: {resp.text[:300]}")
                if resp.status_code >= 400:
                    raise LLMError(f"API error {resp.status_code}: {resp.text[:300]}")
                break

            data = resp.json()
            self.usage.add_openai(data.get("usage"))
            choices = data.get("choices") or []
            if not choices:
                raise LLMError("OpenAI-compatible response contained no choices")
            choice = choices[0]
            message = choice.get("message") or {}
            if message.get("refusal"):
                raise LLMRefusal(f"model refused the request ({message['refusal']})")
            if choice.get("finish_reason") == "length":
                raise LLMError("response truncated by max_tokens; raise max_output_tokens")

            raw_text = message.get("content") or ""
            text = _strip_json_fences(raw_text)
            try:
                return model_cls.model_validate_json(text)
            except ValidationError as exc:
                last_err = exc
                log.warning("structured output failed validation (attempt %d): %s", attempt + 1, exc)
                conv_messages = [
                    {"role": "user", "content": user},
                    {"role": "assistant", "content": raw_text},
                    {"role": "user", "content": f"The JSON did not validate:\n{exc}\nReturn corrected JSON only."},
                ]
        raise LLMError(f"could not obtain valid structured output: {last_err}")


def _strip_json_fences(text: str) -> str:
    m = _FENCE_RE.match(text)
    return m.group(1).strip() if m else text.strip()


def _strict_schema(schema: dict) -> dict:
    """Make a pydantic schema acceptable for `output_config.format`.

    Structured outputs want `additionalProperties: false` on every object and
    every property listed in `required`. Pydantic already emits `$defs`, which
    the API supports.
    """
    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if node.get("type") == "object" and "properties" in node:
                node["additionalProperties"] = False
                node["required"] = list(node["properties"].keys())
            for key in ("properties", "$defs"):
                if key in node:
                    for sub in node[key].values():
                        walk(sub)
            for key in ("items", "anyOf", "allOf", "oneOf"):
                if key in node:
                    sub = node[key]
                    if isinstance(sub, list):
                        for s in sub:
                            walk(s)
                    else:
                        walk(sub)
            # pydantic emits `default`; harmless but keep schema minimal
            node.pop("default", None)
            node.pop("title", None)
    walk(schema)
    return schema


def estimate_tokens(text: str) -> int:
    """Cheap upper-bound estimate used only for the context budget guard."""
    return max(1, len(text) // 3)


def dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True, default=str)
