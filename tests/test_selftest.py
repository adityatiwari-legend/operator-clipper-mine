"""The offline end to end smoke test, run exactly as a user would run it."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys

import pytest

from conftest import ROOT


@pytest.mark.slow
@pytest.mark.skipif(not (shutil.which("ffmpeg") or os.path.exists("/opt/homebrew/bin/ffmpeg")), reason="ffmpeg not installed")
def test_selftest_passes():
    env = {**os.environ, "CLIPPER_SECRETS": "file", "PYTHONUTF8": "1"}
    r = subprocess.run([sys.executable, "-m", "clipper", "selftest"], cwd=str(ROOT), env=env, capture_output=True,
                       text=True, encoding="utf-8", errors="replace", timeout=600)
    assert r.returncode == 0, r.stdout[-3000:] + r.stderr[-1500:]
    assert "ALL PASSED" in r.stdout
