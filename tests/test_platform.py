"""Cross-platform behaviour: Windows / macOS / Linux branches are exercised on any host by patching sys.platform."""
from __future__ import annotations

import importlib
import os
import pkgutil
import sys
import types

import pytest

import clipper
from clipper import config as C
from clipper import fonts, notify
from clipper import platform_utils as pu


def cfg_with(encoder="auto", bitrate="8M"):
    return types.SimpleNamespace(clip=types.SimpleNamespace(encoder=encoder, video_bitrate=bitrate))


@pytest.fixture(autouse=True)
def _fresh_encoder_cache():
    pu.reset_encoder_cache()
    yield
    pu.reset_encoder_cache()


# ------------------------------------------------------------------------------ low priority / popen kwargs
def test_low_priority_cmd_posix_prepends_nice(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(pu.shutil, "which", lambda n: "/usr/bin/nice" if n == "nice" else None)
    assert pu.low_priority_cmd(["ffmpeg", "-i", "x"]) == ["/usr/bin/nice", "-n", "10", "ffmpeg", "-i", "x"]


def test_low_priority_cmd_posix_without_nice(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(pu.shutil, "which", lambda n: None)
    assert pu.low_priority_cmd(["ffmpeg"]) == ["ffmpeg"]


def test_low_priority_cmd_windows_unchanged(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(pu.shutil, "which", lambda n: "C:/nice.exe")
    cmd = ["ffmpeg", "-i", "x"]
    out = pu.low_priority_cmd(cmd)
    assert out == cmd and out is not cmd     # a copy, never nice


def test_popen_kwargs_windows(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    f = pu.popen_kwargs()["creationflags"]
    assert f & 0x08000000 and f & 0x00004000          # CREATE_NO_WINDOW | BELOW_NORMAL_PRIORITY_CLASS
    assert not f & 0x200
    f = pu.popen_kwargs(low=False, new_group=True)["creationflags"]
    assert f & 0x08000000 and f & 0x200 and not f & 0x00004000


@pytest.mark.parametrize("plat", ["darwin", "linux"])
def test_popen_kwargs_posix(monkeypatch, plat):
    monkeypatch.setattr(sys, "platform", plat)
    assert pu.popen_kwargs() == {}
    assert pu.popen_kwargs(new_group=True) == {"start_new_session": True}


# ------------------------------------------------------------------------------ encoder selection
LISTING = """Encoders:
 V..... = Video
 ------
 V....D libx264              libx264 H.264 / AVC / MPEG-4 AVC / MPEG-4 part 10 (codec h264)
 V....D h264_nvenc           NVIDIA NVENC H.264 encoder (codec h264)
 V....D h264_qsv             H.264 / AVC / MPEG-4 AVC (Intel Quick Sync Video acceleration) (codec h264)
 V....D h264_amf             AMD AMF H.264 Encoder (codec h264)
 A....D aac                  AAC (Advanced Audio Coding)
"""


def only(*names):
    return "Encoders:\n" + "".join(f" V....D {n}  something\n" for n in names)


def test_auto_macos_is_videotoolbox_regardless_of_listing():
    assert pu.pick_auto_encoder("", "darwin") == "h264_videotoolbox"


def test_auto_windows_prefers_nvenc_then_qsv_then_amf():
    assert pu.pick_auto_encoder(LISTING, "win32") == "h264_nvenc"
    assert pu.pick_auto_encoder(only("h264_qsv", "h264_amf", "libx264"), "win32") == "h264_qsv"
    assert pu.pick_auto_encoder(only("h264_amf", "libx264"), "win32") == "h264_amf"
    assert pu.pick_auto_encoder(only("libx264"), "win32") is None


def test_auto_skips_listed_encoder_that_fails_the_test_encode():
    assert pu.pick_auto_encoder(LISTING, "linux", test=lambda c: c == "h264_qsv") == "h264_qsv"
    assert pu.pick_auto_encoder(LISTING, "linux", test=lambda c: False) is None


def test_auto_ignores_audio_lines_and_substrings():
    assert pu.pick_auto_encoder(" A....D h264_nvenc something\n V....D libx264 x\n", "linux") is None
    assert pu.pick_auto_encoder(only("h264_nvenc_extra"), "linux") is None


def _fake_ffmpeg(monkeypatch, plat, listing, working=("h264_nvenc", "h264_qsv", "h264_amf")):
    monkeypatch.setattr(sys, "platform", plat)
    monkeypatch.setattr(pu, "_ffmpeg_bin", lambda: "ffmpeg")
    calls = []
    monkeypatch.setattr(pu, "list_encoders", lambda ff=None: calls.append("list") or listing)
    monkeypatch.setattr(pu, "probe_encoder", lambda c, ff=None: c in working)
    return calls


def test_hw_codec_auto_windows_probes_once_and_caches(monkeypatch):
    calls = _fake_ffmpeg(monkeypatch, "win32", LISTING)
    cfg = cfg_with("auto")
    assert pu.hw_codec(cfg) == "h264_nvenc"
    assert pu.hw_codec(cfg) == "h264_nvenc"
    assert calls == ["list"]


def test_hw_codec_auto_linux_no_gpu_falls_back_to_software(monkeypatch):
    _fake_ffmpeg(monkeypatch, "linux", LISTING, working=())
    assert pu.hw_codec(cfg_with("auto")) is None
    assert pu.use_hw(cfg_with("auto")) is False


def test_hw_codec_auto_macos(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    assert pu.hw_codec(cfg_with("auto")) == "h264_videotoolbox"
    assert pu.hwaccel_input_args(cfg_with("auto"), True) == ["-hwaccel", "videotoolbox"]
    assert pu.hwaccel_input_args(cfg_with("auto"), False) == []


def test_hwaccel_input_args_only_on_macos(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    assert pu.hwaccel_input_args(cfg_with("videotoolbox"), True) == []
    assert pu.hwaccel_input_args(cfg_with("nvenc"), True) == []


@pytest.mark.parametrize("value,codec", [("videotoolbox", "h264_videotoolbox"), ("nvenc", "h264_nvenc"),
                                         ("qsv", "h264_qsv"), ("amf", "h264_amf"), ("NVENC", "h264_nvenc")])
def test_explicit_encoder_values(value, codec):
    assert pu.hw_codec(cfg_with(value)) == codec
    assert codec in pu.video_encoder_args(cfg_with(value), True)


@pytest.mark.parametrize("value", ["libx264", "software", "cpu"])
def test_explicit_software(value):
    assert pu.hw_codec(cfg_with(value)) is None
    assert pu.video_encoder_args(cfg_with(value), True)[:2] == ["-c:v", "libx264"]


def test_video_encoder_args_hw_false_is_libx264():
    a = pu.video_encoder_args(cfg_with("nvenc"), False)
    assert a[:2] == ["-c:v", "libx264"] and "-crf" in a and "yuv420p" in a


def test_video_encoder_args_use_configured_bitrate():
    a = pu.video_encoder_args(cfg_with("nvenc", "6M"), True)
    assert a[a.index("-b:v") + 1] == "6M"


def test_run_encode_retries_with_libx264_and_disables_flaky_hw(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    seen = []

    def fake_run(cmd, **kw):
        seen.append(cmd)
        bad = "h264_nvenc" in cmd
        return types.SimpleNamespace(returncode=1 if bad else 0, stderr="boom" if bad else "", stdout="")

    monkeypatch.setattr(pu.subprocess, "run", fake_run)
    monkeypatch.setattr(pu.shutil, "which", lambda n: None)
    cfg = cfg_with("nvenc")

    def build(use_hw):
        return ["ffmpeg", *pu.video_encoder_args(cfg, use_hw)]

    for _ in range(2):
        assert pu.run_encode(cfg, build).returncode == 0
    assert [("h264_nvenc" in c) for c in seen] == [True, False, True, False]   # tried hw, then software, twice
    assert pu.hw_codec(cfg) is None                                           # now switched off for this session
    seen.clear()
    assert pu.run_encode(cfg, build).returncode == 0
    assert len(seen) == 1 and "libx264" in seen[0]


# ------------------------------------------------------------------------------ fonts
def test_bundled_fonts_are_real_truetype_files():
    from PIL import ImageFont
    for role in fonts.BUNDLED:
        p = fonts.bundled_path(role)
        assert os.path.isfile(p), p
        assert ImageFont.truetype(p, 40).getlength("Hello") > 0


def test_font_resolver_order_configured_bundled_os(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("WINDIR", "C:\\Windows")
    cands = fonts.candidates("black", "/my/font.ttf")
    assert cands[0] == "/my/font.ttf"
    assert cands[1].endswith("ArchivoBlack-Regular.ttf")
    os_part = [c for c in cands[2:] if "ariblk" in c]
    assert os_part and cands.index(os_part[0]) > 1
    assert any(c.lower().endswith("fonts\\ariblk.ttf") for c in cands)


@pytest.mark.parametrize("plat,expect", [("darwin", "/System/Library/Fonts/Supplemental/Arial Bold.ttf"),
                                         ("win32", "arialbd.ttf"), ("linux", "DejaVuSans-Bold.ttf")])
def test_os_candidates_per_platform(monkeypatch, plat, expect):
    monkeypatch.setattr(sys, "platform", plat)
    assert any(c.endswith(expect) for c in fonts.os_candidates("bold"))


def test_resolve_prefers_existing_configured_then_bundled_then_os(monkeypatch):
    existing = set()
    monkeypatch.setattr(fonts, "_exists", lambda p: str(p) in existing)
    monkeypatch.setattr(sys, "platform", "darwin")
    mac_black = "/System/Library/Fonts/Supplemental/Arial Black.ttf"
    existing.update({"/cfg/mine.ttf", fonts.bundled_path("black"), mac_black})
    assert fonts.resolve("black", "/cfg/mine.ttf") == "/cfg/mine.ttf"
    assert fonts.resolve("black", "/cfg/missing.ttf") == fonts.bundled_path("black")
    assert fonts.resolve("black", "") == fonts.bundled_path("black")
    existing.discard(fonts.bundled_path("black"))
    assert fonts.resolve("black", "") == mac_black
    existing.discard(mac_black)
    # the role's other bundled fonts are the next resort
    existing.add(fonts.bundled_path("display"))
    assert fonts.resolve("black", "") == fonts.bundled_path("display")


def test_resolve_none_then_pillow_default(monkeypatch):
    monkeypatch.setattr(fonts, "_exists", lambda p: False)
    monkeypatch.setattr(sys, "platform", "darwin")
    assert fonts.resolve("italic", "") is None
    f = fonts.load_font("", 30, role="italic")
    assert f.getlength("Hi") > 0          # Pillow's built-in default font


def test_load_font_default_config_uses_bundled_and_honours_explicit_path(tmp_path):
    f = fonts.load_font("", 50)
    assert "Archivo" in f.getname()[0]
    f = fonts.load_font("display", 50)
    assert "Anton" in f.getname()[0]
    f = fonts.load_font(fonts.bundled_path("bold"), 50)        # explicit path wins
    assert "Lato" in f.getname()[0]
    f = fonts.load_font(str(tmp_path / "nope.ttf"), 50)         # missing explicit path -> bundled
    assert "Archivo" in f.getname()[0]


def test_captions_load_font_roles():
    from clipper import captions
    assert "Lato" in captions.load_font(captions.BOLD_FONT, 30).getname()[0]
    assert "Lato" in captions.load_font(captions.MEME_FONT, 30).getname()[0]
    assert "Bold Italic" in captions.load_font(captions.MEME_FONT, 30).getname()[1]


# ------------------------------------------------------------------------------ locks
@pytest.mark.skipif(os.name == "nt", reason="real flock test is POSIX")
def test_posix_exclusive_lock_blocks_second_holder(tmp_path):
    p = tmp_path / "x.lock"
    with pu.file_lock(p):
        with pytest.raises(pu.LockBusy):
            with pu.file_lock(p, blocking=False):
                pass
        with pytest.raises(OSError):                       # trends catches OSError
            with pu.file_lock(p, exclusive=False, blocking=False):
                pass
    with pu.file_lock(p, blocking=False):                  # released
        pass


@pytest.mark.skipif(os.name == "nt", reason="real flock test is POSIX")
def test_posix_shared_locks_coexist_but_exclude_writer(tmp_path):
    p = tmp_path / "s.lock"
    with pu.file_lock(p, exclusive=False):
        with pu.file_lock(p, exclusive=False, blocking=False):
            pass
        with pytest.raises(pu.LockBusy):
            with pu.file_lock(p, exclusive=True, blocking=False):
                pass


@pytest.mark.skipif(os.name == "nt", reason="real flock test is POSIX")
def test_posix_lock_fd_accepts_file_objects(tmp_path):
    with open(tmp_path / "f.lock", "a") as f:
        pu.lock_fd(f)
        with pytest.raises(pu.LockBusy):
            fd = os.open(str(tmp_path / "f.lock"), os.O_RDWR)
            try:
                pu.lock_fd(fd, blocking=False)
            finally:
                os.close(fd)
        pu.unlock_fd(f)


def test_windows_lock_branch_with_fake_msvcrt(monkeypatch, tmp_path):
    held = set()
    log = []
    fake = types.ModuleType("msvcrt")
    fake.LK_NBLCK, fake.LK_UNLCK = 2, 0

    def locking(fd, mode, n):
        key = os.fstat(fd).st_ino
        log.append((mode, n))
        if mode == fake.LK_NBLCK:
            if key in held:
                raise OSError(13, "Permission denied")
            held.add(key)
        else:
            held.discard(key)
    fake.locking = locking
    monkeypatch.setitem(sys.modules, "msvcrt", fake)
    monkeypatch.setattr(sys, "platform", "win32")
    p = tmp_path / "w.lock"
    with pu.file_lock(p, exclusive=False):                  # shared request is exclusive on Windows
        with pytest.raises(pu.LockBusy):
            with pu.file_lock(p, exclusive=False, blocking=False):
                pass
    with pu.file_lock(p, blocking=False):                   # released after the block
        pass
    assert all(n == 1 for _, n in log)


def test_windows_blocking_lock_waits_until_free(monkeypatch, tmp_path):
    state = {"n": 0}
    fake = types.ModuleType("msvcrt")
    fake.LK_NBLCK, fake.LK_UNLCK = 2, 0

    def locking(fd, mode, n):
        if mode == fake.LK_NBLCK:
            state["n"] += 1
            if state["n"] < 3:
                raise OSError(13, "busy")
    fake.locking = locking
    monkeypatch.setitem(sys.modules, "msvcrt", fake)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(pu.time, "sleep", lambda s: None)
    with pu.file_lock(tmp_path / "b.lock"):
        pass
    assert state["n"] == 3


def test_secure_chmod_noop_on_windows(monkeypatch, tmp_path):
    f = tmp_path / "a"
    f.write_text("x")
    calls = []
    monkeypatch.setattr(pu.os, "chmod", lambda *a: calls.append(a))
    monkeypatch.setattr(sys, "platform", "win32")
    pu.secure_chmod(f, 0o600)
    assert calls == []
    monkeypatch.setattr(sys, "platform", "linux")
    pu.secure_chmod(f, 0o600)
    assert len(calls) == 1


def test_pid_alive_current_process_and_bogus():
    assert pu.pid_alive(os.getpid())
    assert not pu.pid_alive(0) and not pu.pid_alive(None) and not pu.pid_alive("x")


def test_replace_file(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.write_text("new")
    b.write_text("old")
    pu.replace_file(a, b)
    assert b.read_text() == "new" and not a.exists()


# ------------------------------------------------------------------------------ find_bin
def test_find_bin_searches_path_first_then_extra_dirs(monkeypatch, tmp_path):
    d1, d2 = tmp_path / "venv", tmp_path / "brew"
    d1.mkdir()
    d2.mkdir()
    for d in (d1, d2):
        (d / "tool").write_text("#!/bin/sh\n")
        (d / "tool").chmod(0o755)
    monkeypatch.setattr(C, "extra_bin_dirs", lambda *a, **k: [str(d1), str(d2)])
    monkeypatch.setattr(C.shutil, "which", lambda n: "/on/path/tool" if n == "tool" else None)
    assert C.find_bin("tool") == "/on/path/tool"                        # PATH wins
    monkeypatch.setattr(C.shutil, "which", lambda n: None)
    assert C.find_bin("tool") == str(d1 / "tool")                       # then the extra dirs, in order
    (d1 / "tool").unlink()
    assert C.find_bin("tool") == str(d2 / "tool")
    assert C.find_bin("nonexistent-tool-xyz") is None


def test_find_bin_absolute_path_as_given(tmp_path):
    f = tmp_path / "x"
    f.write_text("#!/bin/sh\n")
    f.chmod(0o755)
    assert C.find_bin(str(f)) == str(f)


def test_extra_bin_dirs_macos_order():
    d = C.extra_bin_dirs("darwin", {})
    assert d[0] == os.path.dirname(sys.executable)
    assert d.index("/opt/homebrew/bin") < d.index("/usr/local/bin")


def test_extra_bin_dirs_windows_order_and_locations(tmp_path):
    env = {"LOCALAPPDATA": str(tmp_path / "Local"), "ProgramData": str(tmp_path / "PD"),
           "ProgramFiles": str(tmp_path / "PF")}
    pkg = tmp_path / "Local" / "Microsoft" / "WinGet" / "Packages" / "Gyan.FFmpeg_x" / "ffmpeg-7.1-full_build" / "bin"
    pkg.mkdir(parents=True)
    d = C.extra_bin_dirs("win32", env)
    assert d[0] == os.path.dirname(sys.executable)                       # venv Scripts folder
    links = next(i for i, x in enumerate(d) if x.endswith(os.path.join("WinGet", "Links")))
    choco = next(i for i, x in enumerate(d) if x.endswith(os.path.join("chocolatey", "bin")))
    winget_pkg = next(i for i, x in enumerate(d) if x == str(pkg))
    assert 0 < links < choco and winget_pkg > links
    assert "/opt/homebrew/bin" not in d


def test_windows_exe_names():
    assert C._exe_names("ffmpeg", "win32")[0] == "ffmpeg.exe"
    assert C._exe_names("ffmpeg.exe", "win32") == ["ffmpeg.exe"]
    assert C._exe_names("ffmpeg", "darwin") == ["ffmpeg"]


# ------------------------------------------------------------------------------ notifications
def test_notification_builders_per_platform(monkeypatch):
    argv, env = notify.build_notification("darwin", "T", 'say "hi"', "sub", "Glass")
    assert argv[0] == "osascript" and 'sound name "Glass"' in argv[2] and '\\"hi\\"' in argv[2]
    argv, env = notify.build_notification("win32", "T", "msg <&>", "sub", "Glass")
    assert argv[0].lower().endswith("powershell") or argv[0].lower().endswith("powershell.exe")
    assert "Windows.UI.Notifications" in argv[-1] and "-WindowStyle" in argv and "Hidden" in argv
    assert env["CLIPPER_TOAST_BODY"] == "msg <&>" and env["CLIPPER_TOAST_SOUND"] == "1"     # text goes via env, not the script
    assert "msg" not in argv[-1]
    assert notify.build_notification("win32", "T", "m")[1]["CLIPPER_TOAST_SOUND"] == "0"
    monkeypatch.setattr(notify.shutil, "which", lambda n: "/usr/bin/notify-send")
    argv, _ = notify.build_notification("linux", "T", "m")
    assert argv[0] == "/usr/bin/notify-send" and "T" in argv
    monkeypatch.setattr(notify.shutil, "which", lambda n: None)
    assert notify.build_notification("linux", "T", "m") is None


def test_notify_send_never_raises_or_blocks(monkeypatch):
    cfg = types.SimpleNamespace(notify=types.SimpleNamespace(enabled=True, events=["run"], sound="Glass", sound_events=[]))
    monkeypatch.setattr(notify, "build_notification", lambda *a: (_ for _ in ()).throw(RuntimeError("x")))
    notify.send(cfg, "run", "t", "m")


# ------------------------------------------------------------------------------ misc
def test_ffmpeg_filter_path_escapes_windows_paths():
    assert pu.ffmpeg_filter_path("C:\\Users\\me\\fonts\\a.ttf") == "C\\:/Users/me/fonts/a.ttf"
    assert pu.ffmpeg_filter_path("/tmp/it's.srt") == "/tmp/it\\'s.srt"


def test_signal_install_never_raises_off_main_thread():
    import threading
    out = []
    t = threading.Thread(target=lambda: out.append(pu.install_signal_handlers(lambda *a: None)))
    t.start()
    t.join()
    assert out == [[]]


def test_install_signal_handlers_skips_missing_sigterm(monkeypatch):
    import signal
    seen = []
    monkeypatch.delattr(signal, "SIGTERM", raising=False)
    monkeypatch.delattr(signal, "SIGBREAK", raising=False)   # exists on real Windows
    monkeypatch.setattr(signal, "signal", lambda s, h: seen.append(s))
    assert pu.install_signal_handlers(lambda *a: None) == ["SIGINT"]


def test_defaults_are_scrubbed_and_portable():
    d = C.DEFAULTS
    assert d["clip"]["encoder"] == "auto"
    assert d["captions"]["font"] == ""
    assert d["security"]["keyring_service"] == "operator-clipper"
    assert d["trends"]["own_channel_id"] == ""
    blob = repr(d) + open(os.path.join(C.ROOT, "config.example.toml"), encoding="utf-8").read()
    for bad in ("/System/Library", "clipper-studio"):
        assert bad not in blob


def test_example_config_loads_with_no_streams(tmp_path, monkeypatch):
    monkeypatch.setenv("CLIPPER_DATA_DIR", str(tmp_path / "data"))
    cfg = C.load(os.path.join(C.ROOT, "config.example.toml"))
    assert cfg.streams == [] and cfg.clip.encoder == "auto" and cfg.yt_channels[0]["title"] == "Main channel"


def test_secrets_service_name_default():
    from clipper import secrets
    assert secrets.DEFAULT_SERVICE == "operator-clipper"


def test_secrets_file_backend_roundtrip(tmp_path, monkeypatch):
    from clipper import secrets
    monkeypatch.setenv("CLIPPER_SECRETS", "file")
    secrets.configure(None, pref="file", directory=tmp_path / "s")
    secrets.set("key:test", "abcdefghijkl")
    assert secrets.get("key:test") == "abcdefghijkl"
    secrets.delete("key:test")
    assert secrets.get("key:test") is None
    secrets.forget_all_known()


def test_start_command_registered_and_creates_config(tmp_path, monkeypatch):
    """`start` copies config.example.toml to the --config path when missing, then spawns watch + review."""
    from clipper import __main__ as m
    spawned = []

    class FakeProc:
        def __init__(self, cmd, **kw):
            spawned.append(cmd)
            self.returncode = 0 if "review" in cmd else None   # review "exits" at once -> start stops everything

        def poll(self):
            return self.returncode

        def send_signal(self, *a):
            self.returncode = 0

        terminate = kill = send_signal

        def wait(self, t=None):
            self.returncode = self.returncode if self.returncode is not None else 0
            return self.returncode

    monkeypatch.setenv("CLIPPER_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(m.subprocess, "Popen", FakeProc)
    cfg_file = tmp_path / "config.toml"
    rc = m.main(["start", "--config", str(cfg_file), "--no-open", "--port", "8799"])
    assert cfg_file.exists() and "[record]" in cfg_file.read_text(encoding="utf-8")
    assert any("watch" in c for c in spawned) and any("review" in c and "--no-open" in c for c in spawned)
    assert rc == 0


def test_every_module_imports():
    names = [m.name for m in pkgutil.iter_modules(clipper.__path__)]
    assert {"platform_utils", "fonts", "cutter", "notify", "accounts", "vod", "trends", "review", "__main__"} <= set(names)
    for n in names:
        importlib.import_module(f"clipper.{n}")
