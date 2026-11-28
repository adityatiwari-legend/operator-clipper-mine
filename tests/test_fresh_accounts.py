"""A fresh install starts with no accounts; an old single-channel sign-in file still migrates."""
import json

from clipper import accounts


def test_fresh_install_has_no_phantom_account(cfg):
    accounts.migrate_if_needed(cfg)
    assert accounts.list(cfg) == []


def test_old_token_file_still_migrates(cfg, tmp_path):
    tok = tmp_path / "old_token.json"
    tok.write_text(json.dumps({"token": "x", "refresh_token": "y", "scopes": [accounts.SCOPE_UPLOAD]}))
    for ch in cfg.yt_channels:
        if ch["name"] == "main":
            ch["token"] = str(tok)
    accounts.migrate_if_needed(cfg)
    assert [a["id"] for a in accounts.list(cfg)] == ["yt-main"]
