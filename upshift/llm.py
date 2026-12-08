"""Model clients with token and cost accounting.

Claude goes through the Anthropic SDK (optionally a Token Harbor gateway via
``UPSHIFT_BASE_URL``). Grok goes through the xAI API at ``https://api.x.ai/v1``,
or through Azure AI Foundry's OpenAI-compatible ``/openai/v1`` route. All three
expose the same ``ask`` method: plain text, tool calls, and JSON-schema
structured output.
"""
from __future__ import annotations

import json
import socket
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field

import anthropic

from .config import CONFIG, resolve_provider

# USD per 1M tokens (input, output). First-party Anthropic rates, plus the
# Token Harbor gateway catalogue -- note its Claude rates match first-party,
# so routing Claude through the gateway saves nothing.
PRICING = {
    "claude-opus-5-5":   (4.00, 20.00),
    "claude-opus-5":     (5.00, 25.00),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-haiku-5-5":  (0.10, 0.50),
    # Token Harbor gateway (prefix "tokenharbor/")
    "tokenharbor/claude-opus-5.5":   (4.00, 20.00),
    "tokenharbor/claude-sonnet-5.5": (2.00, 10.00),
    "tokenharbor/muse-spark-1-3":    (1.25,  4.25),
    "tokenharbor/glm-5.3":           (1.40,  4.40),
    "tokenharbor/grok-4.7":          (2.00,  6.00),
    "tokenharbor/qwen3.8-max":       (2.00,  6.00),
    "tokenharbor/kimi-k3":           (3.00, 15.00),
}

# Token Harbor returns bare model ids (no "tokenharbor/" prefix) from /v1/models.
# A ":free" suffix means the campaign/free-tier route, which is never billed.
GATEWAY_PRICING = {
    "deepseek-v4.1-flash": (0.28, 0.42),
    "deepseek-v4-flash":   (0.28, 0.42),
    "deepseek-v4-pro":     (1.00,  3.00),
    "deepseek-v3.2":       (0.28,  0.42),
    "gemini-3.8-flash":    (0.50,  3.00),
    "glm-5.3":             (1.40,  4.40),
    "grok-4.7":            (2.00,  6.00),
    "qwen3.8-max":         (2.00,  6.00),
    "muse-spark-1-3":      (1.25,  4.25),
}

# xAI list prices, USD per 1M tokens: (input, output, cached input).
# Prompts at or above 200k tokens are billed at 2x on every token in the
# request. Source: https://docs.x.ai/docs/models (text models, Dec 2026).
# Image, video and voice models are omitted; the agent only sends source.
XAI_PRICING = {
    "grok-4.7": (2.00, 6.00, 0.50),
    "grok-4.6": (2.00, 6.00, 0.50),
    "grok-4.5": (2.00, 6.00, 0.30),
    "grok-4.3": (1.25, 2.50, 0.20),
    "grok-4.20-0309-reasoning": (1.25, 2.50, 0.20),
    "grok-4.20-0309-non-reasoning": (1.25, 2.50, 0.20),
    "grok-4.20-multi-agent-0309": (1.25, 2.50, 0.20),
}
XAI_LONG_CONTEXT_AT = 200_000
DEFAULT_GROK_MODEL = "grok-4.7"

# reasoning_effort values each model accepts. grok-4.20 reasoning and
# non-reasoning snapshots reject the field. Source:
# https://docs.x.ai/docs/guides/reasoning
_REASONING_EFFORT: dict[str, tuple[str, ...]] = {
    "grok-4.7": ("low", "medium", "high", "xhigh"),
    "grok-4.6": ("low", "medium", "high", "xhigh"),
    "grok-4.5": ("low", "medium", "high"),
    "grok-4.3": ("none", "low", "medium"),
    "grok-4.20-multi-agent-0309": ("low", "medium", "high", "xhigh"),
}
_EFFORT_ORDER = ("xhigh", "high", "medium", "low", "none")

CACHE_READ_DISCOUNT = 0.05   # cache reads bill at $0.20/MTok on opus-5-5
CACHE_WRITE_MULTIPLIER = 1.25

# OpenAI finish_reason -> the stop_reason the agent already branches on.
# "length" must become "max_tokens" or a truncated file is applied as a patch.
_FINISH_REASON = {
    "stop": "end_turn",
    "length": "max_tokens",
    "tool_calls": "tool_use",
    "content_filter": "refusal",
}


def rates(model: str) -> tuple[float, float]:
    """(input, output) USD per 1M tokens for any model id we might be given.

    Grok rates are the short-context xAI list price. Cached-input and the
    200k long-context multiplier are applied by :func:`xai_cost`.
    """
    if model.endswith(":free"):
        return (0.0, 0.0)          # campaign route - never billed
    key = model.removeprefix("tokenharbor/")
    if key in PRICING:
        return PRICING[key]
    if model in PRICING:
        return PRICING[model]
    if key in GATEWAY_PRICING:
        return GATEWAY_PRICING[key]
    if key in XAI_PRICING:
        inp, out, _cached = XAI_PRICING[key]
        return (inp, out)
    if key.startswith("grok"):
        inp, out, _cached = XAI_PRICING[DEFAULT_GROK_MODEL]
        return (inp, out)
    return PRICING["claude-opus-5-5"]


def xai_rates(model: str) -> tuple[float, float, float]:
    """(input, output, cached input) USD per 1M tokens, short-context."""
    key = model.removeprefix("tokenharbor/")
    if key in XAI_PRICING:
        return XAI_PRICING[key]
    return XAI_PRICING[DEFAULT_GROK_MODEL]


def xai_cost(model: str, fresh: int, cached: int, output: int) -> float:
    """USD for one xAI call. Prompts of 200k tokens or more bill at 2x."""
    inp, out, cache = xai_rates(model)
    if fresh + cached >= XAI_LONG_CONTEXT_AT:
        inp *= 2
        out *= 2
        cache *= 2
    return round((fresh * inp + cached * cache + output * out) / 1_000_000, 6)


def azure_openai_base(endpoint: str) -> str:
    """Foundry resource or project URL -> OpenAI-compatible ``/openai/v1`` root.

    Accepts ``https://<resource>.services.ai.azure.com``, a project URL
    ``.../api/projects/<name>``, or a base that already ends in ``/openai/v1``.
    """
    endpoint = (endpoint or "").strip().rstrip("/")
    if not endpoint:
        return ""
    if endpoint.endswith("/openai/v1"):
        return endpoint
    return endpoint + "/openai/v1"


def azure_deployment_name(model: str) -> str:
    """Catalog id -> the deployment name Foundry assigns Grok.

    On Foundry, ``grok-4.7`` is deployed as ``grok-4-7``. Ids that are already
    hyphenated (``grok-4-1-fast-reasoning``) are unchanged. Set
    ``AZURE_AI_DEPLOYMENT`` when the deployment name does not follow this.
    """
    return model.replace(".", "-")


def reasoning_effort_for(model: str, effort: str) -> str | None:
    """Map an agent effort label onto a value this Grok model accepts.

    Returns None when the model rejects ``reasoning_effort`` (sending it is
    an HTTP 400). A request for a level the model does not have is clamped
    toward a weaker level, then toward a stronger one.
    """
    allowed = _REASONING_EFFORT.get(model)
    if not allowed:
        return None
    if effort in allowed:
        return effort
    if effort in _EFFORT_ORDER:
        start = _EFFORT_ORDER.index(effort)
        for candidate in _EFFORT_ORDER[start:]:
            if candidate in allowed:
                return candidate
        for candidate in reversed(_EFFORT_ORDER[:start]):
            if candidate in allowed:
                return candidate
        return None
    for candidate in ("high", "medium", "low", "xhigh", "none"):
        if candidate in allowed:
            return candidate
    return None


@dataclass
class ToolSpec:
    """One function the model may call. ``parameters`` is a JSON Schema."""

    name: str
    description: str = ""
    parameters: dict = field(default_factory=dict)
    strict: bool = False


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict


@dataclass
class LLMResult:
    text: str
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    cost_usd: float = 0.0
    stop_reason: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)


def to_anthropic_format(response_format: dict) -> dict:
    """OpenAI/xAI ``response_format`` -> Anthropic ``output_config.format``."""
    if response_format.get("type") == "json_schema" and "json_schema" in response_format:
        schema = (response_format.get("json_schema") or {}).get("schema") or {}
        return {"type": "json_schema", "schema": schema}
    if response_format.get("type") == "json_schema" and "schema" in response_format:
        return {"type": "json_schema", "schema": response_format["schema"]}
    return response_format


def to_xai_response_format(response_format: dict) -> dict:
    """Accept the OpenAI wrapper or Anthropic's flatter ``{type, schema}``."""
    if response_format.get("type") == "json_schema" and "schema" in response_format \
            and "json_schema" not in response_format:
        return {
            "type": "json_schema",
            "json_schema": {
                "name": response_format.get("name") or "response",
                "strict": True,
                "schema": response_format["schema"],
            },
        }
    return response_format


def tool_to_openai(spec: ToolSpec) -> dict:
    function: dict = {
        "name": spec.name,
        "description": spec.description,
        "parameters": spec.parameters or {"type": "object", "properties": {}},
    }
    if spec.strict:
        function["strict"] = True
    return {"type": "function", "function": function}


def tool_to_anthropic(spec: ToolSpec) -> dict:
    tool: dict = {
        "name": spec.name,
        "description": spec.description,
        "input_schema": spec.parameters or {"type": "object", "properties": {}},
    }
    if spec.strict:
        tool["strict"] = True
    return tool


def openai_tool_choice(choice: str | None) -> str | dict:
    if choice is None or choice == "auto":
        return "auto"
    if choice in {"none", "required"}:
        return choice
    return {"type": "function", "function": {"name": choice}}


def anthropic_tool_choice(choice: str | None) -> dict:
    if choice is None or choice == "auto":
        return {"type": "auto"}
    if choice == "none":
        return {"type": "none"}
    if choice in {"required", "any"}:
        return {"type": "any"}
    return {"type": "tool", "name": choice}


def _as_dict(value) -> dict:
    if value is None:
        return {}
    if isinstance(value, dict):
        return value
    if hasattr(value, "model_dump"):
        return value.model_dump()
    if hasattr(value, "dict") and callable(value.dict):
        dumped = value.dict()
        if isinstance(dumped, dict):
            return dumped
    return {"_raw": value}


def _parse_arguments(raw) -> dict:
    if raw is None or raw == "":
        return {}
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return {"_raw": raw}
        return parsed if isinstance(parsed, dict) else {"_raw": parsed}
    return {"_raw": raw}


def _openai_text(content) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict) and part.get("type") in (None, "text", "output_text"):
                parts.append(part.get("text") or "")
        return "".join(parts)
    return str(content)


class Claude:
    """Anthropic Messages client. Gateway models share it via ``base_url``."""

    provider = "anthropic"

    def __init__(self, model: str | None = None, base_url: str | None = None):
        self.model = model or CONFIG.model
        url = base_url if base_url is not None else CONFIG.base_url
        self.base_url = url or ""
        kwargs = {"api_key": CONFIG.anthropic_api_key or None}
        if self.base_url:
            kwargs["base_url"] = self.base_url
        self.client = anthropic.Anthropic(**kwargs)

    @property
    def is_claude(self) -> bool:
        return "claude" in self.model.lower()

    @property
    def supports_tools(self) -> bool:
        return True

    @property
    def supports_json_schema(self) -> bool:
        """First-party Claude accepts ``output_config.format``.

        A gateway pointed at by ``UPSHIFT_BASE_URL`` speaks the Messages API
        but does not necessarily implement structured outputs, so the lesson
        call keeps the plain-text JSON prompt on that path.
        """
        return self.is_claude and not self.base_url

    def _price(self, usage) -> float:
        inp, out = rates(self.model)
        fresh = getattr(usage, "input_tokens", 0) or 0
        cread = getattr(usage, "cache_read_input_tokens", 0) or 0
        cwrite = getattr(usage, "cache_creation_input_tokens", 0) or 0
        output = getattr(usage, "output_tokens", 0) or 0
        return round(
            (fresh * inp
             + cread * inp * CACHE_READ_DISCOUNT
             + cwrite * inp * CACHE_WRITE_MULTIPLIER
             + output * out) / 1_000_000,
            6,
        )

    def ask(
        self,
        system: str,
        user: str,
        effort: str = "high",
        max_tokens: int = 32000,
        cache_system: bool = True,
        tools: list[ToolSpec] | None = None,
        response_format: dict | None = None,
        tool_choice: str | None = None,
    ) -> LLMResult:
        """One streamed request. Streaming avoids HTTP timeouts on big files.

        The system prompt is cached: it is identical for every file in a run,
        so files 2..N read it from cache instead of paying for it again.
        ``tools`` and ``response_format`` are the same arguments :class:`Grok`
        accepts. ``response_format`` is the OpenAI/xAI JSON-schema wrapper.
        """
        system_blocks = [{"type": "text", "text": system}]
        # Prompt caching, adaptive thinking and effort are Claude features. A
        # gateway serving Qwen/GLM/Grok over an Anthropic-shaped endpoint will
        # reject or silently ignore them, so only send them to a Claude model.
        if cache_system and self.is_claude:
            system_blocks[0]["cache_control"] = {"type": "ephemeral"}

        params = dict(
            model=self.model,
            max_tokens=max_tokens,
            system=system_blocks,
            messages=[{"role": "user", "content": user}],
        )
        if self.is_claude:
            params["thinking"] = {"type": "adaptive"}
            output_config: dict = {"effort": effort}
            if response_format is not None:
                output_config["format"] = to_anthropic_format(response_format)
            params["output_config"] = output_config
        elif response_format is not None:
            params["output_config"] = {"format": to_anthropic_format(response_format)}
        if tools:
            params["tools"] = [tool_to_anthropic(spec) for spec in tools]
            params["tool_choice"] = anthropic_tool_choice(tool_choice)

        with self.client.messages.stream(**params) as stream:
            message = stream.get_final_message()

        text_parts: list[str] = []
        tool_calls: list[ToolCall] = []
        for block in message.content:
            if block.type == "text":
                text_parts.append(block.text)
            elif block.type == "tool_use":
                tool_calls.append(ToolCall(
                    id=block.id, name=block.name, arguments=_as_dict(block.input),
                ))
        text = "".join(text_parts)
        usage = message.usage
        return LLMResult(
            text=text,
            input_tokens=getattr(usage, "input_tokens", 0) or 0,
            output_tokens=getattr(usage, "output_tokens", 0) or 0,
            cache_read_tokens=getattr(usage, "cache_read_input_tokens", 0) or 0,
            cache_write_tokens=getattr(usage, "cache_creation_input_tokens", 0) or 0,
            cost_usd=self._price(usage),
            stop_reason=message.stop_reason or "",
            tool_calls=tool_calls,
        )


class Grok:
    """xAI chat completions. OpenAI-compatible, ``https://api.x.ai/v1``."""

    provider = "xai"
    # A silent socket is a hung call, not a long answer: completed calls in
    # this agent return within a couple of minutes. Retry below covers a
    # timeout without sitting on one request for an hour.
    timeout = 240
    supports_tools = True
    supports_json_schema = True
    auth = "bearer"
    error_name = "xAI API"
    key_env = "XAI_API_KEY"

    def __init__(
        self,
        model: str | None = None,
        base_url: str | None = None,
        api_key: str | None = None,
    ):
        self.model = model or CONFIG.model
        if base_url is None:
            url = CONFIG.xai_base_url or "https://api.x.ai/v1"
        else:
            url = base_url
        self.base_url = url.rstrip("/")
        self.api_key = CONFIG.xai_api_key if api_key is None else api_key

    def _request_model(self) -> str:
        """Value of the JSON ``model`` field. Azure sends the deployment name."""
        return self.model

    def ask(
        self,
        system: str,
        user: str,
        effort: str = "high",
        max_tokens: int = 32000,
        cache_system: bool = True,
        tools: list[ToolSpec] | None = None,
        response_format: dict | None = None,
        tool_choice: str | None = None,
    ) -> LLMResult:
        """One chat completion.

        ``cache_system`` is accepted so callers do not branch on the provider.
        xAI caches prompts itself; there is no Anthropic ``cache_control`` flag.
        ``effort`` is sent as ``reasoning_effort`` only for models that accept
        it. ``max_tokens`` is sent as ``max_completion_tokens`` (the visible
        reply; reasoning tokens are not counted against it). Tool calls come
        back on :attr:`LLMResult.tool_calls` with arguments already parsed.
        Structured output is ``response_format`` with ``type: json_schema``,
        and the JSON text is :attr:`LLMResult.text`.
        """
        del cache_system  # xAI has no per-block cache_control
        messages = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": user})
        # max_tokens is deprecated on this endpoint. max_completion_tokens
        # bounds the visible reply only; reasoning tokens are extra, which is
        # what the agent wants when it caps a migrated file.
        payload: dict = {
            "model": self._request_model(),
            "messages": messages,
            "max_completion_tokens": max_tokens,
        }
        effort_value = reasoning_effort_for(self.model, effort)
        if effort_value:
            payload["reasoning_effort"] = effort_value
        if tools:
            payload["tools"] = [tool_to_openai(spec) for spec in tools]
            payload["tool_choice"] = openai_tool_choice(tool_choice)
        if response_format is not None:
            payload["response_format"] = to_xai_response_format(response_format)
        data = self._post(payload)
        return self._parse(data)

    def _post(self, payload: dict) -> dict:
        if not self.api_key:
            raise RuntimeError(f"{self.key_env} is not set")
        if not self.base_url:
            raise RuntimeError(f"{self.error_name} base URL is not set")
        url = f"{self.base_url}/chat/completions"
        body = json.dumps(payload).encode()
        delay = 2.0
        raw = ""
        for attempt in range(3):
            req = urllib.request.Request(
                url, data=body, headers=self._headers(), method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    raw = resp.read().decode()
                break
            except urllib.error.HTTPError as exc:
                detail = self._redact(exc.read().decode("utf-8", errors="replace")[:2000])
                err = RuntimeError(f"{self.error_name} {exc.code} for {self.model}: {detail}")
                # One migration is a long sequence of calls. A 429 should wait
                # and continue the same pass, not abort it.
                if exc.code not in (429, 503) or attempt == 2:
                    raise err from exc
                wait = delay
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                if retry_after:
                    try:
                        wait = min(float(retry_after), 60.0)
                    except ValueError:
                        wait = delay
                time.sleep(wait)
                delay = min(delay * 2, 60.0)
            except (urllib.error.URLError, TimeoutError, socket.timeout) as exc:
                reason = getattr(exc, "reason", exc)
                if attempt == 2:
                    raise RuntimeError(
                        f"{self.error_name} request failed for {self.model}: {reason}"
                    ) from exc
                time.sleep(delay)
                delay = min(delay * 2, 30.0)
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"{self.error_name} returned non-JSON for {self.model}") from exc

    def _headers(self) -> dict:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if self.auth == "api-key":
            headers["api-key"] = self.api_key
        else:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def _redact(self, text: str) -> str:
        if self.api_key and self.api_key in text:
            return text.replace(self.api_key, "[redacted]")
        return text

    def _parse(self, data: dict) -> LLMResult:
        choices = data.get("choices") or []
        if not choices:
            raise RuntimeError(
                f"{self.error_name} returned no choices for {self.model}: "
                f"{self._redact(json.dumps(data)[:500])}"
            )
        choice = choices[0]
        message = choice.get("message") or {}
        text = _openai_text(message.get("content"))
        if not text and message.get("refusal"):
            text = str(message["refusal"])
        tool_calls = []
        for call in message.get("tool_calls") or []:
            fn = call.get("function") or {}
            tool_calls.append(ToolCall(
                id=str(call.get("id") or ""),
                name=str(fn.get("name") or ""),
                arguments=_parse_arguments(fn.get("arguments")),
            ))
        usage = data.get("usage") or {}
        prompt = int(usage.get("prompt_tokens") or 0)
        output = int(usage.get("completion_tokens") or 0)
        details = usage.get("prompt_tokens_details") or {}
        cached = int(details.get("cached_tokens") or 0) if isinstance(details, dict) else 0
        if cached > prompt:
            fresh, cache_read = prompt, cached
        else:
            fresh, cache_read = prompt - cached, cached
        finish = choice.get("finish_reason") or ""
        # 10_000_000_000 ticks = $1. Prefer the API's own cost when it sends one.
        ticks = usage.get("cost_in_usd_ticks")
        if isinstance(ticks, int) and ticks >= 0:
            cost = round(ticks / 10_000_000_000, 6)
        else:
            cost = xai_cost(self.model, fresh, cache_read, output)
        return LLMResult(
            text=text,
            input_tokens=fresh,
            output_tokens=output,
            cache_read_tokens=cache_read,
            cache_write_tokens=0,
            cost_usd=cost,
            stop_reason=_FINISH_REASON.get(finish, finish),
            tool_calls=tool_calls,
        )


class AzureGrok(Grok):
    """Grok on Azure AI Foundry. Same chat body as :class:`Grok`, ``api-key`` auth.

    The Foundry ``model`` field is the deployment name (``grok-4-7``), not the
    catalog id (``grok-4.7``). ``self.model`` stays the catalog id so pricing
    and run records still say ``grok-4.7``.
    """

    provider = "azure"
    auth = "api-key"
    error_name = "Azure AI API"
    key_env = "AZURE_AI_API_KEY"

    def __init__(
        self,
        model: str | None = None,
        base_url: str | None = None,
        api_key: str | None = None,
        deployment: str | None = None,
    ):
        chosen = model or CONFIG.model
        endpoint = CONFIG.azure_endpoint if base_url is None else base_url
        key = CONFIG.azure_api_key if api_key is None else api_key
        super().__init__(model=chosen, base_url=azure_openai_base(endpoint or ""), api_key=key)
        explicit = CONFIG.azure_deployment if deployment is None else deployment
        self.deployment = explicit or azure_deployment_name(chosen)

    def _request_model(self) -> str:
        return self.deployment


def make_client(model: str | None = None, base_url: str | None = None):
    """The client for ``model``, or for the configured default when omitted.

    An explicit model id selects its provider from the id alone (``grok*`` ->
    xAI, anything else including ``tokenharbor/grok-4.7`` -> Anthropic).
    Azure AI Foundry is selected only for the configured default, when
    ``UPSHIFT_PROVIDER=azure`` or when ``AZURE_AI_ENDPOINT`` and
    ``AZURE_AI_API_KEY`` are set and ``XAI_API_KEY`` is not.
    """
    if model is None:
        chosen = CONFIG.model
        provider = CONFIG.provider
    else:
        chosen = model
        provider = resolve_provider(chosen, "")
    if provider == "azure":
        return AzureGrok(model=chosen, base_url=base_url)
    if provider == "xai":
        return Grok(model=chosen, base_url=base_url)
    return Claude(model=chosen, base_url=base_url)
