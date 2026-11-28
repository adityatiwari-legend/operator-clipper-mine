"""`python -m clipper models`: hash check, skip when present, atomic rename, non-zero exit on mismatch (fake downloads)."""
from __future__ import annotations

import hashlib
import io

from clipper import senses
from clipper.__main__ import main

DATA = b"model-bytes" * 1000
SHA = hashlib.sha256(DATA).hexdigest()
FAKE = {"face_landmarker": ("face_landmarker.task", SHA, "https://example.invalid/a"),
        "yamnet": ("yamnet.tflite", SHA, "https://example.invalid/b")}


class Resp(io.BytesIO):
    def __init__(self, data):
        super().__init__(data)
        self.headers = {"Content-Length": str(len(data))}


def test_downloads_verifies_and_renames(tmp_path):
    seen, log = [], []
    res = senses.download_models(tmp_path, progress=log.append, opener=lambda u: (seen.append(u), Resp(DATA))[1], models=FAKE)
    assert res == {"face_landmarker": "downloaded", "yamnet": "downloaded"}
    for name in ("face_landmarker.task", "yamnet.tflite"):
        assert (tmp_path / "models" / name).read_bytes() == DATA
    assert not list((tmp_path / "models").glob("*.part"))
    assert any("%" in line for line in log) and any("verified" in line for line in log)


def test_skips_files_that_are_already_right(tmp_path):
    (tmp_path / "models").mkdir()
    for _k, (name, _s, _u) in FAKE.items():
        (tmp_path / "models" / name).write_bytes(DATA)

    def no_network(url):
        raise AssertionError("must not download")
    res = senses.download_models(tmp_path, progress=lambda t: None, opener=no_network, models=FAKE)
    assert set(res.values()) == {"ok"}


def test_hash_mismatch_is_reported_and_nothing_is_installed(tmp_path):
    res = senses.download_models(tmp_path, progress=lambda t: None, opener=lambda u: Resp(b"tampered"), models=FAKE)
    assert set(res.values()) == {"bad_hash"}
    assert not (tmp_path / "models" / "yamnet.tflite").exists()
    assert not list((tmp_path / "models").glob("*.part"))


def test_wrong_existing_file_is_replaced_by_a_good_download(tmp_path):
    (tmp_path / "models").mkdir()
    (tmp_path / "models" / "yamnet.tflite").write_bytes(b"old and wrong")
    res = senses.download_models(tmp_path, progress=lambda t: None, opener=lambda u: Resp(DATA), models=FAKE)
    assert res["yamnet"] == "downloaded" and (tmp_path / "models" / "yamnet.tflite").read_bytes() == DATA


def test_network_failure_is_a_failure_not_a_crash(tmp_path):
    def down(url):
        raise OSError("no route")
    res = senses.download_models(tmp_path, progress=lambda t: None, opener=down, models=FAKE)
    assert all(v.startswith("download_failed") for v in res.values())


def test_command_exit_codes(tmp_path, monkeypatch, capsys):
    p = tmp_path / "cfg.toml"
    p.write_text(f'[senses]\nmodels_dir = "{(tmp_path / "models").as_posix()}"\n')
    cfgp = str(p)
    monkeypatch.setattr(senses, "MODELS", FAKE)
    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=0: Resp(DATA))
    assert main(["--config", cfgp, "models"]) == 0
    assert (tmp_path / "models" / "face_landmarker.task").read_bytes() == DATA
    assert main(["--config", cfgp, "models"]) == 0        # second run: skipped, still 0
    assert "already here" in capsys.readouterr().out
    (tmp_path / "models" / "yamnet.tflite").unlink()
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=0: Resp(b"tampered"))
    assert main(["--config", cfgp, "models"]) == 1


def test_pinned_hashes_match_the_spec():
    assert senses.MODELS["face_landmarker"][1] == "64184e229b263107bc2b804c6625db1341ff2bb731874b0bcc2fe6544e0bc9ff"
    assert senses.MODELS["yamnet"][1] == "4d8b4a53282dc83ef04e3e7dbc4fbc98082e34e44ed798e16c3a0cdd4c584faf"
    assert senses.MODELS["face_landmarker"][2].startswith("https://storage.googleapis.com/mediapipe-models/face_landmarker/")
    assert senses.MODELS["yamnet"][2].startswith("https://storage.googleapis.com/mediapipe-models/audio_classifier/")
