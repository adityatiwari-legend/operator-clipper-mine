"""Chat readers: shared base (reconnect loop + chat.jsonl log), anonymous Twitch IRC, and the factory."""
from __future__ import annotations

import json
import logging
import random
import socket
import threading
import time
from pathlib import Path
from typing import Callable

HOST, PORT = "irc.chat.twitch.tv", 6667


def parse_privmsg(line: str):
    """Return (user, text) for a PRIVMSG line, else None. USERNOTICE (subs etc.) is never returned."""
    if line.startswith("@"):  # tags (not requested, but tolerate)
        line = line.split(" ", 1)[1] if " " in line else line
    if not line.startswith(":"):
        return None
    try:
        prefix, cmd, rest = line[1:].split(" ", 2)
    except ValueError:
        return None
    if cmd != "PRIVMSG":
        return None
    user = prefix.split("!", 1)[0]
    _, _, text = rest.partition(" :")
    if text.startswith("\x01ACTION ") and text.endswith("\x01"):
        text = text[8:-1]
    return user, text


class BaseChat(threading.Thread):
    """Reconnecting chat reader. Subclasses implement _session() and call self.emit(ts, user, text, superchat)."""

    def __init__(self, key: str, on_message: Callable[..., None], stop: threading.Event,
                 chat_dir_fn: Callable[[], Path] | None = None):
        super().__init__(daemon=True, name=f"chat-{key}")
        self.channel = key
        self.on_message = on_message
        self.stop_evt = stop
        self.chat_dir_fn = chat_dir_fn
        self.log = logging.getLogger(f"clipper.{key}")
        self._fh = None
        self._fh_path: Path | None = None
        self.sock: socket.socket | None = None
        self.messages = 0

    def run(self):
        backoff = 2.0
        while not self.stop_evt.is_set():
            t0 = time.time()
            try:
                self._session()
            except Exception as e:
                # a stream removed on purpose closes its socket: not worth a warning
                (self.log.debug if self.stop_evt.is_set() else self.log.warning)("chat connection error: %s", e)
            if self.stop_evt.is_set():
                break
            if time.time() - t0 > 60:
                backoff = 2.0
            self.log.info("chat reconnecting in %.0fs", backoff)
            self.stop_evt.wait(backoff)
            backoff = min(backoff * 2, 60.0)
        self._close_file()

    def _session(self):  # pragma: no cover
        raise NotImplementedError

    def emit(self, ts: float, user: str, text: str, superchat: bool = False):
        self.messages += 1
        self._write(ts, user, text, superchat)
        self.on_message(ts, user, text, superchat)

    def _write(self, ts, user, text, superchat=False):
        if not self.chat_dir_fn:
            return
        try:
            d = Path(self.chat_dir_fn())
            path = d / "chat.jsonl"
            if path != self._fh_path:
                self._close_file()
                d.mkdir(parents=True, exist_ok=True)
                self._fh = open(path, "a", encoding="utf-8")
                self._fh_path = path
            self._fh.write(json.dumps({"ts": round(ts, 3), "user": user, "text": text, **({"sc": 1} if superchat else {})}, ensure_ascii=False) + "\n")
            self._fh.flush()
        except OSError as e:
            self.log.warning("chat log write failed: %s", e)

    def _close_file(self):
        if self._fh:
            try:
                self._fh.close()
            except OSError:
                pass
            self._fh = None
            self._fh_path = None


class ChatClient(BaseChat):
    """Anonymous Twitch IRC."""

    def __init__(self, channel: str, on_message: Callable[..., None], stop: threading.Event,
                 chat_dir_fn: Callable[[], Path] | None = None, login: str | None = None):
        super().__init__(channel, on_message, stop, chat_dir_fn)
        self.login = (login or channel).lower()

    def _session(self):
        sock = socket.create_connection((HOST, PORT), timeout=15)
        sock.settimeout(30)
        self.sock = sock
        nick = f"justinfan{random.randint(10000, 99999)}"
        sock.sendall(f"NICK {nick}\r\nJOIN #{self.login}\r\n".encode())
        self.log.info("chat connected as %s, joined #%s", nick, self.login)
        buf = b""
        last_rx = time.time()
        try:
            while not self.stop_evt.is_set():
                try:
                    data = sock.recv(8192)
                except socket.timeout:
                    if time.time() - last_rx > 400:
                        raise ConnectionError("no data for 400s")
                    continue
                if not data:
                    raise ConnectionError("server closed connection")
                last_rx = time.time()
                buf += data
                while b"\r\n" in buf:
                    raw, buf = buf.split(b"\r\n", 1)
                    self._on_line(sock, raw.decode("utf-8", "replace"))
        finally:
            try:
                sock.close()
            except OSError:
                pass

    def _on_line(self, sock, line: str):
        if line.startswith("PING"):
            sock.sendall(("PONG" + line[4:] + "\r\n").encode())
            return
        if line.startswith("RECONNECT") or " RECONNECT" in line[:60]:
            raise ConnectionError("server asked to reconnect")
        parsed = parse_privmsg(line)
        if not parsed:
            return
        user, text = parsed
        self.emit(time.time(), user, text)


def make_chat(src, on_message, stop, chat_dir_fn=None, cfg=None, info=None):
    """Build the chat reader for a Source, or None when the platform has no chat reader."""
    if src.chat_kind == "twitch":
        return ChatClient(src.key, on_message, stop, chat_dir_fn, login=src.handle)
    if src.chat_kind == "youtube":
        from .ytchat import YouTubeChat
        return YouTubeChat(src, on_message, stop, chat_dir_fn)
    if src.chat_kind == "kick":
        from .kickchat import KickChat
        return KickChat(src, on_message, stop, chat_dir_fn, cfg)
    return None
