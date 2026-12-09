"""SQLite persistence. One connection, one re-entrant lock shared with the scheduler.

Every mutating method commits before it returns (autocommit), or commits at the end of an
enclosing `with store.tx():` block so that multi-step changes land atomically.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional

from .errors import EngineStopping


JOB_FIELDS = {
    "title", "channel", "multiple", "stage", "progress", "status", "note",
    "script", "variant", "master", "shots", "fail_once", "views", "breakdown", "cost", "written", "credits", "video", "no_median",
    "edit", "rendered", "sources", "tries", "source_seconds", "research", "clips", "script_plan", "qc", "publish", "own", "brief", "closed", "idea", "popups",
}
JSON_FIELDS = ("edit", "rendered", "sources", "tries", "research", "clips", "script_plan", "qc", "publish", "own", "brief", "idea", "popups")  # stored as JSON, None when there is nothing
CHANNEL_FIELDS = {"name", "channel_id", "subs", "games"}

# Columns added after 0.1.x. Each is added to an older database when it is opened (see Store._migrate).
JOB_COLUMNS_ADDED = (
    ("video_id", "TEXT"), ("published", "TEXT"), ("views", "INTEGER"),  # 0.2.0
    ("breakdown", "TEXT"), ("cost", "REAL NOT NULL DEFAULT 0"),            # 0.3.0
    ("written", "INTEGER"),  # 0.4.0: the `variant` number of the last draft a model wrote for this job
    ("credits", "REAL NOT NULL DEFAULT 0"),  # 0.5.0: Higgsfield credits spent on this job's voice
    ("video", "TEXT"),  # 0.7.0: the rendered Short (JSON: file, seconds, encoder, saved)
    ("topic", "TEXT"),  # the topic the user researched, for a job found that way; NULL for a job the channel scan found
    # 1 = the channel had too few Shorts for a usual-views figure, so `multiple` (stored as 0) means nothing and is not shown
    ("no_median", "INTEGER NOT NULL DEFAULT 0"),
    # The editor. All three are JSON and NULL on a job from before it:
    ("edit", "TEXT"),      # the user's edit plan (edit.py); NULL = nothing saved, which reads as the empty plan
    ("rendered", "TEXT"),  # what the current video was made from: the plan, where each shot's footage was, the caption words, the plate
    ("sources", "TEXT"),   # the footage this job's shots were placed on (cuts, cards, labels), so a shot can be moved later
    # Automatic retry (JSON, NULL = no failed try at the job's stage): {"stage", "failed": how many tries of that stage
    # have failed, "due": the clock time (time.time()) the next try may start, "report": the problem report's path once
    # the job is stuck, "bounced": 1 after Assemble sent the job back to Footage by itself}. What each try failed with
    # is in the `failures` table, which is large and only read for the report.
    ("tries", "TEXT"),
    # The quality round, 2026-12-02 (all NULL on a job from before it):
    ("source_seconds", "REAL"),  # how long the source Short is, for the candidate card
    ("research", "TEXT"),        # JSON: the researched context of a source that was too short (research.py)
    ("clips", "TEXT"),           # JSON: the played clips of this Short and where each comes from (clips.py)
    ("popups", "TEXT"),          # JSON: the pictures that pop up over this Short (popups.py); NULL = never planned
    ("script_plan", "TEXT"),     # JSON: what the last model draft was: its mode, estimated length, match, and what each block is
    # The check of the rendered video (qc.py; JSON, NULL = never checked): {"checked_at", "passes", "ok", "issues": [{"shot",
    # "kind", "text", "fixed"}], "error", "stamp": the `stamp` of the video it is about}.
    ("qc", "TEXT"),
    # What the Short needs to be posted (publish.py; JSON, NULL = never made): {"titles", "description", "hashtags",
    # "covers": [{"shot", "lines", "punch", "subject", "scene", "file"}], "credits", "made": ms since 1970, "error", "saved": where the copies are}.
    ("publish", "TEXT"),
    # How much of this Short shows the user's own footage, when it was started again with a choice of its own (own.py;
    # JSON, NULL = the setting in force): {"percent": None (automatic) or 0 to 100, "games": None (every indexed game) or the names chosen}.
    ("own", "TEXT"),
    # What the user asked of this Short when it was started again (links.py; JSON, NULL = nothing): {"notes", "links": [{"video", "note", "start", "end"}]}.
    ("brief", "TEXT"),
    # An original idea this job is made from instead of a source Short (JSON, NULL = it has a source Short):
    # {"text": the idea or direction, in the user's own words}. See Engine.add_idea and stages.idea_breakdown.
    ("idea", "TEXT"),
    # When the user closed this approved Short (time.time(); NULL = on the board). A closed job is left out of the board
    # and can be brought back until the engine next starts, which removes it for good (Engine._purge_closed).
    ("closed", "REAL"),
)
CHUNK_FIELDS = {"text", "take", "status", "progress", "seconds", "note", "file", "trimmed", "pending_url", "clip", "voice", "takes"}
# 0.5.0: real audio. `file` is relative to the data folder; a pretend chunk has none.
CHUNK_COLUMNS_ADDED = (
    ("seconds", "REAL"), ("note", "TEXT NOT NULL DEFAULT ''"), ("file", "TEXT"),
    ("trimmed", "INTEGER"),  # 0.5.1: ms cut from the start (the voice's opening blip); 0 = none found; NULL = not checked
    ("pending_url", "TEXT"),  # where a take that was paid for but could not be downloaded is waiting; never sent to the interface
    ("takes", "TEXT"),  # 0.19.0: the takes this chunk had before the current one, newest last (JSON); see Store.chunk_takes
    ("clip", "INTEGER"),  # the number of the played clip this chunk is (its own sound, never a voice take); NULL for narration
    ("voice", "TEXT"),    # which voice made the current take (the service's label); NULL for takes from before the local voice
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS channels(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL, handle TEXT NOT NULL, channel_id TEXT, subs TEXT,
  role TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1);
CREATE UNIQUE INDEX IF NOT EXISTS channels_handle ON channels(handle COLLATE NOCASE);
CREATE TABLE IF NOT EXISTS jobs(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  title TEXT NOT NULL, channel TEXT NOT NULL, multiple REAL NOT NULL,
  stage INTEGER NOT NULL, progress REAL NOT NULL DEFAULT 0,
  status TEXT NOT NULL, note TEXT NOT NULL DEFAULT '',
  script TEXT NOT NULL DEFAULT '', variant INTEGER NOT NULL DEFAULT 0,
  master TEXT, shots TEXT NOT NULL DEFAULT '[]',
  fail_once INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status);
CREATE TABLE IF NOT EXISTS chunks(
  job_id INTEGER NOT NULL, idx INTEGER NOT NULL, text TEXT NOT NULL,
  take INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'pending',
  progress REAL NOT NULL DEFAULT 0, PRIMARY KEY(job_id, idx));
CREATE TABLE IF NOT EXISTS history(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id INTEGER NOT NULL, at TEXT NOT NULL, text TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS history_job ON history(job_id);
CREATE TABLE IF NOT EXISTS seen(video_id TEXT PRIMARY KEY, at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS failures(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id INTEGER NOT NULL, stage INTEGER NOT NULL, at TEXT NOT NULL,
  note TEXT NOT NULL, kind TEXT NOT NULL, trace TEXT NOT NULL, retry INTEGER NOT NULL, evidence TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS failures_job ON failures(job_id);
"""


def clock() -> str:
    """Local wall-clock time as the interface shows it in history."""
    return time.strftime("%H:%M:%S")


def _job_dict(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["master"] = json.loads(d["master"]) if d.get("master") else None
    d["shots"] = json.loads(d["shots"]) if d.get("shots") else []
    d["breakdown"] = json.loads(d["breakdown"]) if d.get("breakdown") else None
    d["video"] = json.loads(d["video"]) if d.get("video") else None
    for k in JSON_FIELDS:
        d[k] = json.loads(d[k]) if d.get(k) else None
    d["fail_once"] = bool(d["fail_once"])
    return d


class Store:
    def __init__(self, path: Path) -> None:
        self.lock = threading.RLock()
        self.closed = False
        self._depth = 0
        self.db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        """Bring an older database up to date. Only ever adds; existing rows keep NULL in a new column."""
        have = {r["name"] for r in self.db.execute("PRAGMA table_info(jobs)")}
        for col, decl in JOB_COLUMNS_ADDED:
            if col not in have:
                self.db.execute(f"ALTER TABLE jobs ADD COLUMN {col} {decl}")
        if "games" not in {r["name"] for r in self.db.execute("PRAGMA table_info(channels)")}:
            self.db.execute("ALTER TABLE channels ADD COLUMN games TEXT")  # 0.24.0: the games a creator covers (chgames)
        have = {r["name"] for r in self.db.execute("PRAGMA table_info(chunks)")}
        for col, decl in CHUNK_COLUMNS_ADDED:
            if col not in have:
                self.db.execute(f"ALTER TABLE chunks ADD COLUMN {col} {decl}")

    # -- plumbing ---------------------------------------------------------------------------------
    def _x(self, sql: str, args: tuple = ()) -> sqlite3.Cursor:
        with self.lock:
            if self.closed:
                raise EngineStopping()
            return self.db.execute(sql, args)

    def _all(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        with self.lock:
            return self._x(sql, args).fetchall()

    def _one(self, sql: str, args: tuple = ()) -> Optional[sqlite3.Row]:
        with self.lock:
            return self._x(sql, args).fetchone()

    @contextmanager
    def tx(self) -> Iterator[None]:
        """Group several statements into one commit. Re-entrant; rolls back if the block raises."""
        with self.lock:
            if self.closed:
                raise EngineStopping()
            outer = self._depth == 0
            if outer:
                self.db.execute("BEGIN IMMEDIATE")
            self._depth += 1
            try:
                yield
            except BaseException:
                self._depth -= 1
                if outer and not self.closed:
                    self.db.execute("ROLLBACK")
                raise
            else:
                self._depth -= 1
                if outer:
                    self.db.execute("COMMIT")

    def close(self) -> None:
        with self.lock:
            if self.closed:
                return
            self.closed = True
            try:
                self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
            self.db.close()

    # -- settings ---------------------------------------------------------------------------------
    def get_setting(self, key: str, default: Optional[str] = None) -> Optional[str]:
        row = self._one("SELECT value FROM settings WHERE key=?", (key,))
        return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        self._x("INSERT INTO settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

    # -- channels ---------------------------------------------------------------------------------
    def channels(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self._all("SELECT * FROM channels ORDER BY id")]

    def channel(self, channel_id: int) -> Optional[dict[str, Any]]:
        r = self._one("SELECT * FROM channels WHERE id=?", (channel_id,))
        return dict(r) if r else None

    def channel_handle_exists(self, handle: str) -> bool:
        return self._one("SELECT 1 FROM channels WHERE handle=? COLLATE NOCASE", (handle,)) is not None

    def add_channel(self, name: str, handle: str, channel_id: Optional[str], subs: Optional[str], role: str, enabled: bool = True) -> int:
        cur = self._x(
            "INSERT INTO channels(name, handle, channel_id, subs, role, enabled) VALUES(?, ?, ?, ?, ?, ?)",
            (name, handle, channel_id, subs, role, 1 if enabled else 0),
        )
        return int(cur.lastrowid)

    def set_channel_enabled(self, channel_id: int, enabled: bool) -> bool:
        return self._x("UPDATE channels SET enabled=? WHERE id=?", (1 if enabled else 0, channel_id)).rowcount > 0

    def update_channel(self, row_id: int, /, **fields: Any) -> bool:
        """`row_id` is our own row number; the YouTube id is the `channel_id` field."""
        bad = set(fields) - CHANNEL_FIELDS
        if bad:
            raise ValueError(f"unknown channel field(s): {sorted(bad)}")
        if not fields:
            return True
        cols = ", ".join(f"{k}=?" for k in fields)
        return self._x(f"UPDATE channels SET {cols} WHERE id=?", (*fields.values(), row_id)).rowcount > 0

    def delete_channel(self, channel_id: int) -> bool:
        return self._x("DELETE FROM channels WHERE id=?", (channel_id,)).rowcount > 0

    def next_enabled_channel(self, after_id: int) -> Optional[dict[str, Any]]:
        r = self._one("SELECT * FROM channels WHERE enabled=1 AND id>? ORDER BY id LIMIT 1", (after_id,))
        return dict(r) if r else None

    # -- jobs -------------------------------------------------------------------------------------
    def create_job(
        self, title: str, channel: str, multiple: float, stage: int = 0, status: str = "candidate",
        progress: float = 0.0, note: str = "", script: str = "", variant: int = 0,
        master: Optional[dict] = None, shots: Optional[list] = None, fail_once: bool = False,
        video_id: Optional[str] = None, published: Optional[str] = None, views: Optional[int] = None,
        topic: Optional[str] = None, no_median: bool = False,
    ) -> int:
        cur = self._x(
            "INSERT INTO jobs(title, channel, multiple, stage, progress, status, note, script, variant, master, shots, fail_once,"
            " video_id, published, views, topic, no_median) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (title, channel, multiple, stage, progress, status, note, script, variant,
             json.dumps(master) if master else None, json.dumps(shots or []), 1 if fail_once else 0,
             video_id, published, views, topic, 1 if no_median else 0),
        )
        return int(cur.lastrowid)

    def candidates_with_video(self) -> list[dict[str, Any]]:
        """Candidates that came from a real Short: what the scan refreshes and the daily tidy-up ages out."""
        return [dict(r) for r in self._all("SELECT id, video_id, published, multiple, views, topic, no_median FROM jobs WHERE status='candidate' AND video_id IS NOT NULL")]

    # -- seen: every Short that has ever become a job, so none is ever offered twice ----------------
    def seen_ids(self, video_ids: list[str]) -> set[str]:
        if not video_ids:
            return set()
        marks = ",".join("?" * len(video_ids))
        return {r["video_id"] for r in self._all(f"SELECT video_id FROM seen WHERE video_id IN ({marks})", tuple(video_ids))}

    def mark_seen(self, video_id: str) -> None:
        self._x("INSERT OR IGNORE INTO seen(video_id, at) VALUES(?, ?)", (video_id, time.strftime("%Y-%m-%d %H:%M:%S")))

    def job(self, job_id: int) -> Optional[dict[str, Any]]:
        r = self._one("SELECT * FROM jobs WHERE id=?", (job_id,))
        return _job_dict(r) if r else None

    def job_state(self, job_id: int) -> Optional[tuple[int, str]]:
        """(stage, status) of a job, or None if it is gone. Cheap enough to call on every progress tick."""
        r = self._one("SELECT stage, status FROM jobs WHERE id=?", (job_id,))
        return (r["stage"], r["status"]) if r else None

    def jobs_brief(self) -> list[dict[str, Any]]:
        """Just the fields the board needs, oldest first. A closed job is not on the board."""
        rows = [dict(r) for r in self._all("SELECT id, title, channel, multiple, stage, progress, status, note, video_id, published, views, topic, no_median, tries, source_seconds, clips, research, qc, video, shots, idea FROM jobs WHERE closed IS NULL ORDER BY id")]
        for r in rows:
            for k in ("tries", "clips", "research", "qc", "video", "idea"):
                r[k] = json.loads(r[k]) if r[k] else None
            r["shots"] = json.loads(r["shots"]) if r["shots"] else []
        return rows

    def closed_jobs(self) -> list[dict[str, Any]]:
        """The jobs the user closed, the most recently closed first: the order Undo brings them back in."""
        return [dict(r) for r in self._all("SELECT id, title FROM jobs WHERE closed IS NOT NULL ORDER BY closed DESC, id DESC")]

    def jobs_full(self) -> list[dict[str, Any]]:
        return [_job_dict(r) for r in self._all("SELECT * FROM jobs ORDER BY id")]

    def queued_jobs(self) -> list[dict[str, Any]]:
        """Queued jobs, furthest along the pipeline first, ties oldest first. `due` is the clock time before which a
        job waiting for an automatic retry must not start (None for every other job)."""
        rows = [dict(r) for r in self._all("SELECT id, stage, title, tries FROM jobs WHERE status='queued' ORDER BY stage DESC, id ASC")]
        for r in rows:
            tries = json.loads(r.pop("tries") or "null") or {}
            r["due"] = tries.get("due") if tries.get("stage") == r["stage"] else None
        return rows

    def waiting_at(self, stage: int) -> list[int]:
        """Ids of the jobs waiting for the user's OK at a stage."""
        return [r["id"] for r in self._all("SELECT id FROM jobs WHERE stage=? AND status='waiting' ORDER BY id", (stage,))]

    def working_stage_counts(self) -> dict[int, int]:
        return {r["stage"]: r["n"] for r in self._all("SELECT stage, COUNT(*) AS n FROM jobs WHERE status='working' GROUP BY stage")}

    def update_job(self, job_id: int, **fields: Any) -> bool:
        if not fields:
            return self.job_exists(job_id)
        bad = set(fields) - JOB_FIELDS
        if bad:
            raise ValueError(f"unknown job field(s): {sorted(bad)}")
        vals = dict(fields)
        if "master" in vals:
            vals["master"] = json.dumps(vals["master"]) if vals["master"] else None
        if "breakdown" in vals:
            vals["breakdown"] = json.dumps(vals["breakdown"], ensure_ascii=False) if vals["breakdown"] else None
        if "video" in vals:
            vals["video"] = json.dumps(vals["video"], ensure_ascii=False) if vals["video"] else None
        for k in JSON_FIELDS:
            if k in vals:
                vals[k] = json.dumps(vals[k], ensure_ascii=False) if vals[k] else None
        if "shots" in vals:
            vals["shots"] = json.dumps(vals["shots"] or [])
        for flag in ("fail_once", "no_median"):
            if flag in vals:
                vals[flag] = 1 if vals[flag] else 0
        cols = ", ".join(f"{k}=?" for k in vals)
        return self._x(f"UPDATE jobs SET {cols} WHERE id=?", (*vals.values(), job_id)).rowcount > 0

    def job_exists(self, job_id: int) -> bool:
        return self._one("SELECT 1 FROM jobs WHERE id=?", (job_id,)) is not None

    def delete_job(self, job_id: int) -> bool:
        with self.tx():
            self._x("DELETE FROM chunks WHERE job_id=?", (job_id,))
            self._x("DELETE FROM history WHERE job_id=?", (job_id,))
            self._x("DELETE FROM failures WHERE job_id=?", (job_id,))
            return self._x("DELETE FROM jobs WHERE id=?", (job_id,)).rowcount > 0

    # -- chunks -----------------------------------------------------------------------------------
    def chunks(self, job_id: int) -> list[dict[str, Any]]:
        rows = self._all("SELECT idx, text, take, status, progress, seconds, note, file, trimmed, clip, voice, takes FROM chunks WHERE job_id=? ORDER BY idx", (job_id,))
        return [{"index": r["idx"], "text": r["text"], "take": r["take"], "status": r["status"], "progress": round(r["progress"], 1),
                 "seconds": r["seconds"], "note": r["note"], "audio": bool(r["file"]), "trimmed": r["trimmed"], "clip": r["clip"], "voice": r["voice"],
                 # the earlier takes that can be gone back to, without where their files are
                 "earlier": [{k: t.get(k) for k in ("take", "text", "seconds", "voice")} for t in (json.loads(r["takes"]) if r["takes"] else [])]} for r in rows]

    def chunk_takes(self, job_id: int, idx: int) -> list[dict[str, Any]]:
        """The takes a chunk had before its current one, oldest first: {"take", "text", "seconds", "file", "trimmed",
        "voice", "note"}. Their audio files are kept so one can be put back without buying it again."""
        r = self._one("SELECT takes FROM chunks WHERE job_id=? AND idx=?", (job_id, idx))
        return json.loads(r["takes"]) if r and r["takes"] else []

    def chunk_row(self, job_id: int, idx: int) -> Optional[dict[str, Any]]:
        """A chunk's current take as it is stored, its file included."""
        r = self._one("SELECT take, text, seconds, file, trimmed, voice, note FROM chunks WHERE job_id=? AND idx=?", (job_id, idx))
        return dict(r) if r else None

    def chunk_file(self, job_id: int, idx: int) -> Optional[str]:
        r = self._one("SELECT file FROM chunks WHERE job_id=? AND idx=?", (job_id, idx))
        return r["file"] if r and r["file"] else None

    def chunk_pending_url(self, job_id: int, idx: int) -> Optional[str]:
        r = self._one("SELECT pending_url FROM chunks WHERE job_id=? AND idx=?", (job_id, idx))
        return r["pending_url"] if r and r["pending_url"] else None

    def chunk(self, job_id: int, idx: int) -> Optional[dict[str, Any]]:
        for c in self.chunks(job_id):
            if c["index"] == idx:
                return c
        return None

    def replace_chunks(self, job_id: int, texts: list[str], clips: Optional[list[Optional[int]]] = None) -> None:
        """`clips` says, per chunk, which played clip it is (None = narration for the voice)."""
        with self.tx():
            self._x("DELETE FROM chunks WHERE job_id=?", (job_id,))
            for i, t in enumerate(texts):
                self._x("INSERT INTO chunks(job_id, idx, text, clip) VALUES(?, ?, ?, ?)", (job_id, i, t, clips[i] if clips else None))

    def copy_chunks(self, src: int, dst: int, files: dict[int, str]) -> None:
        """Give job `dst` the chunks of job `src` with their finished takes. `files` says where each chunk's audio
        now is (the copy made for `dst`), by chunk number."""
        with self.tx():
            self._x("DELETE FROM chunks WHERE job_id=?", (dst,))
            for r in self._all("SELECT * FROM chunks WHERE job_id=? ORDER BY idx", (src,)):
                self._x("INSERT INTO chunks(job_id, idx, text, take, status, progress, seconds, note, file, trimmed, clip, voice) VALUES(?, ?, ?, ?, 'ready', 100, ?, '', ?, ?, ?, ?)",
                        (dst, r["idx"], r["text"], r["take"], r["seconds"], files[r["idx"]], r["trimmed"], r["clip"], r["voice"]))

    def update_chunk(self, job_id: int, idx: int, **fields: Any) -> bool:
        bad = set(fields) - CHUNK_FIELDS
        if bad:
            raise ValueError(f"unknown chunk field(s): {sorted(bad)}")
        cols = ", ".join(f"{k}=?" for k in fields)
        return self._x(f"UPDATE chunks SET {cols} WHERE job_id=? AND idx=?", (*fields.values(), job_id, idx)).rowcount > 0

    def generating_chunks_past_voice(self, voice_stage: int) -> list[dict[str, Any]]:
        """Chunks caught mid-regeneration on jobs already past Voice: {"job_id", "idx", "take", "file"}."""
        rows = self._all(
            "SELECT c.job_id, c.idx, c.take, c.file FROM chunks c JOIN jobs j ON j.id=c.job_id WHERE c.status='generating' AND j.stage>? ORDER BY c.job_id, c.idx",
            (voice_stage,),
        )
        return [dict(r) for r in rows]

    def reset_generating_chunks(self) -> int:
        return self._x("UPDATE chunks SET status='pending', progress=0 WHERE status='generating'").rowcount

    # -- history ----------------------------------------------------------------------------------
    def add_history(self, job_id: int, text: str, at: Optional[str] = None, skip_if_same_as_last: bool = False) -> None:
        with self.lock:
            if skip_if_same_as_last:
                last = self._one("SELECT text FROM history WHERE job_id=? ORDER BY id DESC LIMIT 1", (job_id,))
                if last and last["text"] == text:
                    return
            self._x("INSERT INTO history(job_id, at, text) VALUES(?, ?, ?)", (job_id, at or clock(), text))

    # -- failed tries (see scheduler.Engine._failed) ------------------------------------------------
    def add_failure(self, job_id: int, stage: int, note: str, kind: str, trace: str, retry: bool, evidence: list[dict[str, Any]]) -> None:
        self._x("INSERT INTO failures(job_id, stage, at, note, kind, trace, retry, evidence) VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                (job_id, stage, time.strftime("%Y-%m-%d %H:%M:%S"), note, kind, trace, 1 if retry else 0, json.dumps(evidence, ensure_ascii=False, default=str)))

    def failures(self, job_id: int, stage: int) -> list[dict[str, Any]]:
        """The failed tries of a job at a stage since its count last started afresh, oldest first."""
        rows = self._all("SELECT at, note, kind, trace, retry, evidence FROM failures WHERE job_id=? AND stage=? ORDER BY id", (job_id, stage))
        return [{"at": r["at"], "note": r["note"], "kind": r["kind"], "trace": r["trace"], "retry": bool(r["retry"]), "evidence": json.loads(r["evidence"])} for r in rows]

    def clear_failures(self, job_id: int) -> None:
        self._x("DELETE FROM failures WHERE job_id=?", (job_id,))

    def history(self, job_id: int) -> list[dict[str, str]]:
        return [{"at": r["at"], "text": r["text"]} for r in self._all("SELECT at, text FROM history WHERE job_id=? ORDER BY id", (job_id,))]

