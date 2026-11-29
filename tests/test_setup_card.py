"""First-run "Get set up" card: /api/setup data and the page wiring."""
from __future__ import annotations

import json

from clipper import ai, review, secrets


def test_api_setup_reports_three_steps_without_secrets(api, cfg):
    st, body = api.get("/api/setup")
    d = json.loads(body)
    assert st == 200 and d["total"] == 3 and len(d["steps"]) == 3
    assert [s["href"] for s in d["steps"]] == ["#settings/ai", "#settings/accounts", "#settings/streams"]
    key = "sk-ant-api03-" + "q" * 40
    secrets.set(ai.KEY_SECRET, key)
    st, body = api.get("/api/setup")
    assert key not in body and any(s["id"] == "ai" and s["done"] for s in json.loads(body)["steps"])


def test_page_has_the_card_hooks_and_theme_tokens():
    page = review.PAGE
    assert 'id="setup"' in page and "/api/setup" in page and "Get set up" in page
    css = page.split("first-run")[1].split(".sr{")[0]
    for tok in ("--panel", "--line", "--acc", "--acc-ink", "--acc-text", "--acc-bg", "--ok", "--ok-bg", "--ok-ink", "--dim", "--radius-lg", "--f-disp"):
        assert f"var({tok})" in css, tok
    assert "body.cp #setup" in page           # hidden while the settings panel is open


def test_settings_panel_has_the_ai_block():
    from clipper import panel
    for needle in ('id="ai-backend"', "Auto", "Claude Code", "API key", "Vultr", 'id="ai-key"', 'id="vultr-key"',
                   'id="vultr-model"', 'type="password"', "Opus 5.5 (recommended)", "Sonnet 5.5", "Haiku 5.5",
                   'id="ai-test"', "billed by Anthropic to your key"):
        assert needle in panel.HTML, needle
    for js_needle in ("/api/ai/test", "/api/keys/anthropic", "/api/keys/vultr", "/api/ai/vultr/models"):
        assert js_needle in panel.JS, js_needle
