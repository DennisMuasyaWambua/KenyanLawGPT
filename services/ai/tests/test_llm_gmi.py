"""GMICloudProvider: model selection, conditional <think> stripping,
per-request usage capture, and the non-prod synthetic-data gate."""
import json
import types

import httpx
import pytest

from app import llm
from app.config import Config
from app.llm import GMICloudProvider


def _cfg(**over) -> Config:
    cfg = Config()
    cfg.gmi_cloud_base_url = "https://gmi.test/v1"
    cfg.gmi_cloud_api_key = "test-key"
    cfg.gmi_cloud_model = "deepseek-ai/DeepSeek-R1-Distill-Llama-70B"
    cfg.gmi_cloud_deepseek_model = "deepseek-ai/DeepSeek-R1-Distill-Llama-70B"
    cfg.gmi_cloud_qwen_model = "Qwen/Qwen3-235B-A22B-Instruct-2507-FP8"
    cfg.env = "dev"
    cfg.gmi_synthetic_only = True
    cfg.gmi_synthetic_data_ok = True  # gate opened by default in most tests
    for k, v in over.items():
        setattr(cfg, k, v)
    return cfg


class _FakeResp:
    status_code = 200

    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


class _FakeClient:
    """Stand-in for httpx.AsyncClient that records the request and returns a
    canned chat-completions payload."""

    def __init__(self, payload, sink):
        self._payload = payload
        self._sink = sink

    def __init_subclass__(cls):  # pragma: no cover
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, json=None, headers=None):
        self._sink["url"] = url
        self._sink["json"] = json
        self._sink["headers"] = headers
        return _FakeResp(self._payload)


def _fake_httpx(payload, sink):
    mod = types.SimpleNamespace()
    mod.AsyncClient = lambda *a, **k: _FakeClient(payload, sink)
    return mod


def _payload(content, usage=None):
    return {
        "choices": [{"message": {"content": content}}],
        "usage": usage or {"prompt_tokens": 11, "completion_tokens": 22, "total_tokens": 33},
    }


def test_model_param_overrides_default():
    cfg = _cfg()
    assert GMICloudProvider(cfg)._model == cfg.gmi_cloud_model
    p = GMICloudProvider(cfg, model=cfg.gmi_cloud_qwen_model)
    assert p._model == cfg.gmi_cloud_qwen_model
    assert p._reasoning is False  # Qwen3 is not a chain-of-thought model
    assert GMICloudProvider(cfg, model=cfg.gmi_cloud_deepseek_model)._reasoning is True


@pytest.mark.asyncio
async def test_deepseek_strips_think_block():
    cfg = _cfg()
    sink = {}
    p = GMICloudProvider(cfg, model=cfg.gmi_cloud_deepseek_model)
    p._httpx = _fake_httpx(_payload("<think>weighing options</think>The Act says X."), sink)
    out = await p.complete(system="s", prompt="q")
    assert out == "The Act says X."
    assert sink["json"]["model"] == cfg.gmi_cloud_deepseek_model
    assert sink["headers"]["Authorization"] == "Bearer test-key"


@pytest.mark.asyncio
async def test_qwen_does_not_strip_think_block():
    cfg = _cfg()
    p = GMICloudProvider(cfg, model=cfg.gmi_cloud_qwen_model)
    # Even if the text contained think-like tags, Qwen output must pass through.
    p._httpx = _fake_httpx(_payload("<think>should stay</think>final"), {})
    out = await p.complete(system="s", prompt="q")
    assert out == "<think>should stay</think>final"


@pytest.mark.asyncio
async def test_usage_and_latency_captured():
    cfg = _cfg()
    p = GMICloudProvider(cfg, model=cfg.gmi_cloud_qwen_model)
    p._httpx = _fake_httpx(_payload("ok", {"prompt_tokens": 5, "completion_tokens": 7, "total_tokens": 12}), {})
    await p.complete(system="s", prompt="q")
    assert p.last_usage == {"prompt_tokens": 5, "completion_tokens": 7, "total_tokens": 12}
    assert p.last_latency_ms >= 0


@pytest.mark.asyncio
async def test_synthetic_gate_blocks_non_prod_without_attestation():
    cfg = _cfg(gmi_synthetic_data_ok=False)  # gate closed, non-prod
    p = GMICloudProvider(cfg, model=cfg.gmi_cloud_qwen_model)
    p._httpx = _fake_httpx(_payload("nope"), {})
    with pytest.raises(RuntimeError, match="synthetic-data-only gate"):
        await p.complete(system="s", prompt="q")


@pytest.mark.asyncio
async def test_synthetic_gate_allows_prod():
    cfg = _cfg(env="prod", gmi_synthetic_data_ok=False)
    p = GMICloudProvider(cfg, model=cfg.gmi_cloud_qwen_model)
    p._httpx = _fake_httpx(_payload("prod answer"), {})
    assert await p.complete(system="s", prompt="q") == "prod answer"


@pytest.mark.asyncio
async def test_reasoning_headroom_added_to_answer_budget():
    # A small answer budget must be topped up with reasoning headroom so the
    # chain-of-thought doesn't consume it all and leave `content` empty.
    cfg = _cfg(gmi_cloud_reasoning_headroom=6144, gmi_cloud_disable_thinking=False)
    sink = {}
    p = GMICloudProvider(cfg, model=cfg.gmi_cloud_qwen_model)
    p._httpx = _fake_httpx(_payload("answer"), sink)
    await p.complete(system="s", prompt="q", max_tokens=2048)
    assert sink["json"]["max_tokens"] == 2048 + 6144
    assert "chat_template_kwargs" not in sink["json"]


@pytest.mark.asyncio
async def test_fast_calls_keep_tight_budget():
    # Cheap classification calls (fast=True) must not pay for reasoning headroom.
    cfg = _cfg(gmi_cloud_reasoning_headroom=6144)
    sink = {}
    p = GMICloudProvider(cfg, model=cfg.gmi_cloud_qwen_model)
    p._httpx = _fake_httpx(_payload("statute_lookup"), sink)
    await p.complete(system="classify", prompt="q", max_tokens=16, fast=True)
    assert sink["json"]["max_tokens"] == 16


@pytest.mark.asyncio
async def test_empty_content_salvages_reasoning_field():
    # Models that emit chain-of-thought in a separate `reasoning` field and run
    # out of budget return empty `content`; salvage the reasoning so the answer
    # isn't blank (which renders as "citations only" in the research UI).
    cfg = _cfg()
    payload = {
        "choices": [{"message": {"content": "", "reasoning": "The Act requires a fair hearing."}}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 7, "total_tokens": 12},
    }
    p = GMICloudProvider(cfg, model=cfg.gmi_cloud_qwen_model)
    p._httpx = _fake_httpx(payload, {})
    out = await p.complete(system="s", prompt="q")
    assert out == "The Act requires a fair hearing."


@pytest.mark.asyncio
async def test_thinking_disabled_for_hybrid_models_without_headroom():
    cfg = _cfg(gmi_cloud_reasoning_headroom=6144)  # disable_thinking defaults on
    sink = {}
    p = GMICloudProvider(cfg, model="Qwen/Qwen3.5-122B-A10B")
    p._httpx = _fake_httpx(_payload("answer"), sink)
    await p.complete(system="s", prompt="q", max_tokens=2048)
    assert sink["json"]["chat_template_kwargs"] == {"enable_thinking": False}
    assert sink["json"]["max_tokens"] == 2048  # no thinking phase => no headroom


def test_thinking_flag_never_sent_to_chain_of_thought_models():
    cfg = _cfg()
    p = GMICloudProvider(cfg, model=cfg.gmi_cloud_deepseek_model)
    assert p._with_thinking_control({}) == {}


@pytest.mark.asyncio
async def test_model_rejecting_thinking_flag_is_retried_without_it():
    cfg = _cfg()
    sent = []

    class _Resp400(_FakeResp):
        status_code = 400

    class _Client(_FakeClient):
        async def post(self, url, json=None, headers=None):
            sent.append(dict(json))
            return _Resp400({}) if "chat_template_kwargs" in json else _FakeResp(_payload("ok"))

    p = GMICloudProvider(cfg, model="Some/Instruct-Model")
    p._httpx = types.SimpleNamespace(AsyncClient=lambda *a, **k: _Client(None, {}))
    assert await p.complete(system="s", prompt="q") == "ok"
    assert len(sent) == 2 and "chat_template_kwargs" not in sent[1]


def _transport_httpx(handler):
    return types.SimpleNamespace(
        AsyncClient=lambda *a, **k: httpx.AsyncClient(transport=httpx.MockTransport(handler)))


@pytest.mark.asyncio
async def test_stream_is_retried_without_a_rejected_thinking_flag():
    sent = []

    def handler(request):
        body = json.loads(request.content)
        sent.append(body)
        if "chat_template_kwargs" in body:
            return httpx.Response(400, json={"error": "unknown field"})
        return httpx.Response(200, text='data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n')

    p = GMICloudProvider(_cfg(), model="Some/Instruct-Model")
    p._httpx = _transport_httpx(handler)
    assert [t async for t in p.stream(system="s", prompt="q")] == ["ok"]
    assert len(sent) == 2 and "chat_template_kwargs" not in sent[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [True, False])
async def test_refusal_reason_is_logged(monkeypatch, streaming):
    logged = []
    monkeypatch.setattr(llm, "log", lambda: types.SimpleNamespace(
        error=lambda msg, *args: logged.append(msg % args), warning=lambda *a: None))
    p = GMICloudProvider(_cfg(), model="Some/Instruct-Model")
    p._httpx = _transport_httpx(lambda request: httpx.Response(400, json={"error": "model not found"}))
    with pytest.raises(httpx.HTTPStatusError):
        if streaming:
            async for _ in p.stream(system="s", prompt="q"):
                pass
        else:
            await p.complete(system="s", prompt="q")
    assert "model not found" in logged[0]
