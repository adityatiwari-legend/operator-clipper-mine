"""SQLite clip queue. One connection per call, guarded by a lock."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS clips(
  id TEXT PRIMARY KEY, channel TEXT, created_wall REAL, path TEXT, thumb TEXT,
  title TEXT, description TEXT, status TEXT, spike_json TEXT, video_id TEXT,
  url TEXT, uploaded_wall REAL, error TEXT)
"""
NEW_COLS = [("platform", "TEXT"), ("stream_key", "TEXT"), ("display_name", "TEXT"), ("game", "TEXT"),
            ("keyword", "TEXT"), ("score", "REAL"), ("duration", "REAL"), ("tags_json", "TEXT"),
            ("ai_json", "TEXT"), ("reason", "TEXT"), ("yt_channel", "TEXT"),
            ("event", "TEXT"), ("theme", "TEXT"),
            ("ig_media_id", "TEXT"), ("ig_url", "TEXT"), ("ig_posted_wall", "REAL"), ("ig_status", "TEXT"),
            ("ig_error", "TEXT"),
            ("origin", "TEXT"), ("vod_job", "TEXT"),   # origin: 'vod' for clips cut from a past stream (NULL = live)
            ("niche", "TEXT"),                         # niche pack id the clip was cut with (NULL = made before niche packs)
            ("brain", "TEXT"), ("brain_score", "REAL"), ("senses", "TEXT")]  # attention brain: 9 dims JSON, weighted 0..10, why/peak JSON (NULL = older clips)
POSTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS posts(
  clip_id TEXT, account_id TEXT, platform TEXT, status TEXT,   -- queued | posting | posted | failed | skipped
  manual INTEGER, remote_id TEXT, url TEXT, error TEXT,
  created_wall REAL, posted_wall REAL, attempts INTEGER DEFAULT 0,
  PRIMARY KEY (clip_id, account_id))
"""
POST_STATUSES = ("queued", "posting", "posted", "failed", "skipped")
STATUSES = ("pending", "uploading", "uploaded", "failed", "rejected", "skipped")


class Store:
    def __init__(self, path: Path):
        self.path = str(path)
        self.lock = threading.Lock()
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as c:
            c.execute(SCHEMA)
            c.execute(POSTS_SCHEMA)
            c.execute("CREATE INDEX IF NOT EXISTS posts_acct ON posts(account_id, status, posted_wall)")
            have = {r["name"] for r in c.execute("PRAGMA table_info(clips)")}
            for name, typ in NEW_COLS:  # migrate databases created by v1
                if name not in have:
                    c.execute(f"ALTER TABLE clips ADD COLUMN {name} {typ}")

    def _conn(self):
        c = sqlite3.connect(self.path, timeout=30)
        c.row_factory = sqlite3.Row
        return c

    def _run(self, sql, args=(), fetch=None):
        with self.lock:
            c = self._conn()
            try:
                cur = c.execute(sql, args)
                res = cur.fetchall() if fetch == "all" else cur.fetchone() if fetch == "one" else None
                c.commit()
                return res
            finally:
                c.close()

    def add_clip(self, id, channel, path, thumb, title, description, spike, status="pending",
                 created_wall=None, error=None, **extra):
        cols = {"id": id, "channel": channel, "created_wall": created_wall or time.time(), "path": str(path),
                "thumb": str(thumb), "title": title, "description": description, "status": status,
                "spike_json": json.dumps(spike, default=str), "error": error}
        allowed = {n for n, _ in NEW_COLS}
        cols.update({k: v for k, v in extra.items() if k in allowed})
        names = ",".join(cols)
        self._run(f"INSERT OR REPLACE INTO clips({names}) VALUES({','.join('?' * len(cols))})", tuple(cols.values()))

    def get(self, id):
        r = self._run("SELECT * FROM clips WHERE id=?", (id,), "one")
        return dict(r) if r else None

    def list(self, status=None):
        if status:
            rows = self._run("SELECT * FROM clips WHERE status=? ORDER BY created_wall", (status,), "all")
        else:
            rows = self._run("SELECT * FROM clips ORDER BY created_wall", (), "all")
        return [dict(r) for r in rows]

    def uploads_by_stream_since(self, wall) -> dict:
        rows = self._run("SELECT COALESCE(stream_key, channel) k, COUNT(*) n FROM clips "
                         "WHERE status='uploaded' AND uploaded_wall>=? GROUP BY k", (wall,), "all")
        return {r["k"]: r["n"] for r in rows}

    def set_status(self, id, status, error=None):
        assert status in STATUSES
        self._run("UPDATE clips SET status=?, error=? WHERE id=?", (status, error, id))

    def mark_uploaded(self, id, video_id, url, channel: str = "main"):
        self._run("UPDATE clips SET status='uploaded', video_id=?, url=?, uploaded_wall=?, error=NULL, yt_channel=? "
                  "WHERE id=?", (video_id, url, time.time(), channel, id))

    def uploads_since(self, wall, channel: str | None = None) -> int:
        if channel:
            r = self._run("SELECT COUNT(*) n FROM clips WHERE status='uploaded' AND uploaded_wall>=? "
                          "AND COALESCE(yt_channel,'main')=?", (wall, channel), "one")
        else:
            r = self._run("SELECT COUNT(*) n FROM clips WHERE status='uploaded' AND uploaded_wall>=?", (wall,), "one")
        return r["n"]

    def last_upload_wall(self):
        r = self._run("SELECT MAX(uploaded_wall) m FROM clips WHERE status='uploaded'", (), "one")
        return r["m"]

    def set_ai_json(self, id, ai_json: str):
        self._run("UPDATE clips SET ai_json=? WHERE id=?", (ai_json, id))

    def first_upload_wall(self, channel: str | None = None):
        if channel:
            r = self._run("SELECT MIN(uploaded_wall) m FROM clips WHERE status='uploaded' "
                          "AND COALESCE(yt_channel,'main')=?", (channel,), "one")
        else:
            r = self._run("SELECT MIN(uploaded_wall) m FROM clips WHERE status='uploaded'", (), "one")
        return r["m"]

    # ---------------------------------------------------------------- past-stream (VOD) clips
    def mark_vod(self, id, job_id: str):
        """Tag a clip as cut from a VOD job (live clips keep origin NULL)."""
        self._run("UPDATE clips SET origin='vod', vod_job=? WHERE id=?", (job_id, id))

    def list_vod(self, job_id: str | None = None):
        if job_id:
            rows = self._run("SELECT * FROM clips WHERE origin='vod' AND vod_job=? ORDER BY created_wall",
                             (job_id,), "all")
        else:
            rows = self._run("SELECT * FROM clips WHERE origin='vod' ORDER BY created_wall", (), "all")
        return [dict(r) for r in rows]

    def reset_stuck_uploading(self):
        self._run("UPDATE clips SET status='pending' WHERE status='uploading'")


    # ---------------------------------------------------------------- Instagram (independent of the YouTube status)
    def claim_ig(self, id) -> bool:
        """Atomically mark a clip ig_status='posting'. False if it is already posting or posted."""
        with self.lock:
            c = self._conn()
            try:
                cur = c.execute("UPDATE clips SET ig_status='posting', ig_error=NULL WHERE id=? "
                                "AND COALESCE(ig_status,'') NOT IN ('posting','posted')", (id,))
                c.commit()
                return cur.rowcount == 1
            finally:
                c.close()

    def mark_ig_posted(self, id, media_id, url):
        self._run("UPDATE clips SET ig_status='posted', ig_media_id=?, ig_url=?, ig_posted_wall=?, ig_error=NULL "
                  "WHERE id=?", (media_id, url, time.time(), id))

    def mark_ig_failed(self, id, error):
        self._run("UPDATE clips SET ig_status='failed', ig_error=? WHERE id=?", (str(error)[:500], id))

    def clear_ig(self, id, error=None):
        """Back to 'not on Instagram' (for example after a rate limit); optionally keep a note."""
        self._run("UPDATE clips SET ig_status=NULL, ig_error=? WHERE id=?", (error, id))

    def ig_posts_since(self, wall) -> int:
        r = self._run("SELECT COUNT(*) n FROM clips WHERE ig_status='posted' AND ig_posted_wall>=?", (wall,), "one")
        return r["n"]

    def ig_by_stream_since(self, wall) -> dict:
        rows = self._run("SELECT COALESCE(stream_key, channel) k, COUNT(*) n FROM clips "
                         "WHERE ig_status='posted' AND ig_posted_wall>=? GROUP BY k", (wall,), "all")
        return {r["k"]: r["n"] for r in rows}

    def last_ig_wall(self):
        r = self._run("SELECT MAX(ig_posted_wall) m FROM clips WHERE ig_status='posted'", (), "one")
        return r["m"]

    def list_ig_candidates(self):
        """Clips that could still go to Instagram: queued or already on YouTube, not posted / posting there."""
        rows = self._run("SELECT * FROM clips WHERE status IN ('pending','uploaded') "
                         "AND COALESCE(ig_status,'') NOT IN ('posted','posting') ORDER BY created_wall", (), "all")
        return [dict(r) for r in rows]

    def reset_stuck_ig(self):
        self._run("UPDATE clips SET ig_status=NULL WHERE ig_status='posting'")


    # ---------------------------------------------------------------- posts: one row per (clip, account)
    def claim_post(self, clip_id, account_id, platform, manual: bool = False) -> bool:
        """Atomically move (clip, account) to 'posting': INSERT a new row, or UPDATE one that is queued / failed /
        skipped. False when it is already posting or posted (so two workers can never post the same clip twice)."""
        with self.lock:
            c = self._conn()
            try:
                cur = c.execute(
                    "INSERT INTO posts(clip_id, account_id, platform, status, manual, created_wall, attempts) "
                    "VALUES(?,?,?, 'posting', ?, ?, 1) "
                    "ON CONFLICT(clip_id, account_id) DO UPDATE SET status='posting', error=NULL, "
                    "manual=excluded.manual, attempts=COALESCE(attempts,0)+1 "
                    "WHERE posts.status IN ('queued','failed','skipped')",
                    (clip_id, account_id, platform, 1 if manual else 0, time.time()))
                c.commit()
                return cur.rowcount == 1
            finally:
                c.close()

    def queue_post(self, clip_id, account_id, platform, manual: bool = True) -> bool:
        """Leave a post for the running clipper's account worker (manual posts jump the queue). False if the row
        is already queued, posting or posted."""
        with self.lock:
            c = self._conn()
            try:
                cur = c.execute(
                    "INSERT INTO posts(clip_id, account_id, platform, status, manual, created_wall, attempts) "
                    "VALUES(?,?,?, 'queued', ?, ?, 0) "
                    "ON CONFLICT(clip_id, account_id) DO UPDATE SET status='queued', error=NULL, manual=excluded.manual "
                    "WHERE posts.status IN ('failed','skipped')",
                    (clip_id, account_id, platform, 1 if manual else 0, time.time()))
                c.commit()
                return cur.rowcount == 1
            finally:
                c.close()

    def release_post(self, clip_id, account_id, requeue: bool = False, note: str | None = None):
        """Undo a claim without counting it as a failure (rate limit / quota): back to 'queued' for a manual post,
        else the row is removed so auto posting can pick the clip again later."""
        if requeue:
            self._run("UPDATE posts SET status='queued', error=? WHERE clip_id=? AND account_id=? AND status='posting'",
                      (note, clip_id, account_id))
        else:
            self._run("DELETE FROM posts WHERE clip_id=? AND account_id=? AND status='posting'", (clip_id, account_id))

    def mark_post_done(self, clip_id, account_id, remote_id, url, legacy_channel: str | None = None):
        """Record a successful post and keep the old clip columns (status, video_id/url, ig_*) in step."""
        now = time.time()
        with self.lock:
            c = self._conn()
            try:
                c.execute("UPDATE posts SET status='posted', remote_id=?, url=?, error=NULL, posted_wall=? "
                          "WHERE clip_id=? AND account_id=?", (remote_id, url, now, clip_id, account_id))
                row = c.execute("SELECT platform FROM posts WHERE clip_id=? AND account_id=?",
                                (clip_id, account_id)).fetchone()
                clip = c.execute("SELECT video_id, ig_status, uploaded_wall FROM clips WHERE id=?", (clip_id,)).fetchone()
                if row and clip:
                    if row["platform"] == "youtube" and not clip["video_id"]:
                        c.execute("UPDATE clips SET video_id=?, url=?, uploaded_wall=?, yt_channel=COALESCE(?, yt_channel) "
                                  "WHERE id=?", (remote_id, url, now, legacy_channel, clip_id))
                    elif row["platform"] == "instagram" and clip["ig_status"] != "posted":
                        c.execute("UPDATE clips SET ig_status='posted', ig_media_id=?, ig_url=?, ig_posted_wall=?, "
                                  "ig_error=NULL WHERE id=?", (remote_id, url, now, clip_id))
                    c.execute("UPDATE clips SET status='uploaded', error=NULL, uploaded_wall=COALESCE(uploaded_wall, ?) "
                              "WHERE id=? AND status IN ('pending','uploading','failed','rejected')", (now, clip_id))
                c.commit()
            finally:
                c.close()

    def mark_post_failed(self, clip_id, account_id, error):
        err = str(error)[:500]
        with self.lock:
            c = self._conn()
            try:
                c.execute("UPDATE posts SET status='failed', error=? WHERE clip_id=? AND account_id=?",
                          (err, clip_id, account_id))
                row = c.execute("SELECT platform FROM posts WHERE clip_id=? AND account_id=?",
                                (clip_id, account_id)).fetchone()
                if row and row["platform"] == "instagram":
                    c.execute("UPDATE clips SET ig_status='failed', ig_error=? WHERE id=? AND COALESCE(ig_status,'')!='posted'",
                              (err, clip_id))
                elif row:
                    c.execute("UPDATE clips SET error=? WHERE id=? AND status IN ('pending','failed','rejected')",
                              (err, clip_id))
                c.commit()
            finally:
                c.close()

    def mirror_ig_posting(self, clip_id):
        """Old clip column: ig_status='posting' while an Instagram post is running (the page follows it)."""
        self._run("UPDATE clips SET ig_status='posting', ig_error=NULL WHERE id=? AND COALESCE(ig_status,'')!='posted'",
                  (clip_id,))

    def clear_ig_mirror(self, clip_id, note=None):
        self._run("UPDATE clips SET ig_status=NULL, ig_error=? WHERE id=? AND ig_status='posting'", (note, clip_id))

    def posts_for_clip(self, clip_id) -> list[dict]:
        rows = self._run("SELECT * FROM posts WHERE clip_id=? ORDER BY created_wall", (clip_id,), "all")
        return [dict(r) for r in rows]

    def posts_for_clips(self, clip_ids) -> dict[str, list[dict]]:
        out: dict[str, list[dict]] = {}
        ids = list(clip_ids)
        for i in range(0, len(ids), 500):
            part = ids[i:i + 500]
            rows = self._run(f"SELECT * FROM posts WHERE clip_id IN ({','.join('?' * len(part))}) ORDER BY created_wall",
                             tuple(part), "all")
            for r in rows:
                out.setdefault(r["clip_id"], []).append(dict(r))
        return out

    def get_post(self, clip_id, account_id) -> dict | None:
        r = self._run("SELECT * FROM posts WHERE clip_id=? AND account_id=?", (clip_id, account_id), "one")
        return dict(r) if r else None

    def posts_since(self, account_id, wall) -> int:
        r = self._run("SELECT COUNT(*) n FROM posts WHERE account_id=? AND status='posted' AND posted_wall>=?",
                      (account_id, wall), "one")
        return r["n"]

    def posts_by_stream_since(self, account_id, wall) -> dict:
        rows = self._run("SELECT COALESCE(c.stream_key, c.channel) k, COUNT(*) n FROM posts p JOIN clips c ON c.id=p.clip_id "
                         "WHERE p.account_id=? AND p.status='posted' AND p.posted_wall>=? GROUP BY k",
                         (account_id, wall), "all")
        return {r["k"]: r["n"] for r in rows}

    def last_post_wall(self, account_id):
        r = self._run("SELECT MAX(posted_wall) m FROM posts WHERE account_id=? AND status='posted'", (account_id,), "one")
        return r["m"]

    def first_post_wall(self, account_id):
        r = self._run("SELECT MIN(posted_wall) m FROM posts WHERE account_id=? AND status='posted'", (account_id,), "one")
        return r["m"]

    def platform_posted(self, clip_id, platform) -> bool:
        r = self._run("SELECT 1 FROM posts WHERE clip_id=? AND platform=? AND status IN ('posted','posting') LIMIT 1",
                      (clip_id, platform), "one")
        return r is not None

    def reset_stuck_posts(self) -> int:
        """At startup: anything still 'posting' was interrupted. Mark failed (manual retry) and clear the IG mirror."""
        with self.lock:
            c = self._conn()
            try:
                ids = [r["clip_id"] for r in c.execute("SELECT clip_id FROM posts WHERE status='posting' AND platform='instagram'")]
                cur = c.execute("UPDATE posts SET status='failed', error='interrupted' WHERE status='posting'")
                for cid in ids:
                    c.execute("UPDATE clips SET ig_status='failed', ig_error='interrupted' WHERE id=? AND ig_status='posting'", (cid,))
                c.commit()
                return cur.rowcount
            finally:
                c.close()

    def queued_manual(self, account_id) -> list[dict]:
        rows = self._run("SELECT * FROM posts WHERE account_id=? AND status='queued' AND manual=1 ORDER BY created_wall",
                         (account_id,), "all")
        return [dict(r) for r in rows]

    def backfill_post(self, clip_id, account_id, platform, remote_id, url, posted_wall) -> bool:
        """Migration: insert an already-posted row unless the pair exists. True when inserted."""
        with self.lock:
            c = self._conn()
            try:
                cur = c.execute("INSERT OR IGNORE INTO posts(clip_id, account_id, platform, status, manual, remote_id, url, "
                                "created_wall, posted_wall, attempts) VALUES(?,?,?,'posted',0,?,?,?,?,1)",
                                (clip_id, account_id, platform, remote_id, url, posted_wall, posted_wall))
                c.commit()
                return cur.rowcount == 1
            finally:
                c.close()

    def clips_with_post_on(self, kind: str) -> list[dict]:
        """Migration: clips already posted by the old code. kind: 'youtube' or 'instagram'."""
        if kind == "youtube":
            rows = self._run("SELECT * FROM clips WHERE video_id IS NOT NULL AND video_id!=''", (), "all")
        else:
            rows = self._run("SELECT * FROM clips WHERE ig_media_id IS NOT NULL AND ig_media_id!=''", (), "all")
        return [dict(r) for r in rows]

    def clip_platform_has_post(self, clip_id, platform) -> bool:
        r = self._run("SELECT 1 FROM posts WHERE clip_id=? AND platform=? LIMIT 1", (clip_id, platform), "one")
        return r is not None

    def drop_queued(self, clip_id, account_id):
        self._run("DELETE FROM posts WHERE clip_id=? AND account_id=? AND status='queued'", (clip_id, account_id))
