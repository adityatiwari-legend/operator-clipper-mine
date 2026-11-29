"""`python -m clipper doctor`: levels, exit codes, --ci skipping, with the external programs mocked."""
from __future__ import annotations

import types

import pytest

from clipper import ai, doctor, secrets
from clipper import config as C
from clipper.__main__ import main

FILTERS = " overlay  gblur  scale  crop  split  eq "


@pytest.fixture
def good_bins(monkeypatch):
    real = C.find_bin
    monkeypatch.setattr(C, "find_bin", lambda n: f"/fake/{n}" if n in ("ffmpeg", "ffprobe") else real(n))
    monkeypatch.setattr(doctor, "_runs", lambda path, *a: True)
    monkeypatch.setattr(doctor, "_ffmpeg_filters", lambda ff: FILTERS)


def levels(cfg, **kw):
    return {c.name: c.level for c in doctor.collect(cfg, **kw)}


def test_ci_passes_with_working_tools(cfg, good_bins, capsys):
    assert doctor.run(cfg, ci=True) == 0
    out = capsys.readouterr().out
    assert "ffmpeg" in out and "ffprobe" in out and "0 FAIL" in out


def test_ci_fails_when_ffmpeg_is_missing(cfg, monkeypatch, capsys):
    real = C.find_bin
    monkeypatch.setattr(C, "find_bin", lambda n: None if n in ("ffmpeg", "ffprobe") else real(n))
    assert doctor.run(cfg, ci=True) == 1
    out = capsys.readouterr().out
    assert "FAIL  ffmpeg: not found" in out and "fix:" in out


def test_ci_fails_when_ffmpeg_does_not_run(cfg, monkeypatch):
    monkeypatch.setattr(C, "find_bin", lambda n: f"/fake/{n}" if n in ("ffmpeg", "ffprobe") else None)
    monkeypatch.setattr(doctor, "_runs", lambda path, *a: False)
    assert levels(cfg, ci=True)["ffmpeg"] == "FAIL"


def test_ci_fails_on_missing_ffmpeg_filters(cfg, good_bins, monkeypatch):
    monkeypatch.setattr(doctor, "_ffmpeg_filters", lambda ff: " scale ")
    assert doctor.run(cfg, ci=True) == 1


def test_ci_skips_ai_accounts_streams_and_port(cfg, good_bins):
    names = " | ".join(levels(cfg, ci=True))
    for skipped in ("AI backend", "streams", "port 8765", "accounts"):
        assert skipped not in names
    full = " | ".join(levels(cfg, ci=False))
    for there in ("AI backend", "streams", "port 8765"):
        assert there in full


def test_old_python_is_a_fail(cfg, good_bins, monkeypatch):
    monkeypatch.setattr(doctor.sys, "version_info", types.SimpleNamespace(major=3, minor=11, micro=9))
    assert levels(cfg, ci=True)["python >= 3.12"] == "FAIL"


def test_accounts_and_streams_are_warnings_only(cfg, good_bins, monkeypatch):
    monkeypatch.setattr(doctor, "check_port", lambda port=8765: doctor.Check("OK", "port 8765", "free"))
    cfg.ai.backend = "auto"
    secrets.set(ai.KEY_SECRET, "sk-ant-api03-" + "k" * 30)
    lv = levels(cfg)
    assert lv["accounts"] == "WARN" and lv["streams"] == "WARN"
    assert doctor.run(cfg, ci=False) == 0


def test_ai_levels(cfg, tmp_path):
    cfg.ai.cli = str(tmp_path / "missing")
    cfg.ai.backend = "auto"
    assert doctor.check_ai(cfg).level == "WARN"            # nothing connected yet: onboarding, not an error
    cfg.ai.backend = "api"
    assert doctor.check_ai(cfg).level == "FAIL"
    secrets.set(ai.KEY_SECRET, "sk-ant-api03-" + "k" * 30)
    c = doctor.check_ai(cfg)
    assert c.level == "OK" and "sk-ant" not in c.detail
    cfg.ai.backend = "cli"
    assert doctor.check_ai(cfg).level == "FAIL"
    cfg.ai.backend = "vultr"
    assert doctor.check_ai(cfg).level == "FAIL"
    secrets.set(ai.VULTR_SECRET, "vultr_test_token_" + "k" * 20)
    vc = doctor.check_ai(cfg)
    assert vc.level == "OK" and "Vultr" in vc.detail and "vultr_test_token" not in vc.detail


def test_command_line_exit_code(cfg, good_bins, monkeypatch):
    p = C.ROOT / "config.example.toml"
    assert main(["--config", str(p), "doctor", "--ci"]) == 0
    monkeypatch.setattr(C, "find_bin", lambda n: None)
    assert main(["--config", str(p), "doctor", "--ci"]) == 1


def test_setup_status_steps(cfg, tmp_path):
    cfg.ai.cli = str(tmp_path / "missing")
    s = doctor.setup_status(cfg)
    assert [x["id"] for x in s["steps"]] == ["ai", "accounts", "streams"] and not s["all_done"] and s["done"] == 0
    assert [x["href"] for x in s["steps"]] == ["#settings/ai", "#settings/accounts", "#settings/streams"]
    secrets.set(ai.KEY_SECRET, "sk-ant-api03-" + "k" * 30)
    cfg.streams.append("https://www.twitch.tv/somebody")
    s = doctor.setup_status(cfg)
    assert {x["id"]: x["done"] for x in s["steps"]} == {"ai": True, "accounts": False, "streams": True}
