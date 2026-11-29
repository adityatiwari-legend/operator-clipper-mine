"""The AI layer: API backend request shapes with a mocked anthropic client (never a real call), backend selection,
refusals, error messages that never carry the key, and the unchanged Claude Code CLI path."""
from __future__ import annotations

import base64
import stat
import sys
import types

import anthropic
import pytest

try:   # anthropic 1.17 depends on httpx2; older SDKs on httpx
    import httpx2 as httpx
except ImportError:
    import httpx

from clipper import ai, secrets

REAL_CLI_FUNCTION = ai._run_cli      # captured before conftest swaps it for a guard; only the stand-in script test uses it

KEY = "sk-ant-api03-" + "A1b2C3d4E5f6G7h8I9j0" * 3


def text_block(t):
    return types.SimpleNamespace(type="text", text=t)


def thinking_block():
    return types.SimpleNamespace(type="thinking", thinking="hmm", signature="x")


def reply(*blocks, stop_reason="end_turn", stop_details=None):
    return types.SimpleNamespace(content=list(blocks), stop_reason=stop_reason, stop_details=stop_details)


class FakeClient:
    instances: list = []
    response = None
    error = None

    def __init__(self, **kw):
        self.init = kw
        self.calls: list = []
        FakeClient.instances.append(self)
        outer = self

        class _M:
            def __init__(self, kind):
                self.kind = kind

            def create(self, **kwargs):
                outer.calls.append((self.kind, kwargs))
                if FakeClient.error:
                    raise FakeClient.error
                return FakeClient.response

        self.messages = _M("messages")
        self.beta = types.SimpleNamespace(messages=_M("beta"))


@pytest.fixture
def fake(monkeypatch, cfg):
    FakeClient.instances, FakeClient.error = [], None
    FakeClient.response = reply(text_block('{"title": "A clip", "score": 7}'))
    monkeypatch.setattr(anthropic, "Anthropic", FakeClient)
    secrets.set(ai.KEY_SECRET, KEY)
    return FakeClient


def status_error(cls, code, msg):
    resp = httpx.Response(code, request=httpx.Request("POST", "https://api.anthropic.com/v1/messages"))
    return cls(msg, response=resp, body=None)


# ------------------------------------------------------------------------------------ request shape
def test_opus_uses_beta_with_fallbacks_and_effort(fake, cfg):
    cfg.ai.api_model = "claude-opus-5-5"
    obj = ai.run_claude(cfg, "judge this")
    assert obj["title"] == "A clip"
    c = fake.instances[0]
    assert c.init == {"api_key": KEY, "max_retries": 2, "timeout": float(cfg.ai.timeout_seconds)}
    kind, kw = c.calls[0]
    assert kind == "beta"
    assert kw["model"] == "claude-opus-5-5"
    assert kw["betas"] == ["server-side-fallback-2026-07-01"]
    assert kw["fallbacks"] == "default"
    assert kw["output_config"] == {"effort": "medium"}
    assert kw["max_tokens"] == 16000
    assert "thinking" not in kw and "temperature" not in kw
    assert kw["messages"] == [{"role": "user", "content": [{"type": "text", "text": "judge this"}]}]


@pytest.mark.parametrize("model", ["claude-sonnet-5-5", "claude-fable-5-2"])
def test_other_listed_models_also_use_the_beta(fake, cfg, model):
    cfg.ai.api_model = model
    ai.run_claude(cfg, "x")
    kind, kw = fake.instances[0].calls[0]
    assert kind == "beta" and kw["fallbacks"] == "default"


def test_unlisted_model_uses_plain_messages_without_beta(fake, cfg):
    cfg.ai.api_model = "claude-haiku-5-5"
    ai.run_claude(cfg, "x")
    kind, kw = fake.instances[0].calls[0]
    assert kind == "messages"
    assert "betas" not in kw and "fallbacks" not in kw and "thinking" not in kw and "temperature" not in kw
    assert kw["model"] == "claude-haiku-5-5"


@pytest.mark.parametrize("alias,full", [("opus", "claude-opus-5-5"), ("sonnet", "claude-sonnet-5-5"), ("haiku", "claude-haiku-5-5")])
def test_cli_aliases_are_mapped_for_the_api(fake, cfg, alias, full):
    cfg.ai.api_model = alias
    assert ai.api_model(cfg) == full
    ai.run_claude(cfg, "x")
    assert fake.instances[0].calls[0][1]["model"] == full


def test_image_block_comes_first(fake, cfg, tmp_path):
    img = tmp_path / "sheet.jpg"
    img.write_bytes(b"\xff\xd8\xff\xe0fakejpeg")
    ai.run_claude(cfg, "what is on screen", image=img)
    content = fake.instances[0].calls[0][1]["messages"][0]["content"]
    assert content[0] == {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                      "data": base64.b64encode(img.read_bytes()).decode()}}
    assert content[1] == {"type": "text", "text": "what is on screen"}


def test_reads_only_text_blocks_and_raw_returns_text(fake, cfg):
    fake.response = reply(thinking_block(), text_block("pong"), text_block("!"))
    assert ai.run_claude_raw(cfg, "ping") == "pong!"
    fake.response = reply(thinking_block(), text_block('sure: {"title": "T", "score": 5}'))
    assert ai.run_claude(cfg, "x") == {"title": "T", "score": 5}


def test_reply_without_json_raises_valueerror(fake, cfg):
    fake.response = reply(text_block("no json here"))
    with pytest.raises(ValueError):
        ai.run_claude(cfg, "x")


def test_refusal_raises_with_category(fake, cfg):
    fake.response = reply(stop_reason="refusal", stop_details=types.SimpleNamespace(category="cyber"))
    with pytest.raises(RuntimeError, match="cyber"):
        ai.run_claude(cfg, "x")
    fake.response = reply(stop_reason="refusal")
    with pytest.raises(RuntimeError, match="declined"):
        ai.run_claude(cfg, "x")


# ------------------------------------------------------------------------------------ errors never carry the key
def test_auth_error_message_has_no_key(fake, cfg):
    fake.error = status_error(anthropic.AuthenticationError, 401, f"invalid x-api-key {KEY}")
    with pytest.raises(RuntimeError) as e:
        ai.run_claude(cfg, "x")
    assert str(e.value) == "Anthropic rejected the API key: replace it in Settings > AI"
    assert KEY not in str(e.value) and e.value.__cause__ is None


@pytest.mark.parametrize("cls,code", [(anthropic.RateLimitError, 429), (anthropic.APIStatusError, 500), (anthropic.PermissionDeniedError, 403)])
def test_other_status_errors_are_scrubbed(fake, cfg, cls, code):
    fake.error = status_error(cls, code, f"boom for key {KEY} and more")
    with pytest.raises(RuntimeError) as e:
        ai.run_claude(cfg, "x")
    assert KEY not in str(e.value) and KEY not in repr(e.value)
    assert ("rate limit" in str(e.value).lower()) if code == 429 else ("API error" in str(e.value))


def test_connection_error_is_scrubbed(fake, cfg):
    fake.error = anthropic.APIConnectionError(message=f"cannot connect with {KEY}", request=httpx.Request("POST", "https://x"))
    with pytest.raises(RuntimeError) as e:
        ai.run_claude(cfg, "x")
    assert KEY not in str(e.value) and "reach Anthropic" in str(e.value)


# ------------------------------------------------------------------------------------ backend selection
def test_auto_prefers_api_when_a_key_is_stored(cfg):
    secrets.set(ai.KEY_SECRET, KEY)
    cfg.ai.backend = "auto"
    assert ai.active_backend(cfg) == "api"


def test_auto_accepts_the_environment_key(cfg, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)
    assert ai.active_backend(cfg) == "api"
    st = ai.status(cfg)
    assert st["configured"] and st["key_from_env"] and not st["key_stored"] and KEY not in str(st)


def test_auto_falls_back_to_cli_then_to_none(cfg, tmp_path):
    cfg.ai.backend = "auto"
    cli = tmp_path / "claude"
    cli.write_text("#!/bin/sh\n")
    cfg.ai.cli = str(cli)
    assert ai.active_backend(cfg) == "cli"
    cfg.ai.cli = str(tmp_path / "does-not-exist-claude")
    assert ai.active_backend(cfg) == "none"
    with pytest.raises(RuntimeError, match="not connected"):
        ai.run_claude(cfg, "x")


def test_explicit_backends_win(cfg, tmp_path):
    secrets.set(ai.KEY_SECRET, KEY)
    cfg.ai.backend = "cli"
    assert ai.active_backend(cfg) == "cli"
    cfg.ai.backend = "api"
    assert ai.active_backend(cfg) == "api"
    cfg.ai.backend = "nonsense"
    assert ai.backend_setting(cfg) == "auto"


def test_api_backend_without_a_key_says_so(cfg):
    cfg.ai.backend = "api"
    with pytest.raises(RuntimeError, match="No Anthropic API key"):
        ai.run_claude(cfg, "x")


def test_settings_schema_accepts_the_new_keys():
    from clipper import config as C
    assert C.SETTINGS_SCHEMA["ai.backend"]["values"] == ("auto", "cli", "api", "vultr")
    assert C.SETTINGS_SCHEMA["ai.api_model"] == {"t": "str", "maxlen": 60}
    assert C.SETTINGS_SCHEMA["ai.vultr_model"] == {"t": "str", "maxlen": 120}
    with pytest.raises(ValueError):
        C._check_value("ai.backend", C.SETTINGS_SCHEMA["ai.backend"], "gpt")


# ------------------------------------------------------------------------------------ Vultr Serverless Inference
VULTR_KEY = "vultr_test_key_" + "A1b2C3d4E5f6G7h8" * 2


class _FakeHttpResp:
    def __init__(self, obj):
        self.raw = __import__("json").dumps(obj).encode("utf-8")

    def read(self):
        return self.raw

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_vultr_model_discovery_parses_both_shapes(cfg, monkeypatch):
    import json
    import urllib.request
    calls = []

    def fake_urlopen(req, timeout=0):
        calls.append((req.get_method(), req.full_url, req.get_header("Authorization")))
        return _FakeHttpResp({
            "chat": [
                {"id": "deepseek-r1", "features": ["tools"]},
                {"id": "qwen2.5-vl-72b-instruct", "features": ["vision"]},
            ],
            "audio": [{"id": "kokoro-tts"}],
            "image": [{"id": "z-image-turbo"}],
        })

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    models = ai.fetch_vultr_models(VULTR_KEY, refresh=True)
    assert [m["id"] for m in models] == ["deepseek-r1", "qwen2.5-vl-72b-instruct"]
    assert models[0]["vision"] is False and models[1]["vision"] is True
    assert ai.pick_default_vultr_model(models) == "qwen2.5-vl-72b-instruct"
    assert calls[0] == ("GET", "https://api.vultrinference.com/v1/models", f"Bearer {VULTR_KEY}")

    # Cached on repeat call
    ai.fetch_vultr_models(VULTR_KEY)
    assert len(calls) == 1

    # OpenAI {"data": [...]} shape filters non-chat embeddings/tts
    ai.clear_vultr_cache()
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=0: _FakeHttpResp({
        "object": "list",
        "data": [
            {"id": "bge-m3", "object": "embedding"},
            {"id": "kokoro-tts", "object": "model"},
            {"id": "deepseek-v4.1-flash-1017", "object": "model"},
        ],
    }))
    models2 = ai.fetch_vultr_models(VULTR_KEY, refresh=True)
    assert [m["id"] for m in models2] == ["deepseek-v4.1-flash-1017"]


def test_vultr_chat_and_text_only_fallback(cfg, tmp_path, monkeypatch):
    import io
    import json
    import urllib.error
    import urllib.request

    secrets.set(ai.VULTR_SECRET, VULTR_KEY)
    cfg.ai.backend = "vultr"
    cfg.ai.vultr_model = "deepseek-r1"

    img = tmp_path / "sheet.jpg"
    img.write_bytes(b"\xff\xd8\xff\xe0fakejpeg")
    reqs = []

    def fake_urlopen(req, timeout=0):
        body = json.loads(req.data.decode("utf-8"))
        reqs.append(body)
        if isinstance(body["messages"][0]["content"], list):
            raise urllib.error.HTTPError(
                req.full_url, 400, "Bad Request", {},
                io.BytesIO(b'{"error": {"message": "image_url not supported by this model"}}'),
            )
        return _FakeHttpResp({
            "choices": [{"message": {"content": '<think>deciding</think>\n{"title": "Vultr clip", "score": 8}'}}],
        })

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    out = ai.run_claude(cfg, "judge this", image=img)
    assert out == {"title": "Vultr clip", "score": 8}
    assert len(reqs) == 2
    assert reqs[0]["messages"][0]["content"][0]["type"] == "image_url"
    assert isinstance(reqs[1]["messages"][0]["content"], str)


def test_vultr_auto_backend_and_scrubbed_errors(cfg, monkeypatch):
    import io
    import urllib.error
    import urllib.request

    monkeypatch.setenv("VULTR_INFERENCE_API_KEY", VULTR_KEY)
    cfg.ai.backend = "auto"
    assert ai.active_backend(cfg) == "vultr"
    st = ai.status(cfg)
    assert st["vultr_configured"] and st["vultr_key_from_env"] and not st["vultr_key_stored"] and st["ready"]
    assert VULTR_KEY not in str(st)

    def fail_auth(req, timeout=0):
        raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(f"bad key {VULTR_KEY}".encode()))

    monkeypatch.setattr(urllib.request, "urlopen", fail_auth)
    with pytest.raises(RuntimeError) as e:
        ai.fetch_vultr_models(VULTR_KEY, refresh=True)
    assert VULTR_KEY not in str(e.value) and "Vultr rejected" in str(e.value)

    monkeypatch.delenv("VULTR_INFERENCE_API_KEY")
    cfg.ai.backend = "vultr"
    with pytest.raises(RuntimeError, match="No Vultr API key"):
        ai.run_claude(cfg, "x")


# ------------------------------------------------------------------------------------ the CLI path still works
@pytest.mark.skipif(sys.platform.startswith("win"), reason="uses a shell script as a stand-in for the claude command")
def test_cli_path_contract_unchanged(cfg, tmp_path, monkeypatch):
    monkeypatch.setattr(ai, "_run_cli", REAL_CLI_FUNCTION)      # runs the stand-in script below, never the real claude
    cli = tmp_path / "claude"
    cli.write_text('#!/bin/sh\ncat >/dev/null\nprintf \'%s\' \'{"result": "{\\"title\\": \\"From CLI\\", \\"score\\": 6}"}\'\n')
    cli.chmod(cli.stat().st_mode | stat.S_IXUSR)
    cfg.ai.cli = str(cli)
    cfg.ai.backend = "cli"
    assert ai.run_claude(cfg, "x") == {"title": "From CLI", "score": 6}
    assert ai.run_claude_raw(cfg, "x").startswith('{"title"')
