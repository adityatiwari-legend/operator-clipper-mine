"""Kick chat reader (anonymous). Kick's realtime layer moved from Pusher to Centrifugo in 2026; the realtime
endpoint reports which provider to use, so both are handled, with the legacy Pusher keys as a last resort."""
from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from datetime import datetime

from .chat import BaseChat
from .sources import DESKTOP_UA, http_post_json, kick_channel

EMOTE = re.compile(r"\[emote:\d+:([^\]]+)\]")
CHAT_EVENT = "App\\Events\\ChatMessageEvent"


def clean_content(s: str) -> str:
    return EMOTE.sub(r"\1", s or "").strip()


def parse_chat_event(data) -> tuple[float, str, str] | None:
    """ChatMessageEvent payload (JSON string or dict) -> (ts, username, text)."""
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except ValueError:
            return None
    if not isinstance(data, dict):
        return None
    user = (data.get("sender") or {}).get("username") or ""
    text = clean_content(data.get("content", ""))
    if not user or not text:
        return None
    ts = time.time()
    try:
        t = datetime.fromisoformat(data["created_at"]).timestamp()
        if abs(ts - t) < 120:
            ts = t
    except (KeyError, ValueError, TypeError):
        pass
    return ts, user, text


class KickChat(BaseChat):
    def __init__(self, src, on_message, stop, chat_dir_fn=None, cfg=None):
        super().__init__(src.key, on_message, stop, chat_dir_fn)
        self.src = src
        self.cc = cfg.chat if cfg is not None else None
        self.provider = ""

    def _session(self):
        ch = kick_channel(self.src.handle)
        chatroom = (ch.get("chatroom") or {}).get("id")
        channel_id = ch.get("id") or chatroom
        if not chatroom:
            raise ConnectionError("kick: no chatroom id")
        self.log.info("kick chatroom %s (channel %s)", chatroom, ch.get("slug"))
        asyncio.run(self._run(chatroom, channel_id))

    async def _run(self, chatroom, channel_id):
        errors = []
        providers = []
        try:
            url = (self.cc.kick_realtime_url if self.cc else
                   "https://web.kick.com/api/v1/realtime/channels/{channel_id}/chat/connection").format(
                channel_id=channel_id)
            resp = http_post_json(url, {"client": {"id": f"clipper-{uuid.uuid4().hex[:12]}", "type": "web"},
                                        "capabilities": {"accepted_providers": [{"provider": "pusher"},
                                                                                {"provider": "centrifugo"}]}},
                                  {"Origin": "https://kick.com", "Referer": "https://kick.com/"})
            providers = (resp.get("data") or {}).get("connections") or []
        except Exception as e:
            errors.append(f"realtime config: {e}")
        for p in providers:
            try:
                cred = p.get("credentials") or {}
                if p.get("provider") == "centrifugo" and cred.get("url"):
                    self.provider = "centrifugo"
                    await self._centrifugo(cred["url"], chatroom)
                    return
                if p.get("provider") == "pusher" and cred.get("app_key"):
                    self.provider = "pusher"
                    await self._pusher(cred["app_key"], cred.get("cluster", "us2"), chatroom)
                    return
            except Exception as e:
                errors.append(f"{p.get('provider')}: {e}")
                if self.stop_evt.is_set():
                    return
        keys = list(self.cc.kick_pusher_keys) if self.cc else []
        cluster = self.cc.kick_pusher_cluster if self.cc else "us2"
        for k in keys:  # legacy fallback
            try:
                self.provider = "pusher"
                await self._pusher(k, cluster, chatroom)
                return
            except Exception as e:
                errors.append(f"pusher {k[:6]}...: {e}")
        raise ConnectionError("kick chat unavailable: " + "; ".join(errors)[:300])

    # -- Centrifugo --------------------------------------------------------------------------
    async def _centrifugo(self, url, chatroom):
        import websockets
        cid = f"clipper-{uuid.uuid4().hex[:12]}"
        tok = http_post_json("https://web.kick.com/api/v1/realtime/auth/connection", {"client_id": cid},
                             {"Origin": "https://kick.com"}).get("data", {}).get("token", "")
        async with websockets.connect(url, open_timeout=15, origin="https://kick.com",
                                      user_agent_header=DESKTOP_UA, ping_interval=None) as ws:
            await ws.send(json.dumps({"id": 1, "connect": {"name": "js", "token": tok}}))
            await ws.send(json.dumps({"id": 2, "subscribe": {"channel": f"chatrooms.{chatroom}.v2"}}))
            self.log.info("kick chat connected (centrifugo, chatroom %s)", chatroom)
            t0 = time.time()
            ttl = 2400  # connection tokens live 45 min; reconnect before
            while not self.stop_evt.is_set() and time.time() - t0 < ttl:
                try:
                    raw = await asyncio.wait_for(ws.recv(), 1.0)
                except asyncio.TimeoutError:
                    continue
                for line in str(raw).split("\n"):
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        m = json.loads(line)
                    except ValueError:
                        continue
                    if m == {}:
                        await ws.send("{}")  # centrifugo ping -> pong
                        continue
                    if "error" in m.get("subscribe", {}) or (m.get("error") and m.get("id") in (1, 2)):
                        raise ConnectionError(f"centrifugo error {m}")
                    pub = (m.get("push") or {}).get("pub") or {}
                    env = pub.get("data")
                    if isinstance(env, dict) and env.get("event") == CHAT_EVENT:
                        self._deliver(env.get("data"))

    # -- Pusher (legacy) ---------------------------------------------------------------------
    async def _pusher(self, key, cluster, chatroom):
        import websockets
        url = f"wss://ws-{cluster}.pusher.com/app/{key}?protocol=7&client=js&version=8.4.0-rc2&flash=false"
        async with websockets.connect(url, open_timeout=15, ping_interval=None) as ws:
            hello = json.loads(await asyncio.wait_for(ws.recv(), 10))
            if hello.get("event") == "pusher:error":
                raise ConnectionError(str((hello.get("data") or {}).get("message", hello))[:120])
            await ws.send(json.dumps({"event": "pusher:subscribe",
                                      "data": {"auth": "", "channel": f"chatrooms.{chatroom}.v2"}}))
            self.log.info("kick chat connected (pusher %s..., chatroom %s)", key[:6], chatroom)
            while not self.stop_evt.is_set():
                try:
                    raw = await asyncio.wait_for(ws.recv(), 1.0)
                except asyncio.TimeoutError:
                    continue
                m = json.loads(raw)
                ev = m.get("event")
                if ev == "pusher:ping":
                    await ws.send(json.dumps({"event": "pusher:pong", "data": {}}))
                elif ev == CHAT_EVENT:
                    self._deliver(m.get("data"))

    def _deliver(self, data):
        p = parse_chat_event(data)
        if p:
            self.emit(*p)
