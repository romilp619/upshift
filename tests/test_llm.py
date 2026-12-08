"""Grok provider: xAI chat completions, tool calls, structured output.

HTTP is mocked. Nothing in this file calls api.x.ai.
"""
from __future__ import annotations

import io
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from upshift.config import Config  # noqa: E402
from upshift.llm import (  # noqa: E402
    DEFAULT_GROK_MODEL,
    XAI_PRICING,
    AzureGrok,
    Claude,
    Grok,
    ToolSpec,
    azure_deployment_name,
    azure_openai_base,
    make_client,
    rates,
    reasoning_effort_for,
    xai_cost,
)
from upshift.prompts import LESSON_RESPONSE_FORMAT  # noqa: E402


DOCUMENTED_GROK_IDS = {
    "grok-4.7",
    "grok-4.6",
    "grok-4.5",
    "grok-4.3",
    "grok-4.20-0309-reasoning",
    "grok-4.20-0309-non-reasoning",
    "grok-4.20-multi-agent-0309",
}

LESSON_SCHEMA = {
    "type": "object",
    "properties": {
        "fact": {"type": "string"},
        "scope": {"type": "string"},
    },
    "required": ["fact", "scope"],
    "additionalProperties": False,
}


class _Body(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _response(payload: dict, status: int = 200):
    body = json.dumps(payload).encode()

    def urlopen(req, timeout=None):
        urlopen.last = {"req": req, "timeout": timeout}
        if status >= 400:
            raise urllib.error.HTTPError(req.full_url, status, "err", {}, io.BytesIO(body))
        return _Body(body)

    return urlopen


def _completion(**overrides):
    data = {
        "choices": [{
            "message": {"role": "assistant", "content": "print('ok')\n"},
            "finish_reason": "stop",
        }],
        "usage": {
            "prompt_tokens": 1000,
            "completion_tokens": 1000,
            "prompt_tokens_details": {"cached_tokens": 0},
        },
    }
    data.update(overrides)
    return data


def test_documented_model_ids_match_xai_pricing_table():
    assert set(XAI_PRICING) == DOCUMENTED_GROK_IDS
    assert DEFAULT_GROK_MODEL == "grok-4.7"
    assert rates("grok-4.7") == (2.0, 6.0)
    assert rates("grok-4.3") == (1.25, 2.5)
    # A newer grok id we have not priced yet must not fall through to Opus.
    assert rates("grok-9") == rates("grok-4.7")


def test_xai_cost_cache_and_long_context():
    # 1k fresh at $2, 1k cached at $0.50, 1k output at $6.
    assert xai_cost("grok-4.7", 1_000, 1_000, 1_000) == 0.0085
    # 200k prompt tokens bills the whole request at 2x ($4 / 1M).
    assert xai_cost("grok-4.7", 200_000, 0, 0) == 0.8
    assert xai_cost("grok-4.5", 1_000, 1_000, 0) == round((2.0 + 0.30) / 1000, 6)


def test_reasoning_effort_is_clamped_to_what_the_model_accepts():
    assert reasoning_effort_for("grok-4.7", "high") == "high"
    assert reasoning_effort_for("grok-4.7", "low") == "low"
    assert reasoning_effort_for("grok-4.3", "high") == "medium"
    assert reasoning_effort_for("grok-4.5", "xhigh") == "high"
    # "none" is a 400 on grok-4.7; clamp to the weakest level it allows.
    assert reasoning_effort_for("grok-4.7", "none") == "low"
    assert reasoning_effort_for("grok-4.20-0309-reasoning", "high") is None
    assert reasoning_effort_for("grok-4.20-0309-non-reasoning", "low") is None
    assert reasoning_effort_for("grok-4.20-multi-agent-0309", "high") == "high"


def test_grok_request_shape_and_usage(monkeypatch):
    monkeypatch.setattr(urllib.request, "urlopen", _response(_completion()))
    grok = Grok(model="grok-4.7", api_key="xai-test", base_url="https://api.x.ai/v1")
    result = grok.ask("system text", "user text", effort="high", max_tokens=32000)

    req = urllib.request.urlopen.last["req"]
    assert req.full_url == "https://api.x.ai/v1/chat/completions"
    assert req.get_method() == "POST"
    assert req.get_header("Authorization") == "Bearer xai-test"
    assert urllib.request.urlopen.last["timeout"] == 240
    body = json.loads(req.data.decode())
    assert body["model"] == "grok-4.7"
    assert body["messages"] == [
        {"role": "system", "content": "system text"},
        {"role": "user", "content": "user text"},
    ]
    assert body["max_completion_tokens"] == 32000
    assert "max_tokens" not in body
    assert body["reasoning_effort"] == "high"
    assert "tools" not in body
    assert "response_format" not in body
    assert "thinking" not in body
    assert result.text == "print('ok')\n"
    assert result.stop_reason == "end_turn"
    assert result.input_tokens == 1000
    assert result.output_tokens == 1000
    assert result.cost_usd == xai_cost("grok-4.7", 1000, 0, 1000)
    assert result.tool_calls == []


def test_grok_truncation_maps_to_max_tokens(monkeypatch):
    payload = _completion()
    payload["choices"][0]["finish_reason"] = "length"
    payload["choices"][0]["message"]["content"] = "def truncated("
    monkeypatch.setattr(urllib.request, "urlopen", _response(payload))
    result = Grok(model="grok-4.7", api_key="k").ask("s", "u")
    assert result.stop_reason == "max_tokens"
    assert result.text == "def truncated("


def test_grok_cached_prompt_tokens_are_split_out(monkeypatch):
    payload = _completion()
    payload["usage"] = {
        "prompt_tokens": 5000,
        "completion_tokens": 10,
        "prompt_tokens_details": {"cached_tokens": 4000},
    }
    monkeypatch.setattr(urllib.request, "urlopen", _response(payload))
    result = Grok(model="grok-4.6", api_key="k").ask("s", "u")
    assert result.input_tokens == 1000
    assert result.cache_read_tokens == 4000
    assert result.cost_usd == xai_cost("grok-4.6", 1000, 4000, 10)


def test_grok_tool_calls_and_structured_output(monkeypatch):
    payload = _completion()
    payload["choices"][0]["finish_reason"] = "tool_calls"
    payload["choices"][0]["message"] = {
        "role": "assistant",
        "content": None,
        "tool_calls": [{
            "id": "call_1",
            "type": "function",
            "function": {
                "name": "lookup_symbol",
                "arguments": json.dumps({"name": "CamelModel"}),
            },
        }],
    }
    monkeypatch.setattr(urllib.request, "urlopen", _response(payload))
    spec = ToolSpec(
        name="lookup_symbol",
        description="Find a symbol",
        parameters={
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": ["name"],
            "additionalProperties": False,
        },
        strict=True,
    )
    result = Grok(model="grok-4.7", api_key="k").ask(
        "sys", "user",
        tools=[spec],
        tool_choice="lookup_symbol",
        response_format=LESSON_RESPONSE_FORMAT,
        effort="low",
    )
    body = json.loads(urllib.request.urlopen.last["req"].data.decode())
    assert body["reasoning_effort"] == "low"
    assert body["tool_choice"] == {"type": "function", "function": {"name": "lookup_symbol"}}
    assert body["tools"] == [{
        "type": "function",
        "function": {
            "name": "lookup_symbol",
            "description": "Find a symbol",
            "parameters": spec.parameters,
            "strict": True,
        },
    }]
    assert body["response_format"] == LESSON_RESPONSE_FORMAT
    assert result.stop_reason == "tool_use"
    assert result.text == ""
    assert len(result.tool_calls) == 1
    assert result.tool_calls[0].id == "call_1"
    assert result.tool_calls[0].name == "lookup_symbol"
    assert result.tool_calls[0].arguments == {"name": "CamelModel"}


def test_grok_structured_json_text(monkeypatch):
    payload = _completion()
    payload["choices"][0]["message"]["content"] = '{"fact": "use ClassVar", "scope": "src"}'
    monkeypatch.setattr(urllib.request, "urlopen", _response(payload))
    flat = {"type": "json_schema", "name": "lesson", "schema": LESSON_SCHEMA}
    result = Grok(model="grok-4.7", api_key="k").ask("s", "u", response_format=flat)
    body = json.loads(urllib.request.urlopen.last["req"].data.decode())
    assert body["response_format"]["json_schema"]["name"] == "lesson"
    assert body["response_format"]["json_schema"]["schema"] == LESSON_SCHEMA
    assert body["response_format"]["json_schema"]["strict"] is True
    assert json.loads(result.text)["fact"] == "use ClassVar"


def test_grok_omits_reasoning_effort_on_snapshots_that_reject_it(monkeypatch):
    monkeypatch.setattr(urllib.request, "urlopen", _response(_completion()))
    Grok(model="grok-4.20-0309-non-reasoning", api_key="k").ask("s", "u", effort="high")
    body = json.loads(urllib.request.urlopen.last["req"].data.decode())
    assert "reasoning_effort" not in body
    assert body["model"] == "grok-4.20-0309-non-reasoning"


def test_grok_prefers_the_cost_reported_by_the_api(monkeypatch):
    payload = _completion()
    payload["usage"]["cost_in_usd_ticks"] = 25_000_000_000  # 10_000_000_000 ticks = $1
    monkeypatch.setattr(urllib.request, "urlopen", _response(payload))
    result = Grok(model="grok-4.7", api_key="k").ask("s", "u")
    assert result.cost_usd == 2.5


def test_gateway_claude_does_not_advertise_json_schema():
    gateway = make_client(model="claude-haiku-5-5", base_url="https://tokenharbor.ai")
    assert isinstance(gateway, Claude)
    assert gateway.supports_json_schema is False


def test_grok_retries_a_timed_out_socket(monkeypatch):
    calls = {"n": 0}

    def urlopen(req, timeout=None):
        calls["n"] += 1
        assert timeout == 240
        if calls["n"] == 1:
            raise TimeoutError("timed out")
        urlopen.last = {"req": req, "timeout": timeout}
        return _Body(json.dumps(_completion()).encode())

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    monkeypatch.setattr("upshift.llm.time.sleep", lambda _seconds: None)
    result = Grok(model="grok-4.7", api_key="k").ask("s", "u")
    assert calls["n"] == 2
    assert result.stop_reason == "end_turn"


def test_grok_retries_a_rate_limit_then_reads_the_completion(monkeypatch):
    calls = {"n": 0}

    def urlopen(req, timeout=None):
        calls["n"] += 1
        if calls["n"] == 1:
            raise urllib.error.HTTPError(
                req.full_url, 429, "slow", {"Retry-After": "0"},
                io.BytesIO(b'{"error":"slow down"}'),
            )
        urlopen.last = {"req": req, "timeout": timeout}
        return _Body(json.dumps(_completion()).encode())

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    monkeypatch.setattr("upshift.llm.time.sleep", lambda _seconds: None)
    result = Grok(model="grok-4.7", api_key="k").ask("s", "u")
    assert calls["n"] == 2
    assert result.text == "print('ok')\n"


def test_grok_http_error_names_the_status(monkeypatch):
    monkeypatch.setattr(
        urllib.request, "urlopen",
        _response({"error": {"message": "bad schema"}}, status=400),
    )
    with pytest.raises(RuntimeError, match="xAI API 400"):
        Grok(model="grok-4.7", api_key="k").ask("s", "u")


def test_grok_refuses_to_call_without_a_key(monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("must not reach the network")

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    with pytest.raises(RuntimeError, match="XAI_API_KEY"):
        Grok(model="grok-4.7", api_key="").ask("s", "u")


def test_make_client_selects_grok_and_leaves_gateway_grok_on_anthropic():
    client = make_client(model="grok-4.7")
    assert isinstance(client, Grok)
    assert client.base_url == "https://api.x.ai/v1"
    assert client.supports_tools and client.supports_json_schema

    gateway = make_client(model="tokenharbor/grok-4.7")
    assert isinstance(gateway, Claude)
    assert gateway.provider == "anthropic"

    claude = make_client(model="claude-sonnet-5-5")
    assert isinstance(claude, Claude)
    assert claude.supports_json_schema is True


def test_claude_tools_and_json_schema_use_messages_api(monkeypatch):
    captured = {}

    class _Stream:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get_final_message(self):
            return SimpleNamespace(
                content=[
                    SimpleNamespace(type="text", text='{"fact":"x","scope":"src"}'),
                    SimpleNamespace(type="tool_use", id="tu_1", name="lookup_symbol",
                                    input={"name": "CamelModel"}),
                ],
                usage=SimpleNamespace(
                    input_tokens=3, output_tokens=4,
                    cache_read_input_tokens=0, cache_creation_input_tokens=0,
                ),
                stop_reason="tool_use",
            )

    class _Messages:
        def stream(self, **params):
            captured.update(params)
            return _Stream()

    class _Client:
        def __init__(self, **kwargs):
            captured["init"] = kwargs
            self.messages = _Messages()

    import anthropic
    monkeypatch.setattr(anthropic, "Anthropic", _Client)

    spec = ToolSpec("lookup_symbol", "Find a symbol", {"type": "object", "properties": {}})
    result = Claude(model="claude-haiku-5-5", base_url="").ask(
        "sys", "user",
        tools=[spec],
        response_format=LESSON_RESPONSE_FORMAT,
        effort="low",
    )
    assert captured["tools"][0]["name"] == "lookup_symbol"
    assert captured["tools"][0]["input_schema"]["type"] == "object"
    assert "parameters" not in captured["tools"][0]
    assert captured["tool_choice"] == {"type": "auto"}
    assert captured["output_config"]["effort"] == "low"
    assert captured["output_config"]["format"] == {
        "type": "json_schema",
        "schema": LESSON_RESPONSE_FORMAT["json_schema"]["schema"],
    }
    assert result.stop_reason == "tool_use"
    assert result.tool_calls[0].arguments == {"name": "CamelModel"}
    assert result.text.startswith("{")


def test_claude_plain_ask_does_not_send_tools(monkeypatch):
    captured = {}

    class _Stream:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get_final_message(self):
            return SimpleNamespace(
                content=[SimpleNamespace(type="text", text="file")],
                usage=SimpleNamespace(
                    input_tokens=1, output_tokens=1,
                    cache_read_input_tokens=0, cache_creation_input_tokens=0,
                ),
                stop_reason="end_turn",
            )

    class _Messages:
        def stream(self, **params):
            captured.update(params)
            return _Stream()

    class _Client:
        def __init__(self, **kwargs):
            self.messages = _Messages()

    import anthropic
    monkeypatch.setattr(anthropic, "Anthropic", _Client)
    Claude(model="claude-sonnet-5-5").ask("sys", "user")
    assert "tools" not in captured
    assert "format" not in captured["output_config"]
    assert captured["thinking"] == {"type": "adaptive"}


def test_default_model_is_grok_only_when_xai_is_the_only_key(monkeypatch):
    monkeypatch.delenv("AZURE_AI_API_KEY", raising=False)
    monkeypatch.delenv("AZURE_AI_ENDPOINT", raising=False)
    monkeypatch.delenv("AZURE_AI_DEPLOYMENT", raising=False)
    monkeypatch.delenv("UPSHIFT_MODEL", raising=False)
    monkeypatch.delenv("UPSHIFT_PROVIDER", raising=False)
    monkeypatch.setenv("XAI_API_KEY", "xai-test")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    cfg = Config()
    assert cfg.model == "grok-4.7"
    assert cfg.provider == "xai"
    assert "XAI_API_KEY" not in cfg.missing()
    assert "ANTHROPIC_API_KEY" not in cfg.missing()

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant")
    both = Config()
    assert both.model == "claude-sonnet-5-5"
    assert both.provider == "anthropic"

    monkeypatch.setenv("UPSHIFT_MODEL", "grok-4.6")
    monkeypatch.delenv("XAI_API_KEY", raising=False)
    forced = Config()
    assert forced.model == "grok-4.6"
    assert forced.provider == "xai"
    assert forced.missing().count("XAI_API_KEY") == 1
    assert "ANTHROPIC_API_KEY" not in forced.missing()


def test_provider_override_and_gateway_grok(monkeypatch):
    monkeypatch.setenv("UPSHIFT_MODEL", "grok-4.7")
    monkeypatch.setenv("UPSHIFT_PROVIDER", "anthropic")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant")
    cfg = Config()
    assert cfg.provider == "anthropic"

    monkeypatch.setenv("UPSHIFT_MODEL", "claude-sonnet-5-5")
    monkeypatch.setenv("UPSHIFT_PROVIDER", "xai")
    monkeypatch.setenv("XAI_API_KEY", "xai-test")
    forced = Config()
    assert forced.provider == "xai"

    monkeypatch.setenv("UPSHIFT_PROVIDER", "nope")
    with pytest.raises(ValueError, match="UPSHIFT_PROVIDER"):
        Config().provider


def _clear_model_keys(monkeypatch):
    for name in ("XAI_API_KEY", "ANTHROPIC_API_KEY", "AZURE_AI_API_KEY",
                 "AZURE_AI_ENDPOINT", "AZURE_AI_DEPLOYMENT", "UPSHIFT_PROVIDER",
                 "UPSHIFT_MODEL"):
        monkeypatch.delenv(name, raising=False)


def test_cli_requires_the_key_for_the_selected_provider(monkeypatch):
    import upshift.cli as cli

    _clear_model_keys(monkeypatch)
    monkeypatch.setenv("UPSHIFT_MODEL", "grok-4.7")
    monkeypatch.setattr(cli, "CONFIG", Config())
    with pytest.raises(SystemExit, match="XAI_API_KEY"):
        cli.cmd_run(SimpleNamespace())

    monkeypatch.setenv("UPSHIFT_PROVIDER", "azure")
    monkeypatch.setenv("AZURE_AI_ENDPOINT", "https://example.services.ai.azure.com/api/projects/demo")
    monkeypatch.setattr(cli, "CONFIG", Config())
    with pytest.raises(SystemExit, match="AZURE_AI_API_KEY"):
        cli.cmd_run(SimpleNamespace())

    _clear_model_keys(monkeypatch)
    monkeypatch.setattr(cli, "CONFIG", Config())
    with pytest.raises(SystemExit, match="ANTHROPIC_API_KEY"):
        cli.cmd_run(SimpleNamespace())


def test_azure_request_uses_foundry_route_and_deployment_name(monkeypatch):
    monkeypatch.setattr(urllib.request, "urlopen", _response(_completion()))
    project = "https://example.services.ai.azure.com/api/projects/demo"
    grok = AzureGrok(model="grok-4.7", api_key="azure-test", base_url=project, deployment="")
    result = grok.ask("system text", "user text", effort="high", tools=[
        ToolSpec("lookup_symbol", "Find a symbol", {"type": "object", "properties": {}}, strict=True),
    ], response_format=LESSON_RESPONSE_FORMAT)

    req = urllib.request.urlopen.last["req"]
    assert req.full_url == project + "/openai/v1/chat/completions"
    assert req.get_header("Api-key") == "azure-test"
    assert req.get_header("Authorization") is None
    body = json.loads(req.data.decode())
    assert body["model"] == "grok-4-7"
    assert body["reasoning_effort"] == "high"
    assert body["tools"][0]["function"]["name"] == "lookup_symbol"
    assert body["response_format"] == LESSON_RESPONSE_FORMAT
    assert result.stop_reason == "end_turn"
    assert grok.model == "grok-4.7"
    assert grok.deployment == "grok-4-7"


def test_azure_deployment_override_and_endpoint_shapes(monkeypatch):
    assert azure_deployment_name("grok-4.7") == "grok-4-7"
    assert azure_deployment_name("grok-4-1-fast-reasoning") == "grok-4-1-fast-reasoning"
    root = "https://example.services.ai.azure.com"
    assert azure_openai_base(root) == root + "/openai/v1"
    assert azure_openai_base(root + "/openai/v1/") == root + "/openai/v1"
    project = root + "/api/projects/demo"
    assert azure_openai_base(project) == project + "/openai/v1"

    monkeypatch.setattr(urllib.request, "urlopen", _response(_completion()))
    AzureGrok(model="grok-4.6", api_key="k", base_url=root, deployment="my-grok").ask("s", "u")
    req = urllib.request.urlopen.last["req"]
    assert req.full_url == root + "/openai/v1/chat/completions"
    assert json.loads(req.data.decode())["model"] == "my-grok"


def test_azure_is_selected_only_when_it_is_the_configured_host(monkeypatch):
    _clear_model_keys(monkeypatch)
    monkeypatch.setenv("AZURE_AI_API_KEY", "azure-test")
    monkeypatch.setenv("AZURE_AI_ENDPOINT", "https://example.services.ai.azure.com")
    cfg = Config()
    assert cfg.model == "grok-4.7"
    assert cfg.provider == "azure"
    assert "AZURE_AI_API_KEY" not in cfg.missing()

    monkeypatch.setenv("XAI_API_KEY", "xai-test")
    assert Config().provider == "xai"

    monkeypatch.setenv("UPSHIFT_PROVIDER", "azure")
    assert Config().provider == "azure"

    # An explicit model id still builds the direct xAI client.
    direct = make_client(model="grok-4.7")
    assert type(direct) is Grok
    assert direct.base_url == "https://api.x.ai/v1"
