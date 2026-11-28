"""CLI: python -m clipper <command>."""
from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

from . import config as C
from .platform_utils import install_signal_handlers, keep_awake, popen_kwargs
from .store import Store


def _cfg(args):
    cfg = C.load(getattr(args, "config", None))
    C.setup_logging(cfg)
    return cfg


# ---------------------------------------------------------------- watch
def _sources(cfg, args):
    from .sources import parse_all, parse_source, with_stream_opts
    urls = list(getattr(args, "stream", None) or []) + list(getattr(args, "channel", None) or [])
    if urls:
        return [with_stream_opts(cfg, parse_source(u, cfg.names)) for u in urls]
    return parse_all(cfg)


def _flat(d: dict, prefix: str = "") -> dict:
    out = {}
    for k, v in (d or {}).items():
        if isinstance(v, dict) and k != "layouts":
            out.update(_flat(v, f"{prefix}{k}."))
        else:
            out[f"{prefix}{k}"] = v
    return out


def cmd_watch(args):
    with keep_awake():   # the machine must not sleep while recording (caffeinate on macOS, SetThreadExecutionState on Windows)
        return _watch(args)


def _watch(args):
    from .cutter import Cutter
    from .recorder import kill_all_children
    from .sources import parse_all
    from .streamset import StreamSet
    cfg = _cfg(args)
    explicit = bool(getattr(args, "stream", None) or getattr(args, "channel", None))
    sources = _sources(cfg, args)
    if args.autopost:
        cfg.youtube.autopost = True
        cfg.cli_overrides = {"youtube": {"autopost": True}}   # survives settings reloads
    log = logging.getLogger("clipper.main")
    store = Store(cfg.db_path)
    stop = threading.Event()

    def on_sig(signum, _frame):
        log.info("signal %s received, shutting down", signum)
        stop.set()
    install_signal_handlers(on_sig)   # Ctrl+C everywhere; SIGTERM / SIGBREAK where the OS has them (never raises)

    recorders: dict = {}
    detectors: dict = {}
    cutter = Cutter(cfg, store, recorders, stop, detectors)
    streamset = StreamSet(cfg, cutter, recorders, detectors)
    cutter.start()
    for src in sources:
        streamset._spawn(src, start=False)
    for it in streamset.items.values():
        it.det.start_ticker()
        it.rec.start()
    for it in streamset.items.values():
        for t in (it.poller, it.chat):
            if t:
                t.start()
    live_sources = streamset.sources   # mutated in place when streams are added or removed
    # Posting engine: one worker per enabled account in data/accounts.json (modes, limits and criteria are per account;
    # the Accounts page edits them live). Created from the old config + token files on first start.
    from . import posting
    engine = posting.PostingEngine(cfg, store, stop)
    try:
        engine.start()
        auto = [w.account_id for w in engine.workers.values() if (a := w._acct()) and w.effective_mode(a) == "auto"]
        log.info("posting engine: %d account(s), auto: %s", len(engine.workers), ", ".join(auto) or "none (manual review mode)")
    except Exception:  # noqa: BLE001
        log.exception("posting engine failed to start (clips will only be queued)")
    try:   # past-stream clipping worker (clipper vod ...): shares the store and the stop event
        from . import vod
        vod.VodWorker(cfg, store, stop).start()
        log.info("VOD worker started (queue: clipper vod --list)")
    except (ImportError, AttributeError) as e:
        log.info("past-stream clipping worker not available (%s)", e)
    except Exception:  # noqa: BLE001
        log.exception("VOD worker failed to start")
    if getattr(cfg.trends, "enabled", True):   # daily trend radar: rewrites playbook.md from what is winning now
        try:
            from . import trends
            trends.TrendRadar(cfg, store, stop).start()
            log.info("%s", trends.status_line(cfg))
        except Exception:  # noqa: BLE001
            log.exception("trend radar failed to start (the clipper keeps running)")
    log.info("watching %s (Ctrl+C to stop)", ", ".join(f"{s.key}[{s.chat_kind}]" for s in sources) or "nothing yet")
    from .notify import Reporter, check_login, send
    Reporter(cfg, store, recorders, cutter, live_sources, stop, lambda: engine).start()

    def discovery_loop():
        """Calm streams in a game with a niche keyword (a pack [seo] match) get a periodic first-look window (detect.discovery_minutes)."""
        from .sources import seo_match
        while not stop.wait(60):
            now = time.time()
            for s in list(live_sources):
                rec, det = recorders.get(s.key), detectors.get(s.key)
                sess = rec.current_session() if rec else None
                if not sess or not det or now - sess.start_wall < 180:
                    continue
                info = rec.info
                if seo_match(cfg, (info.game if info else ""), (info.title if info else ""), getattr(s, "niche", "")):
                    det.discovery_trigger(now)
    if float(getattr(cfg.detect, "discovery_minutes", 0) or 0) > 0:
        threading.Thread(target=discovery_loop, daemon=True, name="discovery").start()
    send(cfg, "run", "Operator Clipper is running",
         f"Watching {len(sources)} streams. Autopost {'ON' if engine.autopost else 'OFF (review mode)'}. "
         "Check progress: python -m clipper status")
    if engine.autopost:
        check_login(cfg)

    # ---- hot reload: data/streams.json and data/settings.json are written by the review page's settings panel
    interval = float(os.environ.get("CLIPPER_RELOAD_SECONDS", "10") or 10)
    stamp = C.override_stamp()
    last_poll = time.time()

    def poll_overrides():
        nonlocal stamp
        st = C.override_stamp()
        if st == stamp:
            return
        streams_changed, settings_changed = st[0] != stamp[0], st[1] != stamp[1]
        stamp = st
        before = _flat(getattr(cfg, "settings_overrides", {}))
        try:
            C.refresh(cfg)
        except Exception:  # noqa: BLE001  (half-written or hand-broken file: keep what is running)
            log.exception("could not reload data/streams.json / settings.json; keeping the current setup")
            return
        if settings_changed:
            after = _flat(getattr(cfg, "settings_overrides", {}))
            ch = sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))
            log.info("settings reloaded from data/settings.json: %s", ", ".join(
                f"{k}={after[k]!r}" if k in after else f"{k} (reset to config.toml)" for k in ch) or "no value changes")
        if streams_changed and not explicit:
            try:
                if C.streams_path().exists():
                    C._read_override(C.streams_path(), list, strict=True)   # unreadable file: keep what runs
                desired = parse_all(cfg)
            except ValueError as e:
                log.error("data/streams.json is unusable (%s); keeping the current streams", e)
                return
            d = streamset.apply(desired)
            log.info("streams reloaded: +%d added, -%d removed, %d restarted, %d updated live, now watching %d",
                     len(d["added"]), len(d["removed"]), len(d["restart"]), len(d["inplace"]), len(streamset.items))
    try:
        while not stop.wait(1):
            if time.time() - last_poll >= interval:
                last_poll = time.time()
                try:
                    poll_overrides()
                except Exception:  # noqa: BLE001
                    log.exception("override poll failed")
    finally:
        send(cfg, "run", "Operator Clipper stopped", "The clipper is no longer watching streams.")
        streamset.stop_all()
        engine.stop_all()
        streamset.join_all(timeout=40)
        cutter.join(timeout=5)
        kill_all_children()
        log.info("stopped cleanly")
    return 0


# ---------------------------------------------------------------- test-chat
def cmd_test_chat(args):
    from .chat import make_chat
    from .sources import detect_cfg, parse_source, with_stream_opts
    from .spikes import Detector
    cfg = _cfg(args)
    src = with_stream_opts(cfg, parse_source(args.channel, cfg.names))
    if not src.chat_enabled:
        print(f"{src.key}: platform '{src.platform}' has no chat reader (audio-only detection)")
        return 1
    stop = threading.Event()
    t0 = time.time()
    shown = [0]

    def on_bucket(i):
        flags = "SPIKE" if i["is_spike"] else ("warmup" if not i["warmed"] else "-")
        failed = [k for k, v in i["checks"].items() if not v]
        print(f"{datetime.fromtimestamp(i['bucket_end']).strftime('%H:%M:%S')} count={i['count']:4d} "
              f"users={i['users']:3d} uniq={i['unique_ratio']:.2f} mean={i['mean']:6.1f} std={i['std']:5.1f} "
              f"med={i['median']:5.1f} {flags:6s} fails={failed} top={i['top'][:3]}", flush=True)
        for m in i["samples"][:3]:
            print(f"      > {m[:100]}", flush=True)
    det = Detector(src.key, detect_cfg(cfg, src), on_bucket=on_bucket, chat_enabled=True)
    det.start_ticker()

    def on_msg(ts, u, t, sc=False):
        det.feed(ts, u, t, sc)
    chat = make_chat(src, on_msg, stop, None, cfg)
    chat.start()
    print(f"listening to {src.platform}:{src.handle} for {args.seconds}s (bucket={cfg.detect.bucket_seconds}s)")
    try:
        while time.time() - t0 < args.seconds:
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    stop.set()
    det.stop()
    if chat.sock:
        try:
            chat.sock.shutdown(2)
        except OSError:
            pass
    print(f"done: {chat.messages} messages received ({chat.messages / max(1, args.seconds):.1f}/s)")
    return 0


# ---------------------------------------------------------------- sources
def cmd_sources(args):
    from .sources import apply_meta, fetch_meta, new_info, parse_all
    cfg = _cfg(args)
    for src in parse_all(cfg):
        info = new_info(src)
        print(f"{src.key}\n  platform={src.platform} chat={src.chat_kind} lang={src.lang} "
              f"detect={src.detect_overrides or 'defaults'} url={src.url}\n  record={src.record_url}")
        apply_meta(info, src, fetch_meta(src))
        kw = None
        from .sources import seo_match
        from .niches import resolve
        nid = resolve(cfg, None, info.game, info.title, source=src.niche)
        kw = seo_match(cfg, info.game, info.title, nid)
        print(f"  live={info.live} name={info.display_name!r} game={info.game!r}\n  title={info.title!r}"
              f"\n  niche={nid}{' (set on the stream)' if src.niche else ''} keyword={kw['keyword'] if kw else None}")
    return 0


# ---------------------------------------------------------------- test-cut
def cmd_test_cut(args):
    from .cutter import analyse_and_render, make_ctx, probe
    cfg = _cfg(args)
    cfg.notify.enabled = False  # tests never pop notifications
    if args.layout:
        cfg.clip.layout = args.layout
        cfg.clip.layouts = {}  # force this look instead of the per-clip rotation
    src = Path(args.video).expanduser().resolve()
    dur_total = float(probe(src).get("format", {}).get("duration", 0) or 0)
    a = max(0.0, args.at - cfg.clip.context_before)
    b = args.at + cfg.clip.context_after
    if dur_total:
        b = min(b, dur_total)
    cid = f"test-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{os.getpid() % 10000:04d}"
    spike = {"channel": "test", "wall_ts": time.time(), "source": "chat", "count": 0, "users": 0, "unique_ratio": 0.0,
             "baseline_mean": 0, "chat_z": 0.0, "top_tokens": [], "samples": [], "superchats": 0, "mix": {},
             "audio_z": None, "hook": "chat went crazy", "file": str(src), "at": args.at}
    from .spikes import pre_score
    spike["pre_score"] = pre_score(spike, None)
    (cfg.clips_dir / cid).mkdir(parents=True, exist_ok=True)
    ctx = make_ctx(cfg, "test-local", "test", args.streamer, args.game or "", args.stream_title or "", args.url, spike,
                   args.streamer, niche=args.niche or "")
    ctx["spike_rel"] = args.at - a
    ctx["lang"] = args.lang
    ctx["timeline"] = [{"t": float(t), "count": 0, "users": 0, "top": [], "samples": [], "audio_z": None}
                       for t in range(0, int(b - a), 5)]
    store = Store(cfg.db_path)
    dec = analyse_and_render(cfg, store, cid, ctx, src, a, b - a, no_ai=args.no_ai)
    if not args.queue and dec.get("status") in ("pending", "skipped"):
        store.set_status(cid, "rejected", "test clip (not queued; use --queue)")
    out = cfg.clips_dir / cid / "clip.mp4"
    print(json.dumps({k: v for k, v in dec.items() if k != "description"}, indent=1, ensure_ascii=False))
    print("description:\n" + dec["description"])
    print(f"clip: {out}\nthumb: {out.parent / 'thumb.jpg'}\nid: {cid}")
    return 0


# ---------------------------------------------------------------- queue cmds
def cmd_list(args):
    cfg = _cfg(args)
    rows = Store(cfg.db_path).list()
    if not rows:
        print("(queue empty)")
    for r in rows:
        sc = f"{r['score']:.1f}" if r.get("score") is not None else "-"
        du = f"{r['duration']:.0f}s" if r.get("duration") else "-"
        print(f"{r['id']:36s} {r['status']:9s} {sc:>4s} {du:>4s} {(r.get('platform') or '-'):8s} "
              f"{(r['title'] or '')[:58]:58s} {r['url'] or ''}")
    return 0


def cmd_post(args):
    """Post by hand from the terminal: `post <id>` to the clip's YouTube account (or --channel / --account), or
    `post --all` to run every enabled auto-or-manual YouTube account's ranked queue once within its limits."""
    from . import accounts, posting, youtube
    cfg = _cfg(args)
    accounts.migrate_if_needed(cfg)
    store = Store(cfg.db_path)
    now = time.time()
    plan: list[tuple[dict, dict]] = []        # (account, clip)
    if args.all:
        for a in accounts.list(cfg, "youtube"):
            if not a.get("enabled", True):
                continue
            cap, used = posting.cap_today(a, store, now), store.posts_since(a["id"], now - 86400)
            print(f"{a['id']} ({a.get('name')}): daily cap now {cap}; used {used} in 24h")
            per = store.posts_by_stream_since(a["id"], now - 86400)
            chosen = 0
            for c, pr in posting.rank(cfg, a, store, now):
                sk = c.get("stream_key") or c["channel"]
                age = (now - c["created_wall"]) / 3600.0
                reason = ""
                if used + chosen >= cap:
                    reason = f"daily cap {cap} reached"
                elif per.get(sk, 0) >= int(a["limits"].get("per_streamer_daily", 5)):
                    reason = "per-streamer cap reached"
                print(f"  {'POST' if not reason else 'skip'} prio={pr:5.2f} score={c.get('score')} age={age:4.1f}h {c['id']} "
                      f"{c['title'][:50]!r}" + (f"  [{reason}]" if reason else ""))
                if not reason:
                    chosen += 1
                    per[sk] = per.get(sk, 0) + 1
                    plan.append((a, c))
    elif args.id:
        c = store.get(args.id)
        if not c:
            print(f"no such clip: {args.id}")
            return 1
        ch = getattr(args, "channel", None) or getattr(args, "account", None)
        a = posting.route_youtube(cfg, c, ch)
        if a is None:
            print("no YouTube account is set up (Accounts page, or `python -m clipper auth`)")
            return 1
        plan.append((a, c))
    else:
        print("give a clip id or --all")
        return 1
    if not plan:
        print("nothing to post")
        return 0
    for a, c in plan:
        if args.dry_run:
            youtube.upload_to(cfg, a, c, dry_run=True)
            continue
        try:
            _vid, url = posting.post_one(cfg, store, a, c, manual=True)
            print(f"uploaded {c['id']} to {a.get('name')} -> {url}")
        except youtube.QuotaExceeded as e:
            print(f"quota/upload limit reached ({e}); stopping. Retry after midnight Pacific.")
            return 2
        except Exception as e:  # noqa: BLE001
            from . import secrets
            print(f"failed {c['id']}: {secrets.scrub(e)}")
    return 0


# ---------------------------------------------------------------- Instagram
def cmd_ig_check(args):
    from . import accounts, secrets
    from . import instagram as ig
    cfg = _cfg(args)
    accounts.migrate_if_needed(cfg)
    igs = accounts.list(cfg, "instagram")
    if not igs:
        conns = accounts.connections(cfg)
        print("Instagram: no account added yet." if conns else ig.SETUP_NEEDED)
        return 1
    bad = 0
    for a in igs:
        conn = accounts.acct_connection(cfg, a)
        try:
            conn = ig.ensure_fresh_connection(cfg, conn)
            tok = ig.connection_token(cfg, conn)
            d = ig._call("GET", f"{ig.GRAPH}/{cfg.instagram.api_version}/{a['remote_id']}?fields=id,username", tok)
            print(f"{a['id']}: connected as @{d.get('username') or a.get('name')} (Instagram id {a['remote_id']}); "
                  f"mode {a.get('mode')}, max {a['limits']['posts_per_day']}/day, min score {a['criteria']['min_score']}")
            left = ig.days_left(conn)
            if conn.get("token_kind") == "system_user" or left > 3000:
                print("  Token: system-user token from Unified login. It does not expire (expiry set to Never in your app).")
            else:
                print(f"  Token valid for about {left:.0f} more days. It does not renew itself.")
                if left < ig.WARN_WHEN_LEFT_DAYS:
                    print("  Renew soon. " + ig.RENEW_STEPS)
            try:
                used, total = ig.quota_for(cfg, a)
                print(f"  Publishing quota: {used}/{total} used in the last 24 h")
            except ig.IGError as e:
                print(f"  Publishing quota: could not read ({secrets.scrub(e)})")
        except ig.IGError as e:
            bad += 1
            print(f"{a['id']}: check failed: {secrets.scrub(e)}")
    return 1 if bad else 0


def cmd_post_ig(args):
    from . import accounts, posting, secrets
    from . import instagram as ig
    cfg = _cfg(args)
    accounts.migrate_if_needed(cfg)
    store = Store(cfg.db_path)
    igs = [a for a in accounts.list(cfg, "instagram") if a.get("enabled", True)]
    want = getattr(args, "account", None)
    acct = next((a for a in igs if a["id"] == want), None) if want else (igs[0] if igs else None)
    if acct is None:
        print("no Instagram account is set up (see INSTAGRAM_SETUP.md)")
        return 1
    if args.all:
        if not args.dry_run:
            print("--all only works with --dry-run (it shows the autopost order). Posting happens when the account is in "
                  "auto mode, or with post-ig <id>.")
            return 1
        now = time.time()
        used, cap = store.posts_since(acct["id"], now - 86400), posting.cap_today(acct, store, now)
        last = store.last_post_wall(acct["id"])
        nxt = (last + float(acct["limits"]["min_gap_min"]) * 60) if last else now
        print(f"{acct['id']}: {used}/{cap} posted in 24h; min gap {acct['limits']['min_gap_min']:.0f} min; "
              f"next allowed {datetime.fromtimestamp(max(nxt, now)).strftime('%H:%M')}; mode {acct.get('mode')}")
        q = posting.quiet_until(acct, now)
        if q:
            print(f"quiet hours now: paused until {datetime.fromtimestamp(q).strftime('%H:%M')}")
        per = store.posts_by_stream_since(acct["id"], now - 86400)
        chosen = []
        for c, pr in posting.rank(cfg, acct, store, now):
            sk = c.get("stream_key") or c["channel"]
            reason = ""
            if used + len(chosen) >= cap:
                reason = f"daily cap {cap} reached"
            elif per.get(sk, 0) + sum(1 for x in chosen if (x.get("stream_key") or x["channel"]) == sk) >= acct["limits"]["per_streamer_daily"]:
                reason = "per-streamer cap reached"
            age = (now - c["created_wall"]) / 3600.0
            print(f"  {'POST' if not reason else 'hold'} prio={pr:5.2f} score={c.get('score')} age={age:4.1f}h "
                  f"{c['id']} {c['title'][:50]!r}" + (f"  [{reason}]" if reason else ""))
            if not reason:
                chosen.append(c)
        if not chosen:
            print("nothing would be posted")
        return 0
    if not args.id:
        print("give a clip id (or --all --dry-run)")
        return 1
    c = store.get(args.id)
    if not c:
        print(f"no such clip: {args.id}")
        return 1
    if args.dry_run:
        if c.get("ig_status") == "posted":
            print(f"note: already on Instagram: {c.get('ig_url')}")
        ig.publish_to(cfg, acct, c, dry_run=True)
        print("(dry run: nothing was sent)")
        return 0
    try:
        mid, url = posting.post_one(cfg, store, acct, c, manual=True, progress=lambda t: print(f"  {t}", flush=True))
        print(f"posted {c['id']} to Instagram ({acct.get('name')}) -> {url}")
        return 0
    except ig.IGRateLimit as e:
        print(f"Instagram limit reached: {secrets.scrub(e)}. Try again later.")
        return 2
    except Exception as e:  # noqa: BLE001
        print(f"failed {c['id']}: {secrets.scrub(e)}")
        return 1


def cmd_reject(args):
    cfg = _cfg(args)
    store = Store(cfg.db_path)
    if not store.get(args.id):
        print(f"no such clip: {args.id}")
        return 1
    store.set_status(args.id, "rejected")
    print(f"rejected {args.id}")
    return 0


def cmd_auth(args):
    """Sign a YouTube channel in from the terminal. Same result as the Accounts page: the login goes into the
    secret store and data/accounts.json (not into a token file)."""
    from . import accounts, youtube
    cfg = _cfg(args)
    accounts.migrate_if_needed(cfg)
    ch = youtube.channel_info(cfg, args.channel)
    print(f"Signing in for channel '{ch['name']}' ({ch['title']}). In the browser, pick the {ch['title']} channel.")
    try:
        youtube.get_credentials(cfg, interactive=True, channel=ch["name"])
    except youtube.SetupNeeded as e:
        print(e)
        return 1
    if ch["name"] == "main":
        from .notify import write_auth_stamp
        write_auth_stamp(cfg)
    a = youtube.legacy_account(cfg, ch["name"])
    print(f"Connected as account {a['id'] if a else ch['name']}. The login is in the secret store "
          f"({__import__('clipper.secrets', fromlist=['x']).backend()}).")
    return 0


# ---------------------------------------------------------------- status
def _ago(ts, now):
    if not ts:
        return "-"
    d = now - ts
    return f"{d / 60:.0f} min ago" if d < 3600 else f"{d / 3600:.1f} h ago"


def cmd_status(args):
    from . import youtube
    from .notify import auth_age_days
    cfg = _cfg(args)
    store = Store(cfg.db_path)
    now = time.time()
    yt = cfg.youtube
    st = None
    sp = cfg.data_dir / "status.json"
    if sp.exists():
        try:
            st = json.loads(sp.read_text(encoding="utf-8"))
        except ValueError:
            st = None
    running = bool(st) and now - st.get("updated", 0) < 60
    print("=" * 72)
    if running:
        up_h = (now - st["started"]) / 3600
        print(f"RUNNING for {up_h:.1f} h   autopost {'ON' if st['autopost'] else 'OFF (review mode)'}   "
              f"disk {st['disk_gb']} GB")
        ai = st["ai"]
        print(f"Claude AI: {'OK' if ai['ok'] else 'DOWN since ' + _ago(ai['down_since'], now) + ' (' + ai['last_error'][:60] + ')'}"
              f"   workers busy {st['busy_workers']}/{st['workers']}   moments waiting {st['queue']}")
        s = st["stats"]
        print(f"This run: {s['moments']} moments -> {s['ready']} clips ready, {s['review']} held for review, "
              f"{s['skipped']} skipped by AI, {s['rejected']} low score, {s['uploaded']} posted")
        print(f"\nLIVE NOW ({len(st['live'])}/{st['streams_total']}):")
        per = st.get("per_stream", {})
        for x in sorted(st["live"], key=lambda x: x["since"]):
            ps = per.get(x["key"], {})
            print(f"  {x['name'][:24]:24s} {(now - x['since']) / 3600:4.1f} h  moments {ps.get('moments', 0):3d}  "
                  f"clips {ps.get('ready', 0):3d}  {(x['title'] or x['game'])[:40]}")
        if st.get("next_upload_at"):
            print(f"\nNext post not before {datetime.fromtimestamp(st['next_upload_at']).strftime('%H:%M')}")
    else:
        print("NOT RUNNING (start it with: python -m clipper start)" + (f"  last seen {_ago(st.get('updated'), now)}" if st else ""))
    from . import accounts, posting
    accounts.migrate_if_needed(cfg, store)
    rows = store.list()
    day = [r for r in rows if (r.get("created_wall") or 0) >= now - 86400]
    by = {}
    for r in day:
        by[r["status"]] = by.get(r["status"], 0) + 1
    print(f"\nLAST 24 H: " + ", ".join(f"{v} {k}" for k, v in sorted(by.items())) if by else "\nLAST 24 H: no clips yet")
    print("\nACCOUNTS:")
    for a in accounts.list(cfg):
        sm = posting.summary(cfg, store, a, now, watcher_running=running, with_queue=False)
        nxt = ("manual" if a.get("mode") != "auto" else
               (datetime.fromtimestamp(sm["next_post_wall"]).strftime("%H:%M") if sm.get("next_post_wall") else "when the clipper runs"))
        q = posting.quiet_until(a, now)
        extra = (f"  PAUSED: {sm['paused_reason']}" if sm["paused_reason"] else "") + \
                (f"  quiet until {datetime.fromtimestamp(q).strftime('%H:%M')}" if q and a.get("mode") == "auto" else "") + \
                (f"  ERROR: {sm['error'][:60]}" if sm["error"] else "")
        print(f"  {a['id']:18s} {(a.get('name') or '')[:20]:20s} {sm['state']:13s} {a.get('mode'):6s} "
              f"today {sm['today']}/{sm['cap']}  next {nxt}{extra}")
    if not accounts.list(cfg):
        print("  none yet: connect one on the Accounts page")
    ranked = youtube.rank_pending(store, yt, now)
    if ranked:
        print(f"\nUP NEXT ({len(ranked)} pending):")
        for c, pr, reason in ranked[:8]:
            tag = "next " if not reason else "hold "
            print(f"  {tag}{c.get('score') or 0:4.1f}  {(c.get('display_name') or c['channel'])[:16]:16s} "
                  f"{(c['title'] or '')[:46]:46s}" + (f"  [{reason[:50]}]" if reason else ""))
    ups = [r for r in rows if r["status"] == "uploaded"][-5:]
    if ups:
        print("\nRECENTLY POSTED:")
        for r in reversed(ups):
            print(f"  {_ago(r.get('uploaded_wall'), now):12s} {(r['title'] or '')[:50]:50s} {r['url']}")
    try:
        from . import trends
        print(trends.status_line(cfg))
    except Exception as e:  # noqa: BLE001
        print(f"Trend radar: status unavailable ({e.__class__.__name__})")
    for a in accounts.list(cfg, "youtube"):
        days = auth_age_days(cfg, a["id"])
        if days is not None and float(getattr(yt, "login_expiry_days", 7) or 0) > 0:
            left = float(getattr(yt, "login_expiry_days", 7)) - days
            print(f"\nYouTube login {a['id']}: signed in {days:.1f} days ago, "
                  + (f"about {left:.1f} days left" if left > 0 else "EXPIRED: reconnect it on the Accounts page"))
    print("=" * 72)
    return 0


# ---------------------------------------------------------------- export for Instagram / TikTok / Facebook
def cmd_export(args):
    from .export import export_clips
    cfg = _cfg(args)
    store = Store(cfg.db_path)
    paths = export_clips(cfg, store, args.ids or None, Path(args.dest).expanduser() if args.dest else None)
    for p in paths:
        print(p)
    print(f"exported {len(paths)} clip(s) with caption .txt files" + (f" to {paths[0].parent}" if paths else ""))
    return 0


# ---------------------------------------------------------------- past streams (VOD)
def _hms_ok(v) -> bool:
    import re
    return v is None or bool(re.fullmatch(r"\d{1,3}(:[0-5]?\d){0,2}", str(v).strip()))


def cmd_vod(args):
    """clipper vod <url> [...] | --list | --cancel <id>; the work itself lives in clipper/vod.py."""
    try:
        from . import vod
        run = vod.cli
    except (ImportError, AttributeError):
        print("Past-stream clipping is not installed yet (clipper/vod.py with cli() is missing).")
        return 1
    modes = [bool(args.url), bool(args.list), bool(args.cancel)]
    if sum(modes) != 1:
        print("give exactly one of: a stream link, --list, or --cancel <job id>")
        return 2
    for flag, v in (("--start", args.start), ("--end", args.end)):
        if not _hms_ok(v):
            print(f"{flag} must look like hh:mm:ss (or mm:ss, or seconds), got {v!r}")
            return 2
    if args.url and not args.url.lower().startswith(("http://", "https://")):
        print("the link must start with http:// or https://")
        return 2
    if args.max_clips < 1 or args.max_clips > 50:
        print("--max-clips must be between 1 and 50")
        return 2
    return run(_cfg(args), args) or 0


# ---------------------------------------------------------------- trend radar
def cmd_trends(args):
    """clipper trends [--no-ai] [--review] [--apply-proposal | --discard-proposal | --revert | --watch-add X | --watch-remove X | --list]"""
    from . import trends
    cfg = _cfg(args)
    try:
        if args.apply_proposal:
            r = trends.apply_proposal(cfg)
            print("Proposal applied to the playbook. " + (r.get("summary") or ""))
            return 0
        if args.discard_proposal:
            trends.discard_proposal(cfg)
            print("Proposal discarded; the playbook was not changed.")
            return 0
        if args.revert:
            r = trends.revert(cfg)
            print(f"Playbook restored from {r['restored']} (the version it replaced was backed up too).")
            return 0
        if args.watch_add:
            row = trends.add_watch(cfg, args.watch_add)
            print(f"Added to the watchlist: {row.get('handle') and '@' + row['handle'] or row['channel_id']} {row.get('title', '')}")
            return 0
        if args.watch_remove:
            row = trends.remove_watch(cfg, args.watch_remove)
            print(f"Removed from the watchlist: {row.get('handle') and '@' + row['handle'] or row['channel_id']}")
            return 0
    except trends.TrendBusy as e:
        print(str(e))
        return 1
    except ValueError as e:
        print(str(e))
        return 2
    if args.list:
        rows = trends.load_watchlist(cfg)
        print(f"Watchlist: {len(rows)} channels (max {cfg.trends.max_watchlist}); "
              f"YouTube API key: {'found' if trends.has_api_key(cfg) else 'not set (youtube_api_key.txt)'}; "
              f"mode {cfg.trends.mode}; {trends.status_line(cfg)}")
        for r in rows:
            print(f"  {('@' + r['handle']) if r.get('handle') else r.get('channel_id', ''):26s} {r.get('source', ''):10s} "
                  f"{r.get('title', '')[:34]:34s} {'fails ' + str(r['fails']) if r.get('fails') else ''}")
        prop = trends.load_proposal(cfg)
        if prop:
            print(f"\nPENDING PROPOSAL from {prop.get('created')}: {prop.get('summary', '')}\n"
                  "  apply: python -m clipper trends --apply-proposal   discard: --discard-proposal")
        latest = trends.load_latest(cfg)
        if latest:
            print("\n" + trends.format_report(cfg, latest))
        return 0
    store = Store(cfg.db_path)
    print("Running the trend radar (this fetches about 25 channel feeds" + ("" if args.no_ai else " and asks Claude for a playbook") + ")...")
    try:
        r = trends.run(cfg, store, use_ai=not args.no_ai, apply=False if args.review else None)
    except trends.TrendBusy as e:
        print(str(e))
        return 1
    print(trends.format_report(cfg, r))
    if r["status"] == "proposed":
        print("\nProposal saved. Apply: python -m clipper trends --apply-proposal   (or in Settings > Trends)")
    return 0 if r["status"] != "error" else 1


# ---------------------------------------------------------------- review page
def cmd_review(args):
    from .review import serve
    return serve(_cfg(args), port=args.port, open_browser=not args.no_open, rotate_key=getattr(args, "rotate_key", False))


# ---------------------------------------------------------------- start (watcher + review page together)
def _wait_http(url: str, timeout: float, alive) -> bool:
    """True once the local review server answers (any HTTP status counts); False on timeout or when alive() says the
    process that should serve it has died."""
    import urllib.error
    import urllib.request
    end = time.time() + timeout
    while time.time() < end and alive():
        try:
            urllib.request.urlopen(url.split("?", 1)[0], timeout=2).close()
            return True
        except urllib.error.HTTPError:
            return True
        except (urllib.error.URLError, OSError):
            time.sleep(0.4)
    return False


def _stop_child(p, grace: float = 60.0, pre_wait: float = 0.0) -> None:
    """Ask a child to stop the way Ctrl+C would (SIGINT; Windows has no equivalent for a child that shares our
    console, so terminate), then wait up to `grace` seconds before killing it."""
    if pre_wait:   # a terminal Ctrl+C already reached the child: give it a moment before signalling again
        try:
            p.wait(pre_wait)
        except subprocess.TimeoutExpired:
            pass
    if p.poll() is not None:
        return
    try:
        if os.name == "nt":
            p.terminate()
        else:
            p.send_signal(signal.SIGINT)
    except OSError:
        pass
    try:
        p.wait(grace)
    except subprocess.TimeoutExpired:
        p.kill()
        p.wait(10)


def cmd_start(args):
    """One command for everything: the watcher (record, detect, cut, post) and the review page, together. Creates
    config.toml from config.example.toml on first run, opens the review page in the browser once it answers, keeps the
    machine awake, and Ctrl+C stops both."""
    import shutil as _sh
    import webbrowser
    cfg_arg = getattr(args, "config", None)
    cfg_path = Path(cfg_arg).expanduser() if cfg_arg else C.ROOT / "config.toml"
    if not cfg_path.is_absolute():
        cfg_path = Path.cwd() / cfg_path
    if not cfg_path.exists():
        example = C.ROOT / "config.example.toml"
        if not example.exists():
            print(f"{cfg_path} is missing and so is config.example.toml; cannot start", file=sys.stderr)
            return 1
        _sh.copyfile(example, cfg_path)
        print(f"first run: created {cfg_path} from config.example.toml (add streams in the review page, Settings > Streams)")
    from .review import ui_url
    cfg = C.load(str(cfg_path))
    url = ui_url(cfg, args.port)          # creates data/ui_key before the review child reads it
    base = [sys.executable, "-m", "clipper", "--config", str(cfg_path)]
    env = {**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
    kw = {"cwd": str(C.ROOT), "env": env}
    stop = threading.Event()
    install_signal_handlers(lambda *_: stop.set())
    watch_cmd = base + ["watch"] + (["--autopost"] if args.autopost else [])
    procs: dict[str, subprocess.Popen] = {}
    code = 0
    with keep_awake():
        try:
            procs["watch"] = subprocess.Popen(watch_cmd, **kw)
            procs["review"] = subprocess.Popen(base + ["review", "--port", str(args.port), "--no-open"], **kw)
            print(f"Operator Clipper started: watcher + review page. Ctrl+C stops both.\nReview page: {url}")
            opened = False
            while not stop.is_set():
                dead = {k: p.returncode for k, p in procs.items() if p.poll() is not None}
                if dead and not stop.is_set():
                    for k, rc in dead.items():
                        print(f"{k} stopped (exit code {rc}); stopping the other process too", file=sys.stderr)
                    code = next((rc for rc in dead.values() if rc), 0)
                    break
                if not opened:
                    if _wait_http(url, 1.0, lambda: procs["review"].poll() is None):
                        opened = True
                        if not args.no_open:
                            try:
                                webbrowser.open(url)
                            except Exception:  # noqa: BLE001
                                pass
                        print("Review page is up.")
                    continue
                stop.wait(0.5)
        except KeyboardInterrupt:
            pass
        finally:
            print("stopping...")
            for p in procs.values():       # review first (instant), then the watcher (finishes pending cuts)
                _stop_child(p, 60.0, 3.0 if stop.is_set() else 0.0)
    return code


# ---------------------------------------------------------------- models
def cmd_models(args):
    """clipper models: download and verify the two MediaPipe models (face_landmarker.task, yamnet.tflite)."""
    from . import brain, senses
    cfg = _cfg(args)
    root = brain.root(cfg)
    print(f"MediaPipe models go to {root / 'models'}")
    res = senses.download_models(root, progress=lambda t: print(t, flush=True))
    bad = {k: v for k, v in res.items() if v not in ("ok", "downloaded")}
    if bad:
        print("FAILED: " + "; ".join(f"{k}: {v}" for k, v in bad.items()), file=sys.stderr)
        return 1
    print("models ready")
    return 0


# ---------------------------------------------------------------- doctor
def cmd_doctor(args):
    from . import doctor
    return doctor.run(_cfg(args), ci=bool(getattr(args, "ci", False)), port=int(getattr(args, "port", 8765)))


# ---------------------------------------------------------------- selftest
def cmd_selftest(args):
    from . import selftest
    return selftest.run(keep=bool(getattr(args, "keep", False)))


def _utf8_console() -> None:
    """Windows consoles default to a legacy code page: print() of a streamer name with accents would raise."""
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def main(argv=None):
    if os.name == "nt":
        _utf8_console()
    p = argparse.ArgumentParser(prog="clipper")
    p.add_argument("--config", help="path to config TOML")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name, fn, **kw):
        sp = sub.add_parser(name, **kw)
        sp.add_argument("--config", default=argparse.SUPPRESS, help="path to config TOML")
        sp.set_defaults(fn=fn)
        return sp
    sp = add("watch", cmd_watch, help="record, detect, analyse, cut (and upload); mixed platforms")
    sp.add_argument("--stream", action="append", help="stream URL (overrides config streams; repeatable)")
    sp.add_argument("--channel", action="append", help="legacy: twitch login (repeatable)")
    sp.add_argument("--autopost", action="store_true")
    sp = add("start", cmd_start, help="start the watcher and the review page together (first run creates config.toml)")
    sp.add_argument("--port", type=int, default=8765, help="review page port")
    sp.add_argument("--no-open", action="store_true", help="don't open the browser")
    sp.add_argument("--autopost", action="store_true", help="same as watch --autopost")
    sp = add("test-chat", cmd_test_chat, help="print chat buckets for a Twitch / YouTube / Kick URL")
    sp.add_argument("channel", metavar="url")
    sp.add_argument("--seconds", type=int, default=60)
    add("sources", cmd_sources, help="show parsed streams and live status / metadata")
    sp = add("test-cut", cmd_test_cut, help="run the full analyse + cut pipeline on a local video")
    sp.add_argument("video")
    sp.add_argument("--at", type=float, required=True)
    sp.add_argument("--layout", choices=["stack", "headline", "meme", "crop", "blur"])
    sp.add_argument("--no-ai", action="store_true", help="skip the AI pass (heuristic range and templated text)")
    sp.add_argument("--streamer", default="TestStreamer")
    sp.add_argument("--game", default="")
    sp.add_argument("--stream-title", default="")
    sp.add_argument("--lang", default="en", help='spoken language, e.g. "hi" for Hindi/Hinglish (multilingual whisper)')
    sp.add_argument("--niche", default=None, help="niche pack to use (default: by category, else [niche] default)")
    sp.add_argument("--url", default="https://www.twitch.tv/teststreamer")
    sp.add_argument("--queue", action="store_true", help="queue as pending (default: stored as rejected)")
    add("list", cmd_list)
    add("status", cmd_status, help="what is running, live, made, queued and posted")
    sp = add("export", cmd_export, help="copy clips + ready-to-paste captions for Instagram / TikTok / Facebook")
    sp.add_argument("ids", nargs="*", help="clip ids (default: all pending clips at or above min_score_autopost)")
    sp.add_argument("--dest", help="folder (default ~/Downloads/Operator Clipper exports/<date>)")
    sp = add("review", cmd_review, help="open the clip review page (watch, edit titles, post, reject)")
    sp.add_argument("--port", type=int, default=8765)
    sp.add_argument("--no-open", action="store_true", help="don't open the browser")
    sp.add_argument("--rotate-key", action="store_true", help="make a new access key (old links and browser sessions stop working)")
    sp = add("post", cmd_post)
    sp.add_argument("--channel", help="post to this YouTube channel instead of the clip's own (main, india, ...)")
    sp.add_argument("--account", help="post to this account id (yt-main, yt-india, ...)")
    sp.add_argument("id", nargs="?")
    sp.add_argument("--all", action="store_true")
    sp.add_argument("--dry-run", action="store_true")
    sp = add("ig-check", cmd_ig_check, help="check the Instagram token (days left), show account and publishing quota")
    sp = add("post-ig", cmd_post_ig, help="post a clip as an Instagram Reel (or --all --dry-run to see the autopost order)")
    sp.add_argument("--account", help="Instagram account id (default: the first one)")
    sp.add_argument("id", nargs="?")
    sp.add_argument("--all", action="store_true")
    sp.add_argument("--dry-run", action="store_true")
    sp = add("reject", cmd_reject)
    sp.add_argument("id")
    sp = add("auth", cmd_auth)
    sp.add_argument("--channel", default="main", help="which configured YouTube channel to sign in (default main)")
    sp = add("vod", cmd_vod, help="clip a past stream (YouTube video / Twitch VOD / Kick video), list or cancel jobs")
    sp.add_argument("url", nargs="?", help="link to the past stream")
    sp.add_argument("--name", help="streamer name used in titles")
    sp.add_argument("--lang", default="en", help='spoken language: en (default) or hi for Hindi/Hinglish')
    sp.add_argument("--niche", default=None, help="niche pack: gaming, gta6, irl, podcast, events, custom or your own (default: auto)")
    sp.add_argument("--start", help="only look from this time, hh:mm:ss")
    sp.add_argument("--end", help="only look until this time, hh:mm:ss")
    sp.add_argument("--max-clips", type=int, default=10, dest="max_clips", help="stop after this many clips (default 10)")
    sp.add_argument("--now", action="store_true", help="run it here and now instead of queueing for the running clipper")
    sp.add_argument("--list", action="store_true", help="list past-stream jobs")
    sp.add_argument("--cancel", metavar="JOB_ID", help="cancel a job")
    sp = add("trends", cmd_trends, help="trend radar: what Shorts are winning now in your niche, and rewrite the playbook from it")
    sp.add_argument("--no-ai", action="store_true", help="collect and rank only; do not ask Claude or touch the playbook")
    sp.add_argument("--review", action="store_true", help="save the new playbook as a proposal instead of writing it")
    sp.add_argument("--apply-proposal", action="store_true", help="write the pending proposal to playbook.md")
    sp.add_argument("--discard-proposal", action="store_true", help="throw the pending proposal away")
    sp.add_argument("--revert", action="store_true", help="restore the newest playbook backup")
    sp.add_argument("--watch-add", metavar="X", help="add a channel: @handle, channel link or a Short link")
    sp.add_argument("--watch-remove", metavar="X", help="remove a channel (@handle or channel id)")
    sp.add_argument("--list", action="store_true", help="show the watchlist, any pending proposal and the last run")
    sp = add("doctor", cmd_doctor, help="check the setup: OK / WARN / FAIL lines with a one-line fix for each")
    sp.add_argument("--ci", action="store_true", help="skip the AI, accounts, streams and port checks; exit 1 only on FAIL")
    sp.add_argument("--port", type=int, default=8765, help="review page port to check (default 8765)")
    add("models", cmd_models, help="download and verify the two MediaPipe models into models/")
    sp = add("selftest", cmd_selftest, help="offline end to end check: synthetic stream -> clip -> watermark -> upload bodies -> review page")
    sp.add_argument("--keep", action="store_true", help="keep the temporary folder and print its path")
    args = p.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
